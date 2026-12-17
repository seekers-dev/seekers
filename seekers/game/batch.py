"""Vectorised (NumPy) physics for the Seekers game.

The positions, velocities, accelerations and targets of all simulation objects
live in contiguous NumPy arrays.  The objects keep their normal ``Vector``
attributes, but after the first tick those attributes are
:class:`~seekers.game.vector.VectorView` instances that read and write directly
into the arrays.  There is exactly one copy of the physics state:

* arbitrary code can read ``seeker.position.x`` or ``seeker.velocity`` and always
  sees the current values,
* arbitrary code can modify them (``seeker.position = Vector(...)`` or
  ``seeker.position.x += 1``); the change lands in the same array the physics
  uses,
* no per-tick read/write of vector attributes is needed at all.

Only plain scalar attributes (magnet strength, disable counter, friction, thrust,
radius, ...) are read from the objects each tick, so changing them at runtime
also takes effect immediately.

Using this module is optional: :mod:`seekers.game.game_logic` falls back to the
original scalar implementation when the backend is set to ``"python"`` (see
:func:`set_backend`).  If NumPy is not installed at all, the module imports
anyway and selects the ``"python"`` backend automatically.  Mixing both backends
is safe because the scalar code writes through the very same views.

Determinism
-----------
All calculations are plain IEEE-754 float64 operations and the vectorised path is
deterministic, so a game with a fixed seed always produces the same result,
independently of ``global.speed``.

Collision detection
-------------------
Two broad phases are available:

``brute force``
    The ``n * (n - 1) / 2`` pairs are evaluated with NumPy.  This is the fastest
    choice for small games and a strict superset of the old scalar loop.

``spatial hash grid``
    A uniform grid with torus wrap-around.  Only the 3x3 neighbourhood of each
    cell is inspected, which turns the O(n^2) broad phase into roughly O(n).
    Used automatically above :data:`BRUTE_FORCE_LIMIT` bodies.

The broad phase only *seeds* the narrow phase (the actual, order dependent
inelastic collision response).  The narrow phase walks the candidates in the
same ``(i, j)`` order as the old scalar loop and re-tests every pair exactly.
Whenever a correction moves two bodies, their neighbourhoods are re-evaluated
and any pair that has just come into contact is inserted into the stream at its
ordered position.  Scheduled pairs are tracked so the repair step never inserts
a duplicate.  A pair is therefore never missed because an earlier correction
pushed two bodies together, and a pair that is already behind the current
position is not revisited - exactly like the scalar reference loop, which tests
each pair once in ``(i, j)`` order.  For very dense clusters, where almost every
pair is close anyway, the stream falls back to the complete sorted pair list
(and, during a dense cascade, switches to the remaining complete list) without
repair work.  Switching broad phases changes neither the resolved pairs nor
their order, and ``Seeker.collision``'s magnet semantics stay untouched.
"""

from __future__ import annotations

import dataclasses
import heapq
import math
import os
import threading
import typing

try:
    import numpy as np
except ImportError:  # fall back to the scalar backend when NumPy is unavailable
    np = None

from . import camp, goal, physical, seeker, world
from .vector import Vector, VectorView

__all__ = [
    "step",
    "move_seekers",
    "update_goals",
    "resolve_collisions",
    "score_goals",
    "set_backend",
    "get_backend",
    "physics_lock",
    "BRUTE_FORCE_LIMIT",
]

#: Above this many bodies the spatial hash grid is used instead of the O(n^2)
#: brute force broad phase.
BRUTE_FORCE_LIMIT = 64

#: Broad phase margin, relative to the contact distance.  Candidate pairs are
#: selected with a tiny margin so that rounding differences between the
#: vectorised distance and the exact narrow phase test can never hide a pair.
#: This does *not* influence the simulation: every candidate is re-tested
#: exactly against the current positions before it is resolved.
_CANDIDATE_MARGIN = 1e-9

