"""Tests for the NumPy physics backend.

These tests deliberately do not need pygame rendering; they instantiate the game
objects directly.
"""
from __future__ import annotations

import copy
import math
import random
import threading
import typing
import unittest
from unittest import mock

try:
    import numpy as np
except ImportError:  # the backend must also work without NumPy
    np = None

from seekers.game import batch, camp, game_logic, goal, physical, player, seeker, world
from seekers.game.config import Config
from seekers.game.vector import Vector, VectorView


def make_config(**overrides: typing.Any) -> Config:
    values = dict(
        global_wait_for_players=False,
        global_enable_rendering=False,
        global_playtime=0,
        global_seed=1,
        global_fps=40,
        global_speed=1,
        global_players=2,
        global_seekers=4,
        global_goals=8,
        global_color_threshold=0.1,
        global_physics_backend="numpy",
        map_width=768,
        map_height=768,
        camp_width=65,
        camp_height=65,
        seeker_thrust=0.1,
        seeker_magnet_slowdown=0.2,
        seeker_disabled_time=250,
        seeker_radius=10,
        seeker_mass=1.0,
        seeker_friction=0.02,
        goal_scoring_time=100,
        goal_radius=6,
        goal_mass=0.5,
        goal_thrust=0.1,
        goal_friction=0.02,
    )
    values.update(overrides)
    return Config(**values)


def make_state(seed: int = 42, players: int = 2, seekers_per_player: int = 4, goals: int = 8,
               **config_overrides: typing.Any) -> tuple[
                   list[player.Player], list[camp.Camp], list[goal.Goal], world.World
               ]:
    random.seed(seed)
    config = make_config(**config_overrides)

    world_ = world.World(config.map_width, config.map_height)

    player_list = []
    for player_index in range(players):
        player_ = player.Player(
            id=f"Player{player_index}", name=f"player{player_index}", score=0, seekers={}
        )
        player_.seekers = {
            f"Seeker{player_index}_{i}": seeker.Seeker.from_config(
                player_, f"Seeker{player_index}_{i}", world_.random_position(), config
            )
            for i in range(seekers_per_player)
        }
        player_list.append(player_)

    for player_ in player_list:
        for s in player_.seekers.values():
            s.target = world_.random_position()
            s.velocity = Vector(random.uniform(-0.05, 0.05), random.uniform(-0.05, 0.05))
            s.magnet.strength = random.choice([0, 0, 1, -8])
            s.disabled_counter = random.choice([0, 0, 30])

    goal_list = [goal.Goal.from_config(f"Goal{i}", world_.random_position(), config) for i in range(goals)]
    camps = world_.generate_camps(player_list, config)

    return player_list, camps, goal_list, world_


