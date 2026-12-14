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

The narrow phase (the actual, order dependent inelastic collision response) is
still executed sequentially in the same ``(i, j)`` order as before.  The grid
returns its candidate pairs sorted into that same order, so switching broad
phases does not change which pairs are resolved in which order.  This keeps
``Seeker.collision``'s magnet semantics untouched and makes the result
independent of NumPy's summation order.
"""

from __future__ import annotations

import math
import os
import typing

try:
    import numpy as np
except ImportError:  # fall back to the scalar backend when NumPy is unavailable
    np = None

from . import physical, seeker
from .vector import VectorView

__all__ = [
    "step",
    "move_seekers",
    "update_goals",
    "resolve_collisions",
    "score_goals",
    "set_backend",
    "get_backend",
    "BRUTE_FORCE_LIMIT",
]

#: Above this many bodies the spatial hash grid is used instead of the O(n^2)
#: brute force broad phase.
BRUTE_FORCE_LIMIT = 64

#: Broad phase margin, relative to the contact distance.  Pairs up to one
#: contact distance apart are handed to the narrow phase, so objects that are
#: pushed into each other by an earlier correction of the same tick are usually
#: still resolved immediately.  Anything that is missed is resolved on the next
#: tick, where the overlapping state is detected again.
_COLLISION_SLACK = 1.0

_BACKENDS = ("numpy", "python")
_backend = os.environ.get("SEEKERS_PHYSICS", "numpy").strip().lower()
if np is None:
    _backend = "python"
elif _backend not in _BACKENDS:
    _backend = "numpy"


def set_backend(name: str):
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


class _State:
    """Persistent SoA state of one running game."""

    __slots__ = (
        "seekers", "goals", "bodies", "n_s", "n_g", "width", "height",
        "pos", "vel", "acc", "target", "strength", "counters",
    )

    def __init__(self):
        self.seekers = None
        self.goals = None
        self.bodies = None
        self.n_s = 0
        self.n_g = 0
        self.width = 0.0
        self.height = 0.0
        self.pos = None
        self.vel = None
        self.acc = None
        self.target = None
        self.strength = None
        self.counters = None

    def ensure(self, seekers: list, goals: list, world_) -> None:
        if (
            self.seekers == seekers
            and self.goals == goals
            and self.width == world_.width
            and self.height == world_.height
        ):
            return

        self._build(seekers, goals, world_)

    def _build(self, seekers: list, goals: list, world_) -> None:
        seekers = list(seekers)
        goals = list(goals)
        bodies = seekers + goals

        n_s = len(seekers)
        n_g = len(goals)
        n = n_s + n_g

        pos = np.empty((n, 2), dtype=np.float64)
        vel = np.empty((n, 2), dtype=np.float64)
        acc = np.empty((n, 2), dtype=np.float64)
        target = np.empty((n_s, 2), dtype=np.float64)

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

        for i, body in enumerate(bodies):
            body._bind_vectors(
                VectorView(pos_memory, i),
                VectorView(vel_memory, i),
                VectorView(acc_memory, i),
            )

        for i, seeker_ in enumerate(seekers):
            seeker_._bind_target(VectorView(target_memory, i))

        self.seekers = seekers
        self.goals = goals
        self.bodies = bodies
        self.n_s = n_s
        self.n_g = n_g
        self.width = world_.width
        self.height = world_.height
        self.pos = pos
        self.vel = vel
        self.acc = acc
        self.target = target
        self.strength = np.empty(n_s, dtype=np.float64)
        self.counters = np.empty(n_s, dtype=np.int64)


_state = _State()


def _positions(items) -> tuple[np.ndarray, np.ndarray]:
    return (
        np.array([item.position.x for item in items], dtype=np.float64),
        np.array([item.position.y for item in items], dtype=np.float64),
    )


def _wrap(delta: np.ndarray, size: float) -> np.ndarray:
    """Vectorised minimal-image wrapping for one torus axis.

    Equivalent to ``(delta + size/2) % size - size/2`` for ``|delta| < 1.5*size``
    which covers every displacement that can occur during a tick.
    """
    return delta - np.rint(delta / size) * size


def _ensure(seekers: list, goals: list | None, world_) -> _State:
    state = _state
    if goals is None:
        if (
            state.seekers == seekers
            and state.width == world_.width
            and state.height == world_.height
        ):
            return state
        goals = []
    state.ensure(seekers, goals, world_)
    return state


def _prepare(state: _State) -> None:
    """Read the scalar (non-vector) attributes that may change between ticks."""
    state.strength = np.array(
        [s.magnet.strength for s in state.seekers], dtype=np.float64
    )
    state.counters = np.array(
        [s.disabled_counter for s in state.seekers], dtype=np.int64
    )


def _integrate_seekers(state: _State, world_) -> None:
    n = state.n_s
    if n == 0:
        return

    width, height = state.width, state.height

    pos = state.pos[:n]
    vel = state.vel[:n]
    acc = state.acc[:n]
    target = state.target

    friction = np.array([s.friction for s in state.seekers], dtype=np.float64)
    base_thrust = np.array([s.base_thrust for s in state.seekers], dtype=np.float64)
    slowdown = np.array([s.magnet_slowdown for s in state.seekers], dtype=np.float64)

    strength = state.strength
    counters = state.counters
    disabled = counters > 0

    # friction
    vel *= (1.0 - friction)[:, None]

    # acceleration towards the target (unit vector), zero while disabled
    dx = _wrap(target[:, 0] - pos[:, 0], width)
    dy = _wrap(target[:, 1] - pos[:, 1], height)
    dist = np.sqrt(dx * dx + dy * dy)

    inv = np.zeros(n, dtype=np.float64)
    np.divide(1.0, dist, out=inv, where=dist > 0)
    acc[:, 0] = dx * inv
    acc[:, 1] = dy * inv
    acc[disabled] = 0.0

    thrust = base_thrust * np.where(strength != 0.0, slowdown, 1.0)
    vel += acc * thrust[:, None]

    pos += vel
    pos[:, 0] -= np.floor(pos[:, 0] / width) * width
    pos[:, 1] -= np.floor(pos[:, 1] / height) * height

    # disabled seekers recover one counter step per tick
    counters -= disabled
    for seeker_, counter in zip(state.seekers, counters.tolist()):
        seeker_.disabled_counter = counter


def _integrate_goals(state: _State, world_) -> None:
    g_count = state.n_g
    if g_count == 0:
        return

    n_s = state.n_s
    width, height = state.width, state.height

    pos = state.pos[n_s:]
    vel = state.vel[n_s:]
    acc = state.acc[n_s:]

    friction = np.array([g.friction for g in state.goals], dtype=np.float64)
    thrust = np.array([g.base_thrust for g in state.goals], dtype=np.float64)

    if n_s:
        # magnetic_force() is zero for disabled seekers and for r >= 1, where
        # r = torus_distance / world.diameter * 10
        active = np.flatnonzero((state.strength != 0.0) & (state.counters == 0))
        if active.size:
            source = state.pos[:n_s][active]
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

    vel *= (1.0 - friction)[:, None]
    vel += acc * thrust[:, None]

    pos += vel
    pos[:, 0] -= np.floor(pos[:, 0] / width) * width
    pos[:, 1] -= np.floor(pos[:, 1] / height) * height


def _cell_indices(px, py, cell, width, height):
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


def _close_pairs(px, py, radii, width, height):
    """Broad phase: return index pairs that are within one contact distance."""
    n = px.size
    if n < 2:
        empty = np.empty(0, dtype=np.int64)
        return empty, empty

    if n <= BRUTE_FORCE_LIMIT:
        index_i, index_j = np.triu_indices(n, k=1)
    else:
        cell = 2.0 * float(radii.max()) * (1.0 + _COLLISION_SLACK)
        if cell <= 0.0:
            cell = 1.0
        index_i, index_j = _spatial_hash_pairs(px, py, cell, width, height)

    if index_i.size == 0:
        return index_i, index_j

    dx = _wrap(px[index_j] - px[index_i], width)
    dy = _wrap(py[index_j] - py[index_i], height)
    min_dist = radii[index_i] + radii[index_j]

    # generous pre-filter; the exact test is recomputed during resolution
    threshold = min_dist * (1.0 + _COLLISION_SLACK)
    close = dx * dx + dy * dy < threshold * threshold
    return index_i[close], index_j[close]


def _collide(phys1, phys2, world_) -> None:
    d = world_.torus_difference(phys2.position, phys1.position).squared_length()
    min_dist = phys1.radius + phys2.radius

    if d < min_dist ** 2:
        if isinstance(phys1, seeker.Seeker) and isinstance(phys2, seeker.Seeker):
            seeker.Seeker.collision(phys1, phys2, world_)
        else:
            physical.Physical.collision(phys1, phys2, world_)


def _detect_and_resolve(px, py, radii, bodies, world_) -> None:
    index_i, index_j = _close_pairs(px, py, radii, world_.width, world_.height)
    for i, j in zip(index_i.tolist(), index_j.tolist()):
        _collide(bodies[i], bodies[j], world_)


def _resolve_collisions(state: _State, world_) -> None:
    bodies = state.bodies
    if len(bodies) < 2:
        return

    radii = np.array([body.radius for body in bodies], dtype=np.float64)
    _detect_and_resolve(
        state.pos[:, 0], state.pos[:, 1], radii, bodies, world_
    )


def _supports(seekers: list, goals: list) -> bool:
    """Whether the fast path can handle these objects without changing behaviour."""
    if any(type(s) is not seeker.Seeker for s in seekers):
        return False

    if goals:
        from .goal import Goal
        if any(type(g) is not Goal for g in goals):
            return False

    return True


def move_seekers(seekers: typing.Sequence[seeker.Seeker], world_) -> None:
    """Integrate all seekers for one tick (friction, thrust, wrap-around).

    Also decrements the disable counter of disabled seekers, matching the
    original ``game_logic.tick`` order.
    """
    seekers = list(seekers)

    if not all(type(s) is seeker.Seeker for s in seekers):
        # Unknown subclass: keep the old scalar behaviour (which writes through
        # the views as well).
        for s in seekers:
            s.move(world_)
            if s.is_disabled:
                s.disabled_counter -= 1
        return

    state = _ensure(seekers, None, world_)
    _prepare(state)
    _integrate_seekers(state, world_)


def update_goals(seekers: typing.Sequence, goals: typing.Sequence, world_) -> None:
    """Apply magnetic forces to all goals and integrate them for one tick."""
    seekers = list(seekers)
    goals = list(goals)
    if not goals:
        return

    state = _ensure(seekers, goals, world_)
    _prepare(state)
    _integrate_goals(state, world_)


def resolve_collisions(bodies: typing.Sequence, world_) -> None:
    """Detect and resolve collisions between all bodies of one tick."""
    bodies = list(bodies)
    if len(bodies) < 2:
        return

    px, py = _positions(bodies)
    radii = np.array([body.radius for body in bodies], dtype=np.float64)
    _detect_and_resolve(px, py, radii, bodies, world_)


def score_goals(goals, camps) -> list[tuple[int, typing.Any]]:
    """Vectorised version of the camp containment loop in ``game_logic.tick``.

    Updates owners/scoring counters in place and returns ``(goal_index, camp)``
    pairs for the goals that reached their scoring time during this tick.
    """
    if not goals or not camps:
        return []

    if np is None:
        return _score_goals_scalar(goals, camps)

    state = _state
    if state.goals is not None and state.goals == goals:
        gx = state.pos[state.n_s:, 0]
        gy = state.pos[state.n_s:, 1]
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
        if not contains_any[goal_index]:
            continue

        goal = goals[goal_index]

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


def _score_goals_scalar(goals, camps) -> list[tuple[int, typing.Any]]:
    """NumPy-free fallback for :func:`score_goals`."""
    scored = []

    for goal_index, goal_ in enumerate(goals):
        for camp_ in camps:
            if not camp_.contains(goal_.position):
                continue

            if goal_.camp_tick(camp_):
                scored.append((goal_index, camp_))
                break

    return scored


def step(seekers, goals, world_) -> bool:
    """Run the complete (vectorised) physics step of one tick.

    Returns ``False`` if the objects are not supported by the fast path; the
    caller should then fall back to the scalar implementation.
    """
    seekers = list(seekers)
    goals = list(goals)

    if np is None or not _supports(seekers, goals):
        return False

    state = _ensure(seekers, goals, world_)
    _prepare(state)
    _integrate_seekers(state, world_)
    _integrate_goals(state, world_)
    _resolve_collisions(state, world_)
    return True