#: If the broad phase finds a large fraction of all body pairs already close,
#: the collision graph is dense.  Repairing the stream after every correction
#: then costs much more than testing the remaining pairs directly, so the
#: sequential loop falls back to a complete sorted pair stream (the scalar
#: reference order) without any repair work.
_DENSE_STREAM_RATIO = 0.02

#: Dynamic version of the same fallback for collision cascades whose initial
#: density is low: after this many neighbourhood scans per body, switch to the
#: complete remaining pair stream.
_REPAIR_SWITCH_FACTOR = 4.0

_BACKENDS = ("numpy", "python")
_backend = os.environ.get("SEEKERS_PHYSICS", "numpy").strip().lower()
if np is None:
    _backend = "python"
elif _backend not in _BACKENDS:
    _backend = "numpy"


def set_backend(name: str) -> None:
    """Select the physics backend: ``"numpy"`` (default) or ``"python"``."""
    global _backend
    name = name.strip().lower()
    if name not in _BACKENDS:
        raise ValueError(f"Unknown physics backend {name!r}. Expected one of {_BACKENDS}.")
    if name == "numpy" and np is None:
        raise ValueError("The NumPy physics backend is unavailable because NumPy is not installed.")
    _backend = name


def get_backend() -> str:
    return _backend


@dataclasses.dataclass
class _State:
    """Persistent SoA state of one running game."""

    seekers: list[seeker.Seeker] | None = None
    goals: list[goal.Goal] | None = None
    bodies: list[physical.Physical] | None = None
    width: float = 0.0
    height: float = 0.0
    pos: np.ndarray | None = None
    vel: np.ndarray | None = None
    acc: np.ndarray | None = None
    target: np.ndarray | None = None
    strength: np.ndarray | None = None
    counters: np.ndarray | None = None
    lock: typing.Any = dataclasses.field(default_factory=threading.RLock)

    def ensure(
        self,
        seekers: list[seeker.Seeker],
        world_: world.World,
        goals: list[goal.Goal] | None = None,
    ) -> None:
        """Reuse the current state if it still matches, otherwise rebuild it.

        ``goals=None`` means the goal list is not compared (and therefore kept
        intact when only the seekers are integrated), unless a rebuild is
        needed, in which case the state is rebuilt without goals.
        """
        if (
            self.seekers == seekers
            and self.width == world_.width
            and self.height == world_.height
            and (goals is None or self.goals == goals)
        ):
            return

        self._build(seekers, [] if goals is None else goals, world_)

    def _build(
        self,
        seekers: list[seeker.Seeker],
        goals: list[goal.Goal],
        world_: world.World,
    ) -> None:
        seekers = list(seekers)
        goals = list(goals)
        bodies = seekers + goals

        number_seekers = len(seekers)
        number_goals = len(goals)
        number_bodies = number_seekers + number_goals

        pos = np.empty((number_bodies, 2), dtype=np.float64)
        vel = np.empty((number_bodies, 2), dtype=np.float64)
        acc = np.empty((number_bodies, 2), dtype=np.float64)
        target = np.empty((number_seekers, 2), dtype=np.float64)

        for i, body in enumerate(bodies):
            position = body.position
            velocity = body.velocity
            acceleration = body.acceleration
            pos[i, 0] = position.x
            pos[i, 1] = position.y
            vel[i, 0] = velocity.x
            vel[i, 1] = velocity.y
            acc[i, 0] = acceleration.x
            acc[i, 1] = acceleration.y

        for i, seeker_ in enumerate(seekers):
            seeker_target = seeker_.target
            target[i, 0] = seeker_target.x
            target[i, 1] = seeker_target.y

        pos_memory = memoryview(pos)
        vel_memory = memoryview(vel)
        acc_memory = memoryview(acc)
        target_memory = memoryview(target)

        lock = self.lock
        for i, body in enumerate(bodies):
            body._bind_vectors(
                VectorView(pos_memory, i, lock=lock),
                VectorView(vel_memory, i, lock=lock),
                VectorView(acc_memory, i, lock=lock),
            )

        for i, seeker_ in enumerate(seekers):
            seeker_._bind_target(VectorView(target_memory, i, lock=lock))

        self.seekers = seekers
        self.goals = goals
        self.bodies = bodies
        self.width = world_.width
        self.height = world_.height
        self.pos = pos
        self.vel = vel
        self.acc = acc
        self.target = target
        self.strength = np.empty(number_seekers, dtype=np.float64)
        self.counters = np.empty(number_seekers, dtype=np.float64)


