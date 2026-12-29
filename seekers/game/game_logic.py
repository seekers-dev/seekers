from __future__ import annotations

import typing

from .vector import *
from ..graphics import draw
from . import batch, physical, player, seeker, camp, goal, world

__all__ = [
    "tick",
]


def tick(
    players: typing.Iterable[player.Player],
    camps: list[camp.Camp],
    goals: list[goal.Goal],
    animations: list[draw.Animation],
    world_: world.World,
    backend: str | None = None,
) -> None:
    seekers = [s for p in players for s in p.seekers.values()]

    if backend is None:
        backend = batch.get_backend()

    # Keep the whole physics step and scoring atomic with respect to vector
    # updates from other threads (e.g. gRPC commands when players are not waited for).
    with batch.physics_lock():
        if backend == "numpy" and batch.step(seekers, goals, world_):
            pass
        else:
            _scalar_step(seekers, goals, world_)

        # handle goals and scoring
        for goal_index, camp_ in batch.score_goals(goals, camps, backend=backend):
            goal_scored(camp_.owner, goal_index, goals, animations, world_)

    # advance animations
    for i, animation in enumerate(animations):
        animation.age += 1

        if animation.age >= animation.duration:
            animations.pop(i)


def _scalar_collisions(
    physicals: list[physical.Physical], world_: world.World
) -> None:
    """Reference collision loop: every pair is tested exactly once, in order.

    This is the behaviour the vectorised backend has to reproduce.  The test
    of the pair uses the positions the bodies have *at that moment*, so a
    correction can bring a later pair into contact.
    """
    for i, phys1 in enumerate(physicals):
        j = i + 1
        while j < len(physicals):
            phys2 = physicals[j]

            d = world_.torus_difference(phys2.position, phys1.position).squared_length()

            min_dist = phys1.radius + phys2.radius

            if d < min_dist ** 2:
                if isinstance(phys1, seeker.Seeker) and isinstance(phys2, seeker.Seeker):
                    seeker.Seeker.collision(phys1, phys2, world_)
                else:
                    physical.Physical.collision(phys1, phys2, world_)

            j += 1


def _scalar_step(
    seekers: list[seeker.Seeker], goals: list[goal.Goal], world_: world.World
) -> None:
    """Reference implementation of the physics step, used for comparison/debugging."""
    # move and recover seekers
    for s in seekers:
        s.move(world_)
        if s.is_disabled:
            s.disabled_counter -= 1

    # compute magnetic forces and move goals
    for g in goals:
        g.acceleration = Vector(0, 0)
        for s in seekers:
            g.acceleration += s.magnetic_force(world_, g.position)

        g.move(world_)

    # handle collisions
    # noinspection PyTypeChecker
    _scalar_collisions(seekers + goals, world_)


def goal_scored(
    player_: player.Player,
    goal_index: int,
    goals: list[goal.Goal],
    animations: list[draw.Animation],
    world_: world.World,
) -> None:
    player_.score += 1

    goal_ = goals[goal_index]

    animations.append(draw.ScoreAnimation(goal_.position.copy(), player_.color, goal_.radius))

    goal_.position = world_.random_position()
    goal_.owner = None
    goal_.time_owned = 0