def snapshot(
    player_list: list[player.Player], goal_list: list[goal.Goal]
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    seekers = [s for p in player_list for s in p.seekers.values()]
    return (
        np.array([[s.position.x, s.position.y, s.velocity.x, s.velocity.y] for s in seekers]),
        np.array([[g.position.x, g.position.y, g.velocity.x, g.velocity.y] for g in goal_list]),
        np.array([[c.position.x, c.position.y] for c in camps_of(player_list)]),
        np.array([p.score for p in player_list]),
    )


def camps_of(player_list: list[player.Player]) -> list[camp.Camp]:
    return [p.camp for p in player_list]


@unittest.skipIf(np is None, "NumPy is not installed; the scalar backend is used")
class TestVectorisedPhysics(unittest.TestCase):
    def test_matches_scalar_reference(self):
        """Both backends must stay within floating point noise of each other."""
        for seed in (1, 2, 3):
            with self.subTest(seed=seed):
                player_list, camps, goal_list, world_ = make_state(seed=seed)
                reference = copy.deepcopy((player_list, camps, goal_list))

                for _ in range(250):
                    game_logic.tick(player_list, camps, goal_list, [], world_, backend="numpy")

                ref_players, ref_camps, ref_goals = reference
                for _ in range(250):
                    game_logic.tick(ref_players, ref_camps, ref_goals, [], world_, backend="python")

                rapid = snapshot(player_list, goal_list)
                slow = snapshot(ref_players, ref_goals)

                np.testing.assert_allclose(rapid[0], slow[0], rtol=1e-9, atol=1e-9)
                np.testing.assert_allclose(rapid[1], slow[1], rtol=1e-9, atol=1e-9)
                np.testing.assert_array_equal(rapid[3], slow[3])

    def test_grid_game_matches_brute_force(self):
        """Above BRUTE_FORCE_LIMIT the grid must reproduce brute force bit for bit."""
        player_list, camps, goal_list, world_ = make_state(
            seed=11, players=6, seekers_per_player=9, goals=40
        )
        reference = copy.deepcopy((player_list, camps, goal_list))
        ref_players, ref_camps, ref_goals = reference
        random_state = random.getstate()

        for _ in range(250):
            game_logic.tick(player_list, camps, goal_list, [], world_, backend="numpy")

        # Goal resets draw from the global RNG; replay the same sequence so the
        # two runs only differ in the broad phase that resolves collisions.
        random.setstate(random_state)
        old_limit = batch.BRUTE_FORCE_LIMIT
        batch.BRUTE_FORCE_LIMIT = 10 ** 9
        try:
            for _ in range(250):
                game_logic.tick(ref_players, ref_camps, ref_goals, [], world_, backend="numpy")
        finally:
            batch.BRUTE_FORCE_LIMIT = old_limit

        rapid = snapshot(player_list, goal_list)
        slow = snapshot(ref_players, ref_goals)
        for left, right in zip(rapid, slow):
            np.testing.assert_array_equal(left, right)

    def test_deterministic(self):
        """The same seed must produce bit identical results."""
        results = []
        for _ in range(2):
            player_list, camps, goal_list, world_ = make_state(seed=5)
            for _ in range(150):
                game_logic.tick(player_list, camps, goal_list, [], world_, backend="numpy")
            results.append(snapshot(player_list, goal_list))

        for left, right in zip(*results):
            np.testing.assert_array_equal(left, right)

    def test_wrap_matches_torus_difference(self):
        world_ = world.World(768, 512)
        rng = np.random.default_rng(0)

        for size in (world_.width, world_.height, 10.3):
            delta = rng.uniform(-2 * size, 2 * size, 1000)
            expected = np.array([
                ((d + size / 2) % size) - size / 2 for d in delta.tolist()
            ])
            np.testing.assert_array_equal(batch._wrap(delta, size), expected)

    def test_wrap_tie_matches_original_modulo_semantics(self):
        """Exact half-period ties wrap like ``World.torus_difference``."""
        for size in (768.0, 512.0, 10.3):
            half = size / 2
            values = []
            for base in (half, -half, 3 * half, -3 * half):
                values.append(base)
                lower = base
                upper = base
                for _ in range(8):
                    lower = np.nextafter(lower, -np.inf)
                    upper = np.nextafter(upper, np.inf)
                    values.extend((float(lower), float(upper)))

            delta = np.array(values, dtype=np.float64)
            expected = np.array([
                ((d + size / 2) % size) - size / 2 for d in values
            ])
            actual = batch._wrap(delta, size)

            np.testing.assert_array_equal(actual, expected)
            # At an exact tie the wrap must pick the lower end (-size/2), not
            # the upper one (+size/2) as round-to-nearest would.
            self.assertEqual(actual[values.index(half)], -half)
            self.assertEqual(actual[values.index(-half)], -half)

    def test_grid_broad_phase_is_superset_of_brute_force(self):
        """The grid must find every pair that is closer than the contact distance."""
        rng = np.random.default_rng(1)
        world_ = world.World(768, 768)

        for n in (2, 17, 100, 300):
            with self.subTest(n=n):
                px = rng.uniform(0, world_.width, n)
                py = rng.uniform(0, world_.height, n)
                radii = rng.uniform(4, 12, n)

                cell = batch._grid_cell(radii)
                grid_i, grid_j = batch._spatial_hash_pairs(px, py, cell, world_.width, world_.height)

                grid_pairs = set(zip(grid_i.tolist(), grid_j.tolist()))
                self.assertEqual(len(grid_pairs), len(grid_i), "grid returned duplicate pairs")
                self.assertTrue(all(i < j for i, j in grid_pairs))

                brute_i, brute_j = np.triu_indices(n, k=1)
                dx = batch._wrap(px[brute_j] - px[brute_i], world_.width)
                dy = batch._wrap(py[brute_j] - py[brute_i], world_.height)
                touching = dx * dx + dy * dy < (radii[brute_i] + radii[brute_j]) ** 2

                missing = set(zip(brute_i[touching].tolist(), brute_j[touching].tolist())) - grid_pairs
                self.assertEqual(missing, set(), "grid missed overlapping pairs")

    def test_grid_close_pairs_match_brute_force(self):
        """The grid must return exactly the brute force pair sequence.

        The collision response is order dependent, so not only the set of pairs
        but also their ``(i, j)`` order has to match the scalar loop.
        """
        rng = np.random.default_rng(2)
        world_ = world.World(768, 768)

        for n in (2, 17, 65, 100, 300):
            with self.subTest(n=n):
                px = rng.uniform(0, world_.width, n)
                py = rng.uniform(0, world_.height, n)
                radii = rng.uniform(4, 12, n)

                old_limit = batch.BRUTE_FORCE_LIMIT
                try:
                    batch.BRUTE_FORCE_LIMIT = 10 ** 9
                    brute_i, brute_j = batch._close_pairs(
                        px, py, radii, world_.width, world_.height)

                    batch.BRUTE_FORCE_LIMIT = 0
                    grid_i, grid_j = batch._close_pairs(
                        px, py, radii, world_.width, world_.height)
                finally:
                    batch.BRUTE_FORCE_LIMIT = old_limit

                np.testing.assert_array_equal(grid_i, brute_i)
                np.testing.assert_array_equal(grid_j, brute_j)

    def test_score_goals_matches_scalar(self):
        """Vectorised camp containment must behave like the nested loop."""
        player_list, camps, goal_list, world_ = make_state(seed=9)

        # put a goal into every camp and one goal just outside of all camps
        for i, camp_ in enumerate(camps):
            goal_list[i].position = camp_.position.copy()
            goal_list[i].time_owned = 50
            goal_list[i].owner = camp_.owner

        other = copy.deepcopy((player_list, camps, goal_list))
        other_players, other_camps, other_goals = other

        for _ in range(60):
            for goal_index, camp_ in batch.score_goals(goal_list, camps):
                game_logic.goal_scored(camp_.owner, goal_index, goal_list, [], world_)

            for i, g in enumerate(other_goals):
                for camp_ in other_camps:
                    if g.camp_tick(camp_):
                        game_logic.goal_scored(camp_.owner, i, other_goals, [], world_)
                        break

        self.assertEqual([g.time_owned for g in goal_list], [g.time_owned for g in other_goals])
        self.assertEqual([g.owner for g in goal_list], [g.owner for g in other_goals])
        self.assertEqual([p.score for p in player_list], [p.score for p in other_players])

    def test_score_goals_python_backend_matches_original_loop(self):
        """The python backend must not skip camp_tick for non-containing camps."""
        player_list, camps, goal_list, world_ = make_state(seed=13)
        goal_ = goal_list[0]
        goal_.position = Vector(-1000.0, -1000.0)
        for camp_ in camps:
            self.assertFalse(camp_.contains(goal_.position))
        goal_.owner = camps[1].owner
        goal_.time_owned = goal_.scoring_time

        old_backend = batch.get_backend()
        try:
            batch.set_backend("python")
            scored = batch.score_goals(goal_list, camps)
        finally:
            batch.set_backend(old_backend)

        self.assertEqual(scored, [(0, camps[0])])
        self.assertEqual(goal_.time_owned, goal_.scoring_time)

    def test_score_goals_numpy_backend_matches_original_loop(self):
        """The numpy backend must also score an expired goal outside all camps."""
        player_list, camps, goal_list, world_ = make_state(seed=13)
        goal_ = goal_list[0]
        goal_.position = Vector(-1000.0, -1000.0)
        for camp_ in camps:
            self.assertFalse(camp_.contains(goal_.position))
        goal_.owner = camps[1].owner
        goal_.time_owned = goal_.scoring_time

        old_backend = batch.get_backend()
        try:
            batch.set_backend("numpy")
            scored = batch.score_goals(goal_list, camps)
        finally:
            batch.set_backend(old_backend)

        self.assertEqual(scored, [(0, camps[0])])
        self.assertEqual(goal_.time_owned, goal_.scoring_time)

    def test_backend_switch(self):
        for backend in ("numpy", "python"):
            batch.set_backend(backend)
            self.assertEqual(batch.get_backend(), backend)

        with self.assertRaises(ValueError):
            batch.set_backend("does-not-exist")

        batch.set_backend("numpy")


def body_snapshot(bodies: list[physical.Physical]) -> np.ndarray:
    """Positions and velocities of arbitrary physical bodies as a float array."""
    return np.array(
        [[b.position.x, b.position.y, b.velocity.x, b.velocity.y] for b in bodies],
        dtype=np.float64,
    )


def make_bodies(
    specs: typing.Iterable[
        tuple[float, float, float, float, float, float]
    ],
) -> list[physical.Physical]:
    """Build plain :class:`Physical` bodies from ``(x, y, vx, vy, mass, radius)``."""
    return [
        physical.Physical(f"Body{i}", Vector(x, y), Vector(vx, vy), mass, radius, 0.02)
        for i, (x, y, vx, vy, mass, radius) in enumerate(specs)
    ]


def make_seekers(
    specs: typing.Iterable[
        tuple[float, float, float, float, float, float, float]
    ],
    config: Config,
) -> list[seeker.Seeker]:
    """Build :class:`Seeker` bodies from ``(x, y, vx, vy, mass, radius, magnet)``."""
    owner = player.Player(id="Owner", name="owner", score=0, seekers={})
    bodies = []
    for i, (x, y, vx, vy, mass, radius, magnet) in enumerate(specs):
        seeker_ = seeker.Seeker.from_config(owner, f"Seeker{i}", Vector(x, y), config)
        seeker_.velocity = Vector(vx, vy)
        seeker_.mass = mass
        seeker_.radius = radius
        seeker_.magnet.strength = magnet
        seeker_.disabled_counter = 0
        bodies.append(seeker_)
    return bodies


def seeker_snapshot(bodies: list[seeker.Seeker]) -> np.ndarray:
    """Physics state plus the magnet/disable state changed by ``Seeker.collision``."""
    state = body_snapshot(bodies)
    extra = np.array(
        [[s.magnet.strength, s.disabled_counter] for s in bodies], dtype=np.float64
    )
    return np.concatenate([state, extra], axis=1)


@unittest.skipIf(np is None, "NumPy is not installed; the scalar backend is used")
class TestCollisionStream(unittest.TestCase):
    """The broad phase must only seed the sequential narrow phase.

    The scalar reference tests every pair exactly once, in ``(i, j)`` order,
    against the positions the bodies have at that moment.  A correction can
    push two bodies together that were farther apart than any fixed broad
    phase threshold, so a frozen candidate list misses those pairs.  These
    tests compare the vectorised path with ``game_logic._scalar_collisions``
    bit for bit.
    """

    def setUp(self) -> None:
        self.world = world.World(768, 768)
        self.config = make_config()

    def _resolve(
        self,
        build: typing.Callable[[], list[physical.Physical]],
        limit: int,
    ) -> list[physical.Physical]:
        bodies = build()
        old_limit = batch.BRUTE_FORCE_LIMIT
        batch.BRUTE_FORCE_LIMIT = limit
        try:
            batch.resolve_collisions(bodies, self.world)
        finally:
            batch.BRUTE_FORCE_LIMIT = old_limit
        return bodies

    def _reference(
        self, build: typing.Callable[[], list[physical.Physical]]
    ) -> list[physical.Physical]:
        bodies = build()
        game_logic._scalar_collisions(bodies, self.world)
        return bodies

    def _assert_matches_scalar(
        self,
        build: typing.Callable[[], list[physical.Physical]],
        snapshot_: typing.Callable[[typing.Any], np.ndarray] = body_snapshot,
    ) -> None:
        reference = snapshot_(self._reference(build))
        # 10**9 forces the brute force broad phase, 0 forces the spatial grid
        for limit in (10 ** 9, 0):
            with self.subTest(limit=limit):
                np.testing.assert_array_equal(snapshot_(self._resolve(build, limit)), reference)

    def test_correction_creates_contact_beyond_broad_phase_threshold(self):
        """A huge body pushes B far enough to reach C, which starts far away.

        B and C are 113 units apart while their contact distance is 10, so no
        broad phase that only looks at the initial positions can contain the
        pair.  The correction of (A, B) moves B by 104 units, straight into C.
        """

        def build() -> list[physical.Physical]:
            return make_bodies([
                (100.0, 300.0, 0.0, 0.0, 1.0, 100.0),  # A
                (101.0, 300.0, 0.0, 0.0, 1.0, 5.0),    # B
                (214.0, 300.0, 0.0, 0.0, 1.0, 5.0),    # C
            ])

        self._assert_matches_scalar(build)

        # the pair must have been resolved in the same tick
        resolved = self._resolve(build, 0)
        self.assertAlmostEqual(resolved[1].position.x, 204.0)
        self.assertAlmostEqual(resolved[2].position.x, 215.0)

    def test_dense_clusters_match_scalar_loop(self):
        """Dense random clusters must reproduce the scalar loop bit for bit."""
        rng = random.Random(2024)
        centers = [
            (0.0, 0.0),                 # partially outside the world
            (768.0, 768.0),             # across the torus seam
            (768.0 - 10.0, 10.0),       # both axes on the seam
            (384.0, 384.0),             # in the middle
        ]

        for case in range(60):
            with self.subTest(case=case):
                count = rng.randint(3, 40)
                center_x, center_y = rng.choice(centers)
                spread = rng.choice([15.0, 40.0, 90.0])
                specs = [
                    (
                        center_x + rng.uniform(-spread, spread),
                        center_y + rng.uniform(-spread, spread),
                        rng.uniform(-0.5, 0.5),
                        rng.uniform(-0.5, 0.5),
                        rng.uniform(0.5, 3.0),
                        rng.uniform(4.0, 20.0),
                    )
                    for _ in range(count)
                ]
                self._assert_matches_scalar(lambda specs=specs: make_bodies(specs))

    def test_dense_cluster_tests_each_pair_at_most_once(self):
        """Repairing the stream must not re-queue pairs that are already pending."""
        rng = random.Random(31)
        specs = [
            (
                384.0 + rng.uniform(-30.0, 30.0),
                384.0 + rng.uniform(-30.0, 30.0),
                rng.uniform(-0.5, 0.5),
                rng.uniform(-0.5, 0.5),
                rng.uniform(0.5, 3.0),
                10.0,
            )
            for _ in range(130)
        ]

        tested = []
        original_collide = batch._collide

        def counting_collide(
            phys1: physical.Physical,
            phys2: physical.Physical,
            world_: world.World,
        ) -> bool:
            tested.append((int(phys1.id[4:]), int(phys2.id[4:])))
            return original_collide(phys1, phys2, world_)

        old_limit = batch.BRUTE_FORCE_LIMIT
        old_ratio = batch._DENSE_STREAM_RATIO
        old_factor = batch._REPAIR_SWITCH_FACTOR
        batch.BRUTE_FORCE_LIMIT = 0
        # Force the sparse repair path to exercise deduplication.
        batch._DENSE_STREAM_RATIO = 2.0
        batch._REPAIR_SWITCH_FACTOR = float("inf")
        try:
            with mock.patch.object(batch, "_collide", side_effect=counting_collide):
                bodies = make_bodies(specs)
                batch.resolve_collisions(bodies, self.world)
        finally:
            batch.BRUTE_FORCE_LIMIT = old_limit
            batch._DENSE_STREAM_RATIO = old_ratio
            batch._REPAIR_SWITCH_FACTOR = old_factor

        self.assertEqual(len(tested), len(set(tested)), "a pair was tested more than once")
        self.assertLessEqual(len(tested), len(bodies) * (len(bodies) - 1) // 2)

        reference = make_bodies(specs)
        game_logic._scalar_collisions(reference, self.world)
        np.testing.assert_array_equal(body_snapshot(bodies), body_snapshot(reference))

    def test_dense_seekers_match_scalar_loop(self):
        """Seeker collisions (magnet disabling) must match as well."""
        rng = random.Random(77)

        for case in range(40):
            with self.subTest(case=case):
                count = rng.randint(4, 30)
                spread = rng.choice([15.0, 50.0])
                specs = [
                    (
                        400.0 + rng.uniform(-spread, spread),
                        400.0 + rng.uniform(-spread, spread),
                        rng.uniform(-0.5, 0.5),
                        rng.uniform(-0.5, 0.5),
                        rng.uniform(0.5, 3.0),
                        rng.uniform(4.0, 20.0),
                        rng.choice([0, 0, 1, -8]),
                    )
                    for _ in range(count)
                ]
                self._assert_matches_scalar(
                    lambda specs=specs: make_seekers(specs, self.config),
                    snapshot_=seeker_snapshot,
                )

    def test_dense_game_matches_scalar_step(self):
        """A crowded game must stay on the scalar trajectory over many ticks."""
        for seed in range(4):
            with self.subTest(seed=seed):
                player_list, camps, goal_list, world_ = make_state(
                    seed=seed, players=2, seekers_per_player=20, goals=10,
                    map_width=160, map_height=160,
                )
                reference = copy.deepcopy((player_list, camps, goal_list))
                ref_players, ref_camps, ref_goals = reference

                # goal resets draw from the global RNG; replay the same sequence
                random_state = random.getstate()
                for _ in range(120):
                    game_logic.tick(player_list, camps, goal_list, [], world_, backend="numpy")

                random.setstate(random_state)
                for _ in range(120):
                    game_logic.tick(ref_players, ref_camps, ref_goals, [], world_, backend="python")

                rapid = snapshot(player_list, goal_list)
                slow = snapshot(ref_players, ref_goals)
                for left, right in zip(rapid, slow):
                    np.testing.assert_allclose(left, right, rtol=1e-9, atol=1e-9)


@unittest.skipIf(np is None, "NumPy is not installed; vector views are unavailable")
class TestVectorViews(unittest.TestCase):
    """The vector attributes of simulation objects are live views into arrays."""

    def test_view_read_write(self):
        storage = np.zeros((3, 2))
        view = VectorView(memoryview(storage), 1)

        self.assertIsInstance(view, Vector)
        view.x = 3.5
        view.y = -2.0
        self.assertEqual(storage[1].tolist(), [3.5, -2.0])

        storage[1, 0] = 7.25
        self.assertEqual(view.x, 7.25)

        other = Vector(1.0, 2.0)
        view.assign(other)
        self.assertEqual(storage[1].tolist(), [1.0, 2.0])

    def test_view_arithmetic_detaches(self):
        storage = np.zeros((2, 2))
        view = VectorView(memoryview(storage), 0)
        view.x, view.y = 3.0, 4.0

        added = view + Vector(1.0, 1.0)
        self.assertIs(type(added), Vector)
        self.assertEqual((added.x, added.y), (4.0, 5.0))

        copied = view.copy()
        self.assertIs(type(copied), Vector)
        copied.x = 99.0
        self.assertEqual(view.x, 3.0)

        deep = copy.deepcopy(view)
        self.assertIs(type(deep), Vector)
        self.assertEqual((deep.x, deep.y), (3.0, 4.0))

    def test_assign_is_atomic_with_copy_concurrent_reader(self):
        storage = np.zeros((1, 2), dtype=np.float64)
        wrote_x = threading.Event()
        release = threading.Event()
        read_started = threading.Event()

        class PausingMemory:
            def __getitem__(self, key: tuple[int, int]) -> float:
                if key == (0, 0):
                    read_started.set()
                return storage[key]

            def __setitem__(self, key: tuple[int, int], value: float) -> None:
                storage[key] = value
                if key == (0, 0):
                    wrote_x.set()
                    release.wait(1.0)

        view = VectorView(PausingMemory(), 0)
        result = []

        def reader() -> None:
            snapshot = view.copy()
            result.append((snapshot.x, snapshot.y))

        writer = threading.Thread(target=view.assign, args=(Vector(1.0, 2.0),))
        reader_thread = threading.Thread(target=reader)
        writer.start()
        try:
            self.assertTrue(wrote_x.wait(1.0))
            reader_thread.start()
            # The reader must not enter the memory between the two writes; it
            # would otherwise observe the torn vector (1.0, 0.0).
            self.assertFalse(read_started.wait(0.1))
        finally:
            release.set()

        writer.join(1.0)
        reader_thread.join(1.0)
        self.assertFalse(writer.is_alive())
        self.assertFalse(reader_thread.is_alive())
        self.assertEqual(result, [(1.0, 2.0)])

    def test_physics_views_share_one_lock(self):
        player_list, camps, goal_list, world_ = make_state(
            seed=5, players=1, seekers_per_player=1, goals=0
        )
        game_logic.tick(player_list, camps, goal_list, [], world_, backend="numpy")

        seeker_ = next(iter(player_list[0].seekers.values()))
        self.assertIsInstance(seeker_.position, VectorView)
        lock = seeker_.position._lock
        self.assertIs(seeker_.velocity._lock, lock)
        self.assertIs(seeker_.acceleration._lock, lock)
        self.assertIs(seeker_.target._lock, lock)
        self.assertIs(batch.physics_lock(), lock)

    def test_rebuilt_state_keeps_global_lock(self):
        player_list, camps, goal_list, world_ = make_state(
            seed=5, players=1, seekers_per_player=1, goals=0
        )
        seeker_ = next(iter(player_list[0].seekers.values()))
        lock = batch.physics_lock()

        first_state = batch._ensure([seeker_], [], world_)
        self.assertIs(seeker_.position._lock, lock)

        resized_world = world.World(world_.width + 10, world_.height)
        second_state = batch._ensure([seeker_], [], resized_world)

        self.assertIsNot(first_state, second_state)
        self.assertIs(batch.physics_lock(), lock)
        self.assertIs(seeker_.position._lock, lock)
        self.assertIs(seeker_.velocity._lock, lock)
        self.assertIs(seeker_.acceleration._lock, lock)
        self.assertIs(seeker_.target._lock, lock)

    def test_external_changes_are_used_by_next_tick(self):
        player_list, camps, goal_list, world_ = make_state(
            seed=3, players=1, seekers_per_player=1, goals=0
        )
        seeker_ = next(iter(player_list[0].seekers.values()))

        game_logic.tick(player_list, camps, goal_list, [], world_, backend="numpy")
        view = seeker_.position
        self.assertIsInstance(view, VectorView)

        seeker_.position = Vector(400.0, 400.0)
        seeker_.velocity = Vector(1.0, 0.0)
        seeker_.target = Vector(400.5, 400.0)
        seeker_.disabled_counter = 0

        # assignment must write through the view, not replace it
        self.assertIs(seeker_.position, view)
        self.assertEqual((view.x, view.y), (400.0, 400.0))

        game_logic.tick(player_list, camps, goal_list, [], world_, backend="numpy")

        # friction: 1.0 * (1 - 0.02) = 0.98, thrust 0.1 => 401.08
        self.assertAlmostEqual(seeker_.position.x, 401.08, places=9)
        self.assertAlmostEqual(seeker_.position.y, 400.0, places=9)
        self.assertIs(seeker_.position, view)

    def test_ai_copy_is_independent(self):
        player_list, camps, goal_list, world_ = make_state(seed=4)
        game_logic.tick(player_list, camps, goal_list, [], world_, backend="numpy")

        seeker_ = next(iter(player_list[0].seekers.values()))
        clone = copy.deepcopy(seeker_)

        self.assertIs(type(clone.position), Vector)
        clone.position.x = 12345.0
        clone.target.y = -1.0

        self.assertNotEqual(seeker_.position.x, 12345.0)
        self.assertNotEqual(seeker_.target.y, -1.0)

    def test_mixed_backends_are_consistent(self):
        player_list, camps, goal_list, world_ = make_state(seed=6)
        reference = copy.deepcopy((player_list, camps, goal_list))

        for tick in range(200):
            backend = "numpy" if tick % 3 else "python"
            game_logic.tick(player_list, camps, goal_list, [], world_, backend=backend)

        ref_players, ref_camps, ref_goals = reference
        for _ in range(200):
            game_logic.tick(ref_players, ref_camps, ref_goals, [], world_, backend="numpy")

        rapid = snapshot(player_list, goal_list)
        slow = snapshot(ref_players, ref_goals)
        np.testing.assert_allclose(rapid[0], slow[0], rtol=1e-9, atol=1e-9)
        np.testing.assert_allclose(rapid[1], slow[1], rtol=1e-9, atol=1e-9)


@unittest.skipIf(np is None, "NumPy is not installed; the NumPy backend is unavailable")
class TestDisabledCounter(unittest.TestCase):
    """``disabled_counter`` keeps its scalar semantics for every float value."""

    def _make_counter_game(
        self, counter: float | int
    ) -> tuple[
        list[player.Player], list[camp.Camp], list[goal.Goal], world.World, seeker.Seeker
    ]:
        players, camps, goals, world_ = make_state(
            seed=21, players=1, seekers_per_player=1, goals=1
        )
        seeker_ = next(iter(players[0].seekers.values()))
        seeker_.position = Vector(100.0, 100.0)
        seeker_.target = Vector(300.0, 200.0)
        seeker_.velocity = Vector(0.2, 0.1)
        seeker_.acceleration = Vector(0.0, 0.0)
        seeker_.magnet.strength = 1
        seeker_.disabled_counter = counter
        goals[0].position = Vector(140.0, 100.0)
        goals[0].velocity = Vector(0.0, 0.0)
        goals[0].acceleration = Vector(0.0, 0.0)
        return players, camps, goals, world_, seeker_

    def test_prepare_does_not_cast_counter_to_int(self):
        """Fractional, negative and non-finite values must survive ``_prepare``."""
        values = [1.5, -0.5, float("nan"), float("inf"), float("-inf")]
        for value in values:
            with self.subTest(value=value):
                players, _, _, world_, seeker_ = self._make_counter_game(value)
                state = batch._ensure([seeker_], [], world_)
                batch._prepare(state)
                self.assertEqual(state.counters.dtype, np.float64)
                np.testing.assert_equal(state.counters.tolist()[0], value)
                np.testing.assert_equal(seeker_.disabled_counter, value)

    def test_counter_semantics_match_scalar_backend(self):
        """All counter values must behave like the scalar ``Seeker`` code."""
        counters = (
            0.0, 2.0, 1.5, -1.0, -0.5,
            float("nan"), float("inf"), float("-inf"),
        )
        for counter in counters:
            with self.subTest(counter=counter):
                players, camps, goals, world_, _ = self._make_counter_game(counter)
                reference = copy.deepcopy((players, camps, goals))
                ref_players, ref_camps, ref_goals = reference

                for _ in range(3):
                    game_logic.tick(players, camps, goals, [], world_, backend="numpy")
                for _ in range(3):
                    game_logic.tick(
                        ref_players, ref_camps, ref_goals, [], world_, backend="python"
                    )

                seeker_ = next(iter(players[0].seekers.values()))
                ref_seeker = next(iter(ref_players[0].seekers.values()))
                goal_ = goals[0]
                ref_goal = ref_goals[0]

                np.testing.assert_allclose(
                    [seeker_.position.x, seeker_.position.y,
                     seeker_.velocity.x, seeker_.velocity.y,
                     seeker_.acceleration.x, seeker_.acceleration.y],
                    [ref_seeker.position.x, ref_seeker.position.y,
                     ref_seeker.velocity.x, ref_seeker.velocity.y,
                     ref_seeker.acceleration.x, ref_seeker.acceleration.y],
                    rtol=1e-9, atol=1e-9,
                )
                np.testing.assert_allclose(
                    [goal_.position.x, goal_.position.y,
                     goal_.velocity.x, goal_.velocity.y,
                     goal_.acceleration.x, goal_.acceleration.y],
                    [ref_goal.position.x, ref_goal.position.y,
                     ref_goal.velocity.x, ref_goal.velocity.y,
                     ref_goal.acceleration.x, ref_goal.acceleration.y],
                    rtol=1e-9, atol=1e-9,
                )
                np.testing.assert_allclose(
                    seeker_.disabled_counter, ref_seeker.disabled_counter,
                    rtol=0.0, atol=0.0, equal_nan=True,
                )

    def test_integer_counter_stays_int_after_tick(self):
        """gRPC uint64 and AI code rely on integer counters staying int."""
        players, camps, goals, world_, seeker_ = self._make_counter_game(2)

        game_logic.tick(players, camps, goals, [], world_, backend="numpy")

        self.assertIs(type(seeker_.disabled_counter), int)
        self.assertEqual(seeker_.disabled_counter, 1)

        game_logic.tick(players, camps, goals, [], world_, backend="numpy")
        self.assertIs(type(seeker_.disabled_counter), int)
        self.assertEqual(seeker_.disabled_counter, 0)

    def test_fractional_counter_is_decremented_exactly(self):
        """1.5 must become 0.5, not be truncated to 1 and decremented to 0."""
        players, camps, goals, world_, seeker_ = self._make_counter_game(1.5)

        game_logic.tick(players, camps, goals, [], world_, backend="numpy")
        self.assertEqual(seeker_.disabled_counter, 0.5)

        game_logic.tick(players, camps, goals, [], world_, backend="numpy")
        self.assertEqual(seeker_.disabled_counter, -0.5)

    def test_negative_and_nan_counters_block_acceleration_but_not_magnet(self):
        """Scalar semantics: acceleration only for ``== 0``, disabled only for ``> 0``."""
        for counter in (-1.0, float("nan"), float("-inf")):
            with self.subTest(counter=counter):
                players, camps, goals, world_, seeker_ = self._make_counter_game(counter)

                game_logic.tick(players, camps, goals, [], world_, backend="numpy")

                # acceleration is zero, so only friction changes the velocity
                self.assertEqual((seeker_.acceleration.x, seeker_.acceleration.y), (0.0, 0.0))
                self.assertAlmostEqual(seeker_.velocity.x, 0.2 * 0.98)
                self.assertAlmostEqual(seeker_.velocity.y, 0.1 * 0.98)
                # not disabled: counter is untouched and the magnet still acts on goals
                np.testing.assert_allclose(
                    seeker_.disabled_counter, counter, rtol=0.0, atol=0.0, equal_nan=True
                )
                self.assertNotEqual(goals[0].velocity.x, 0.0)

    def test_positive_infinity_stays_disabled(self):
        players, camps, goals, world_, seeker_ = self._make_counter_game(float("inf"))

        game_logic.tick(players, camps, goals, [], world_, backend="numpy")

        self.assertEqual((seeker_.acceleration.x, seeker_.acceleration.y), (0.0, 0.0))
        self.assertEqual(goals[0].velocity.x, 0.0)
        self.assertTrue(np.isposinf(seeker_.disabled_counter))


@unittest.skipIf(np is None, "NumPy is not installed; the NumPy backend is unavailable")
class TestNonFinitePhysics(unittest.TestCase):
    """NaN/Inf positions must fail like in the scalar backend, not propagate."""

    def _make_game(self) -> tuple[
        list[player.Player], list[camp.Camp], list[goal.Goal], world.World, seeker.Seeker
    ]:
        players, camps, goals, world_ = make_state(
            seed=22, players=1, seekers_per_player=1, goals=1
        )
        seeker_ = next(iter(players[0].seekers.values()))
        seeker_.position = Vector(100.0, 100.0)
        seeker_.target = Vector(300.0, 200.0)
        seeker_.velocity = Vector(0.2, 0.1)
        seeker_.disabled_counter = 0
        seeker_.magnet.strength = 0
        goals[0].position = Vector(140.0, 100.0)
        goals[0].velocity = Vector(0.0, 0.0)
        return players, camps, goals, world_, seeker_

    def _mutate(
        self,
        name: str,
        value: float,
        goals: list[goal.Goal],
        seeker_: seeker.Seeker,
    ) -> None:
        if name == "seeker position":
            seeker_.position = Vector(value, 100.0)
        elif name == "seeker target":
            seeker_.target = Vector(value, 200.0)
        elif name == "seeker velocity":
            seeker_.velocity = Vector(value, 0.1)
        elif name == "goal position":
            goals[0].position = Vector(value, 100.0)
        elif name == "goal velocity":
            goals[0].velocity = Vector(value, 0.0)
        else:
            raise AssertionError(name)

    def test_non_finite_state_raises_value_error_in_both_backends(self):
        names = (
            "seeker position",
            "seeker target",
            "seeker velocity",
            "goal position",
            "goal velocity",
        )
        values = (float("nan"), float("inf"), float("-inf"))
        for backend in ("python", "numpy"):
            for name in names:
                for value in values:
                    with self.subTest(backend=backend, field=name, value=value):
                        players, camps, goals, world_, seeker_ = self._make_game()
                        # Run one tick first so the NumPy backend has bound
                        # the vector attributes to its arrays.
                        game_logic.tick(
                            players, camps, goals, [], world_, backend=backend
                        )
                        self._mutate(name, value, goals, seeker_)
                        with self.assertRaises(ValueError):
                            game_logic.tick(
                                players, camps, goals, [], world_, backend=backend
                            )


class TestBackendConfig(unittest.TestCase):
    """The default backend is configurable in config.ini."""

    def test_config_reads_and_overrides_physics_backend(self):
        config = Config.from_filepath("config.ini")
        self.assertIn(config.global_physics_backend, batch._BACKENDS)

        config.import_option("global", "physics-backend", "python")
        self.assertEqual(config.global_physics_backend, "python")
        self.assertEqual(Config.get_section_and_key("global_physics_backend"),
                         ("global", "physics-backend"))

    def test_missing_config_field_defaults_to_numpy(self):
        import io

        with open("config.ini") as f:
            text = f.read().replace("physics-backend=numpy", "")

        config = Config.from_file(io.StringIO(text))
        self.assertEqual(config.global_physics_backend, "numpy")


class TestNumpyOptional(unittest.TestCase):
    """Without NumPy the module must fall back to the scalar implementation."""

    def test_scalar_fallback_without_numpy(self):
        player_list, camps, goal_list, world_ = make_state(
            seed=14, players=2, seekers_per_player=2, goals=2
        )
        seekers = [s for p in player_list for s in p.seekers.values()]

        old_backend = batch.get_backend()
        try:
            with mock.patch.object(batch, "np", None):
                self.assertFalse(batch.step(seekers, goal_list, world_))

                with self.assertRaises(ValueError):
                    batch.set_backend("numpy")

                batch.set_backend("python")
                self.assertEqual(batch.get_backend(), "python")

                goal_list[0].position = camps[0].position.copy()
                goal_list[0].owner = camps[0].owner
                goal_list[0].time_owned = goal_list[0].scoring_time
                scored = batch.score_goals(goal_list, camps)
                self.assertIn((0, camps[0]), scored)
                self.assertEqual(goal_list[0].time_owned, goal_list[0].scoring_time + 1)
        finally:
            batch.set_backend(old_backend)

    def test_exported_step_helpers_without_numpy(self):
        """move_seekers, update_goals and resolve_collisions need np=None guards too."""
        config = make_config()
        world_ = world.World(config.map_width, config.map_height)
        owner = player.Player(id="Owner", name="owner", score=0, seekers={})

        def build() -> tuple[list[seeker.Seeker], list[goal.Goal]]:
            first = seeker.Seeker.from_config(owner, "S0", Vector(100.0, 100.0), config)
            second = seeker.Seeker.from_config(owner, "S1", Vector(105.0, 100.0), config)
            goal_ = goal.Goal.from_config("G0", Vector(250.0, 200.0), config)
            for s, target in ((first, Vector(300.0, 100.0)), (second, Vector(0.0, 0.0))):
                s.target = target
                s.velocity = Vector(0.1, 0.0)
                s.magnet.strength = 1
                s.disabled_counter = 2
            return [first, second], [goal_]

        seekers, goals = build()
        ref_seekers, ref_goals = build()
        game_logic._scalar_step(ref_seekers, ref_goals, world_)

        with mock.patch.object(batch, "np", None):
            batch.move_seekers(seekers, world_)
            batch.update_goals(seekers, goals, world_)
            batch.resolve_collisions(seekers + goals, world_)

        actual = (
            [b.position.x for b in seekers + goals]
            + [b.position.y for b in seekers + goals]
            + [b.velocity.x for b in seekers + goals]
            + [b.velocity.y for b in seekers + goals]
        )
        expected = (
            [b.position.x for b in ref_seekers + ref_goals]
            + [b.position.y for b in ref_seekers + ref_goals]
            + [b.velocity.x for b in ref_seekers + ref_goals]
            + [b.velocity.y for b in ref_seekers + ref_goals]
        )
        self.assertEqual(len(actual), len(expected))
        for left, right in zip(actual, expected):
            self.assertTrue(
                math.isclose(left, right, rel_tol=1e-7, abs_tol=0.0),
                f"{left!r} != {right!r}",
            )
        self.assertEqual(
            [s.disabled_counter for s in seekers],
            [s.disabled_counter for s in ref_seekers],
        )


if __name__ == "__main__":
    unittest.main()