_state = _State()


def physics_lock() -> typing.Any:
    """Return the reentrant lock guarding the live physics state."""
    return _state.lock


def _positions(
    items: typing.Iterable[physical.Physical | camp.Camp],
) -> tuple[np.ndarray, np.ndarray]:
    return (
        np.array([item.position.x for item in items], dtype=np.float64),
        np.array([item.position.y for item in items], dtype=np.float64),
    )


def _wrap(delta: np.ndarray, size: float) -> np.ndarray:
    """Vectorised minimal-image wrapping for one torus axis.

    Uses the same expression as ``World.torus_difference``:
    ``(delta + size/2) % size - size/2``.  In particular, exact ties
    (``delta == size/2`` and the nearest ULPs) map to ``-size/2``, not
    ``+size/2``.
    """
    return (delta + size / 2) % size - size / 2


def _check_finite_positions(pos: np.ndarray) -> None:
    finite = np.isfinite(pos).all(axis=1)
    if not finite.all():
        index = int(np.flatnonzero(~finite)[0])
        x = float(pos[index, 0])
        y = float(pos[index, 1])
        raise ValueError(
            f"Position must be finite, got ({x!r}, {y!r}) for body {index}."
        )


def _normalize_positions(pos: np.ndarray, width: float, height: float) -> None:
    """Wrap positions onto the torus and reject non-finite values.

    The scalar backend's :meth:`World.normalize_position` raises ``ValueError``
    for NaN/Inf positions; the vectorised path must do the same instead of
    letting NaN silently propagate through the simulation.
    """
    _check_finite_positions(pos)
    with np.errstate(over="ignore", invalid="ignore"):
        pos[:, 0] -= np.floor(pos[:, 0] / width) * width
        pos[:, 1] -= np.floor(pos[:, 1] / height) * height
    _check_finite_positions(pos)


def _ensure(
    seekers: list[seeker.Seeker],
    goals: list[goal.Goal] | None,
    world_: world.World,
) -> _State:
    state = _state
    state.ensure(seekers, world_, goals)
    return state


def _prepare(state: _State) -> None:
    """Read the scalar (non-vector) attributes that may change between ticks.

    ``disabled_counter`` is kept as float64 instead of being cast to an
    integer, so fractional, negative and non-finite counters keep their exact
    value.  The comparisons in :func:`_integrate_seekers` and
    :func:`_integrate_goals` mirror the scalar ``Seeker`` semantics:

    * acceleration is zero whenever ``disabled_counter != 0`` (including
      negative values, NaN and both infinities),
    * a seeker counts as disabled (magnet off, counter decremented) only when
      ``disabled_counter > 0``,

    so NaN is not disabled and keeps its value, ``+inf`` stays disabled and
    ``+inf - 1 == +inf``, and negative / ``-inf`` counters have zero
    acceleration but an active magnet and are never decremented.
    """
    state.strength = np.array(
        [s.magnet.strength for s in state.seekers], dtype=np.float64
    )
    state.counters = np.array(
        [s.disabled_counter for s in state.seekers], dtype=np.float64
    )


def _integrate_seekers(state: _State, world_: world.World) -> None:
    number_seekers = len(state.seekers)
    if number_seekers == 0:
        return

    width, height = state.width, state.height

    pos = state.pos[:number_seekers]
    vel = state.vel[:number_seekers]
    acc = state.acc[:number_seekers]
    target = state.target

    friction = np.array([s.friction for s in state.seekers], dtype=np.float64)
    base_thrust = np.array([s.base_thrust for s in state.seekers], dtype=np.float64)
    slowdown = np.array([s.magnet_slowdown for s in state.seekers], dtype=np.float64)

    strength = state.strength
    counters = state.counters
    # Scalar Seeker.update_acceleration only accelerates for disabled_counter == 0,
    # while is_disabled / recovery use disabled_counter > 0.
    acceleration_disabled = counters != 0
    disabled = counters > 0

    with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
        # friction
        vel *= (1.0 - friction)[:, None]

        # acceleration towards the target (unit vector), zero while disabled
        dx = _wrap(target[:, 0] - pos[:, 0], width)
        dy = _wrap(target[:, 1] - pos[:, 1], height)
        dist = np.sqrt(dx * dx + dy * dy)

        inv = np.zeros(number_seekers, dtype=np.float64)
        np.divide(1.0, dist, out=inv, where=dist > 0)
        acc[:, 0] = dx * inv
        acc[:, 1] = dy * inv
        acc[acceleration_disabled] = 0.0

        thrust = base_thrust * np.where(strength != 0.0, slowdown, 1.0)
        vel += acc * thrust[:, None]

        pos += vel
        _normalize_positions(pos, width, height)

    # disabled seekers recover one counter step per tick
    counters -= disabled
    for seeker_, counter in zip(state.seekers, counters.tolist()):
        # Keep integer counters as int (protobuf uint64 and AI code expect it),
        # while fractional and non-finite values stay float.
        seeker_.disabled_counter = int(counter) if counter.is_integer() else counter


def _integrate_goals(state: _State, world_: world.World) -> None:
    number_goals = len(state.goals)
    if number_goals == 0:
        return

    number_seekers = len(state.seekers)
    width, height = state.width, state.height

    pos = state.pos[number_seekers:]
    vel = state.vel[number_seekers:]
    acc = state.acc[number_seekers:]

    friction = np.array([g.friction for g in state.goals], dtype=np.float64)
    thrust = np.array([g.base_thrust for g in state.goals], dtype=np.float64)

    if number_seekers != 0:
        # magnetic_force() is zero for disabled (disabled_counter > 0) seekers
        # and for r >= 1, where r = torus_distance / world.diameter * 10.
        # Negating `> 0` also keeps NaN counters active, like the scalar path.
        active = np.flatnonzero(
            (state.strength != 0.0) & ~(state.counters > 0)
        )
        if active.size != 0:
            source = state.pos[:number_seekers][active]
            dx = _wrap(pos[:, 0][:, None] - source[None, :, 0], width)
            dy = _wrap(pos[:, 1][:, None] - source[None, :, 1], height)
            dist = np.sqrt(dx * dx + dy * dy)

            diameter = math.sqrt(width * width + height * height)
            r = dist / diameter * 10.0

            valid = (r < 1.0) & (dist > 0.0)
            with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
                factor = -state.strength[active][None, :] * np.exp(1.0 / (r * r - 1.0)) / dist
            factor[~valid] = 0.0

            acc[:, 0] = (dx * factor).sum(axis=1)
            acc[:, 1] = (dy * factor).sum(axis=1)
        else:
            acc[:] = 0.0
    else:
        acc[:] = 0.0

    with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
        vel *= (1.0 - friction)[:, None]
        vel += acc * thrust[:, None]

        pos += vel
        _normalize_positions(pos, width, height)


def _cell_indices(
    px: np.ndarray,
    py: np.ndarray,
    cell: float,
    width: float,
    height: float,
) -> tuple[np.ndarray, np.ndarray, int, int]:
    cells_x = max(1, int(width // cell))
    cells_y = max(1, int(height // cell))
    cell_w = width / cells_x
    cell_h = height / cells_y

    # floor + modulo keeps positions that are an ulp outside [0, size) (or
    # exactly on the wrap seam) in the correct cell
    cx = np.floor(px / cell_w).astype(np.int64) % cells_x
    cy = np.floor(py / cell_h).astype(np.int64) % cells_y
    return cx, cy, cells_x, cells_y


_NEIGHBOUR_OFFSETS = (
    np.array(
        [(offset_x, offset_y) for offset_x in (-1, 0, 1) for offset_y in (-1, 0, 1)],
        dtype=np.int64,
    )
    if np is not None else None
)


def _spatial_hash_pairs(px: np.ndarray, py: np.ndarray, cell: float,
                        width: float, height: float) -> tuple[np.ndarray, np.ndarray]:
    """Return candidate index pairs ``(i, j)``, ``i < j``, sorted by ``(i, j)``."""
    n = px.size
    cx, cy, cells_x, cells_y = _cell_indices(px, py, cell, width, height)

    keys = cy * cells_x + cx
    order = np.argsort(keys, kind="stable")
    sorted_keys = keys[order]

    # (n, 9) neighbour keys, flattened to one searchsorted call
    neighbour_keys = (
        ((cy[:, None] + _NEIGHBOUR_OFFSETS[None, :, 1]) % cells_y) * cells_x
        + ((cx[:, None] + _NEIGHBOUR_OFFSETS[None, :, 0]) % cells_x)
    ).ravel()

    lo = np.searchsorted(sorted_keys, neighbour_keys, side="left")
    hi = np.searchsorted(sorted_keys, neighbour_keys, side="right")
    counts = hi - lo
    total = int(counts.sum())

    if total == 0:
        empty = np.empty(0, dtype=np.int64)
        return empty, empty

    starts = np.repeat(lo, counts)
    inner = np.arange(total) - np.repeat(np.cumsum(counts) - counts, counts)
    pair_i = np.repeat(np.arange(n * 9) // 9, counts)
    pair_j = order[starts + inner]

    mask = pair_i < pair_j
    pair_i = pair_i[mask]
    pair_j = pair_j[mask]

    # The narrow phase is order dependent, so the pairs must reach it in the
    # same ``(i, j)`` order as the brute force loop.  Sorting the packed key
    # does that and, at the same time, removes duplicate candidates that tiny
    # grids (one or two cells per axis) can produce when the same neighbour
    # cell is reachable through several offsets.
    packed = pair_i.astype(np.int64) * n + pair_j
    if cells_x < 3 or cells_y < 3:
        packed = np.unique(packed)
    else:
        packed.sort()

    return packed // n, packed % n


def _grid_cell(radii: np.ndarray) -> float:
    """Cell edge length for the spatial hash grid.

    It is at least one contact distance (twice the largest radius), so the 3x3
    neighbourhood of a cell covers every pair that can be in contact.
    """
    cell = 2.0 * float(radii.max()) * (1.0 + _CANDIDATE_MARGIN)
    return cell if cell > 0.0 else 1.0


def _close_pairs(
    px: np.ndarray,
    py: np.ndarray,
    radii: np.ndarray,
    width: float,
    height: float,
) -> tuple[np.ndarray, np.ndarray]:
    """Broad phase: candidate index pairs, sorted by ``(i, j)``.

    The candidates are a superset of the pairs that are in contact *now*; the
    narrow phase re-evaluates them and additionally follows the pairs that come
    into contact while collisions are resolved.
    """
    n = px.size
    if n < 2:
        empty = np.empty(0, dtype=np.int64)
        return empty, empty

    if n <= BRUTE_FORCE_LIMIT:
        index_i, index_j = np.triu_indices(n, k=1)
    else:
        index_i, index_j = _spatial_hash_pairs(px, py, _grid_cell(radii), width, height)

    if index_i.size == 0:
        return index_i, index_j

    dx = _wrap(px[index_j] - px[index_i], width)
    dy = _wrap(py[index_j] - py[index_i], height)
    reach = (radii[index_i] + radii[index_j]) * (1.0 + _CANDIDATE_MARGIN)

    close = dx * dx + dy * dy < reach * reach
    return index_i[close], index_j[close]


def _new_candidates(index: int, after: int, px: np.ndarray, py: np.ndarray,
                    radii: np.ndarray, n: int, width: float, height: float) -> list[int]:
    """Packed pairs ``(index, k)`` that touch now and sort after *after*.

    Used to repair the candidate stream after body *index* was moved by a
    collision correction.  Pairs that already lie behind the current stream
    position are not returned: the scalar reference loop has passed them and
    must not revisit them either.
    """
    dx = _wrap(px - px[index], width)
    dy = _wrap(py - py[index], height)
    reach = (radii + radii[index]) * (1.0 + _CANDIDATE_MARGIN)

    close = dx * dx + dy * dy < reach * reach
    close[index] = False
    if not close.any():
        return []

    others = np.flatnonzero(close)
    packed = np.minimum(others, index) * n + np.maximum(others, index)
    return packed[packed > after].tolist()


def _all_pairs(n: int, after: int = -1) -> list[int]:
    """All packed pairs ``i < j`` sorted by ``(i, j)``, optionally after *after*."""
    index_i, index_j = np.triu_indices(n, k=1)
    packed = index_i * n + index_j
    if after >= 0:
        packed = packed[packed > after]
    return packed.tolist()


def _collide(
    phys1: physical.Physical,
    phys2: physical.Physical,
    world_: world.World,
) -> bool:
    """Resolve the collision of two bodies if they are in contact right now."""
    d = world_.torus_difference(phys2.position, phys1.position).squared_length()
    min_dist = phys1.radius + phys2.radius

    if d < min_dist ** 2:
        if isinstance(phys1, seeker.Seeker) and isinstance(phys2, seeker.Seeker):
            seeker.Seeker.collision(phys1, phys2, world_)
        else:
            physical.Physical.collision(phys1, phys2, world_)
        return True

    return False


def _detect_and_resolve(
    px: np.ndarray,
    py: np.ndarray,
    radii: np.ndarray,
    bodies: typing.Sequence[physical.Physical],
    world_: world.World,
) -> None:
    """Resolve all collisions of one tick in the scalar loop's ``(i, j)`` order.

    The pair stream starts with the broad phase candidates.  Every pair is
    tested exactly with the positions it has at that moment.  A resolved
    collision moves exactly the two bodies involved, so their neighbourhoods
    are re-evaluated afterwards and newly touching pairs are merged into the
    stream at their ordered position.  This reproduces ``game_logic._scalar_step``
    bit for bit while keeping the broad phase purely an accelerator.
    """
    n = px.size
    if n < 2:
        return

    width, height = world_.width, world_.height

    total_pairs = n * (n - 1) // 2
    index_i, index_j = _close_pairs(px, py, radii, width, height)
    dense = index_i.size >= total_pairs * _DENSE_STREAM_RATIO

    if dense:
        # In a dense cluster almost every pair is close anyway and corrections
        # constantly re-touch the same neighbours.  Walk the complete pair
        # stream in scalar order instead of maintaining a sparse repair heap.
        stream = _all_pairs(n)
        scheduled = None
    else:
        stream = (index_i * n + index_j).tolist()
        # Every pair is tested exactly once, like in the scalar reference loop.
        # Remember all pairs that are already in the stream or heap so that the
        # repair step after a correction only inserts genuinely new pairs.
        # Without this, dense clusters repeatedly re-insert the same touching
        # pairs and the heap grows (and re-tests them) quadratically.
        scheduled = set(stream)

    cursor = 0
    size = len(stream)
    pending: list[int] = []
    repairs = 0

    push = heapq.heappush
    pop = heapq.heappop

    while cursor < size or pending:
        if pending and (cursor >= size or pending[0] < stream[cursor]):
            current = pop(pending)
        else:
            current = stream[cursor]
            cursor += 1

        i, j = divmod(current, n)
        if not _collide(bodies[i], bodies[j], world_):
            continue

        # A correction only moves the two bodies of this pair.  Refresh their
        # rows (no-ops when px/py are the live physics arrays) and re-evaluate
        # what they touch now.
        position = bodies[i].position
        px[i] = position.x
        py[i] = position.y
        position = bodies[j].position
        px[j] = position.x
        py[j] = position.y

        if scheduled is None:
            continue

        # A dense cascade can start sparse and grow while resolving collisions.
        # Once the neighbourhood scans cost more than the remaining complete
        # pair stream, switch to that stream (all future pairs are still
        # unvisited, so this preserves the scalar order without duplicates).
        repairs += 2
        if repairs * n >= total_pairs * _REPAIR_SWITCH_FACTOR:
            stream = _all_pairs(n, current)
            cursor = 0
            size = len(stream)
            pending.clear()
            scheduled = None
            continue

        for moved in (i, j):
            for packed in _new_candidates(moved, current, px, py, radii, n, width, height):
                if packed in scheduled:
                    continue
                scheduled.add(packed)
                push(pending, packed)


def _resolve_collisions(state: _State, world_: world.World) -> None:
    bodies = state.bodies
    if len(bodies) < 2:
        return

    radii = np.array([body.radius for body in bodies], dtype=np.float64)
    _detect_and_resolve(
        state.pos[:, 0], state.pos[:, 1], radii, bodies, world_
    )


def _supports(
    seekers: list[seeker.Seeker], goals: list[goal.Goal]
) -> bool:
    """Whether the fast path can handle these objects without changing behaviour."""
    if any(type(s) is not seeker.Seeker for s in seekers):
        return False

    if goals:
        from .goal import Goal
        if any(type(g) is not Goal for g in goals):
            return False

    return True


def move_seekers(
    seekers: typing.Sequence[seeker.Seeker], world_: world.World
) -> None:
    """Integrate all seekers for one tick (friction, thrust, wrap-around).

    Also decrements the disable counter of disabled seekers, matching the
    original ``game_logic.tick`` order.
    """
    seekers = list(seekers)

    with physics_lock():
        if np is None or not all(type(s) is seeker.Seeker for s in seekers):
            # NumPy unavailable or unknown subclass: keep the old scalar behaviour
            # (which writes through the views as well when NumPy is present).
            for s in seekers:
                s.move(world_)
                if s.is_disabled:
                    s.disabled_counter -= 1
            return

        state = _ensure(seekers, None, world_)
        _prepare(state)
        _integrate_seekers(state, world_)


def update_goals(
    seekers: typing.Sequence[seeker.Seeker],
    goals: typing.Sequence[goal.Goal],
    world_: world.World,
) -> None:
    """Apply magnetic forces to all goals and integrate them for one tick."""
    seekers = list(seekers)
    goals = list(goals)
    if not goals:
        return

    with physics_lock():
        if np is None:
            for goal_ in goals:
                goal_.acceleration = Vector(0, 0)
                for seeker_ in seekers:
                    goal_.acceleration += seeker_.magnetic_force(world_, goal_.position)
                goal_.move(world_)
            return

        state = _ensure(seekers, goals, world_)
        _prepare(state)
        _integrate_goals(state, world_)


def resolve_collisions(
    bodies: typing.Sequence[physical.Physical], world_: world.World
) -> None:
    """Detect and resolve collisions between all bodies of one tick."""
    bodies = list(bodies)
    if len(bodies) < 2:
        return

    with physics_lock():
        if np is None:
            for i, phys1 in enumerate(bodies):
                for phys2 in bodies[i + 1:]:
                    _collide(phys1, phys2, world_)
            return

        state = _state
        if (
            state.bodies == bodies
            and state.pos is not None
            and state.width == world_.width
            and state.height == world_.height
        ):
            # The bodies are already backed by the live physics arrays.
            _resolve_collisions(state, world_)
            return

        px, py = _positions(bodies)
        radii = np.array([body.radius for body in bodies], dtype=np.float64)
        _detect_and_resolve(px, py, radii, bodies, world_)


def score_goals(
    goals: typing.Sequence[goal.Goal],
    camps: typing.Sequence[camp.Camp],
    backend: str | None = None,
) -> list[tuple[int, camp.Camp]]:
    """Score goals using the selected physics backend.

    The NumPy backend uses a vectorised camp containment test; the Python
    backend runs the original scalar loop.  Updates owners/scoring counters in
    place and returns ``(goal_index, camp)`` pairs for the goals that reached
    their scoring time during this tick.
    """
    if not goals or not camps:
        return []

    if backend is None:
        backend = get_backend()

    if backend != "numpy" or np is None:
        return _score_goals_scalar(goals, camps)

    with physics_lock():
        state = _state
        if state.goals is not None and state.goals == goals:
            number_seekers = len(state.seekers)
            gx = state.pos[number_seekers:, 0]
            gy = state.pos[number_seekers:, 1]
        else:
            gx, gy = _positions(goals)

        cx, cy = _positions(camps)
        widths = np.array([c.width for c in camps], dtype=np.float64)
        heights = np.array([c.height for c in camps], dtype=np.float64)

        # same test as Camp.contains: 2*|delta| < size (no torus wrapping)
        inside = (
            (2.0 * np.abs(cx[:, None] - gx[None, :]) < widths[:, None])
            & (2.0 * np.abs(cy[:, None] - gy[None, :]) < heights[:, None])
        )

        contains_any = inside.any(axis=0)
        first_camp = inside.argmax(axis=0)
        overlapping = inside.sum(axis=0) > 1

        scored = []
        for goal_index in range(len(goals)):
            goal = goals[goal_index]

            # A goal that is already at or past its scoring time scores on the
            # first non-containing camp too, because camp_tick() checks the counter
            # even outside the camp.  Keep those goals on the exact scalar loop so
            # the early-exit/order semantics match the Python backend.
            if goal.time_owned >= goal.scoring_time:
                for camp_ in camps:
                    if goal.camp_tick(camp_):
                        scored.append((goal_index, camp_))
                        break
                continue

            if not contains_any[goal_index]:
                continue

            if overlapping[goal_index]:
                # camps should not overlap (see World.generate_camps); be safe and
                # keep the original "first scoring camp wins" order
                candidates = np.flatnonzero(inside[:, goal_index]).tolist()
            else:
                candidates = [int(first_camp[goal_index])]

            for camp_index in candidates:
                camp_ = camps[camp_index]
                if goal.camp_tick(camp_):
                    scored.append((goal_index, camp_))
                    break

        return scored


def _score_goals_scalar(
    goals: typing.Sequence[goal.Goal],
    camps: typing.Sequence[camp.Camp],
) -> list[tuple[int, camp.Camp]]:
    """Scalar fallback matching the original camp scoring loop."""
    scored = []

    for goal_index, goal_ in enumerate(goals):
        for camp_ in camps:
            if goal_.camp_tick(camp_):
                scored.append((goal_index, camp_))
                break

    return scored


def step(
    seekers: typing.Sequence[seeker.Seeker],
    goals: typing.Sequence[goal.Goal],
    world_: world.World,
) -> bool:
    """Run the complete (vectorised) physics step of one tick.

    Returns ``False`` if the objects are not supported by the fast path; the
    caller should then fall back to the scalar implementation.
    """
    seekers = list(seekers)
    goals = list(goals)

    if np is None or not _supports(seekers, goals):
        return False

    with physics_lock():
        move_seekers(seekers, world_)
        update_goals(seekers, goals, world_)
        resolve_collisions(seekers + goals, world_)
    return True
