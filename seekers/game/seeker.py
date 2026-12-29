from __future__ import annotations

import math
import typing

from .config import *
from .vector import *
from . import physical, world

if typing.TYPE_CHECKING:
    from .player import Player

__all__ = [
    "Magnet",
    "Seeker",
]


class Magnet:
    def __init__(self, strength=0):
        self.strength = strength

    @property
    def strength(self):
        return self._strength

    @strength.setter
    def strength(self, value):
        if 1 >= value >= -8:
            self._strength = value
        else:
            raise ValueError("Magnet strength must be between -8 and 1.")

    def is_on(self):
        return self.strength != 0

    def set_repulsive(self):
        self.strength = -8

    def set_attractive(self):
        self.strength = 1

    def disable(self):
        self.strength = 0


class Seeker(physical.Physical):
    def __init__(self, owner: Player, disabled_time: float, magnet_slowdown: float, base_thrust: float,
                 *args: typing.Any, **kwargs: typing.Any) -> None:
        physical.Physical.__init__(self, *args, **kwargs)

        self._target = self.position.copy()
        self.disabled_counter = 0
        self.magnet = Magnet()

        self.owner = owner
        self.disabled_time = disabled_time
        self.magnet_slowdown = magnet_slowdown
        self.base_thrust = base_thrust

    @classmethod
    def from_config(cls, owner, id_: str, position: Vector, config: Config):
        return cls(
            owner=owner,
            disabled_time=config.seeker_disabled_time,
            magnet_slowdown=config.seeker_magnet_slowdown,
            base_thrust=config.seeker_thrust,
            id_=id_,
            position=position,
            velocity=Vector(),
            mass=config.seeker_mass,
            radius=config.seeker_radius,
            friction=config.seeker_friction,
        )

    @property
    def target(self) -> Vector:
        return self._target

    @target.setter
    def target(self, value: Vector) -> None:
        current = getattr(self, "_target", None)
        if isinstance(current, VectorView):
            current.assign(value)
        else:
            self._target = value

    def _bind_target(self, target: Vector) -> None:
        """Internal: redirect the target into the physics arrays."""
        self._target = target

    def thrust(self) -> float:
        magnet_slowdown_factor = self.magnet_slowdown if self.magnet.is_on() else 1

        return self.base_thrust * magnet_slowdown_factor

    @property
    def is_disabled(self):
        return self.disabled_counter > 0

    def disable(self):
        self.disabled_counter = self.disabled_time

    def disabled(self):
        return self.is_disabled

    def magnetic_force(self, world_: world.World, pos: Vector) -> Vector:
        if self.is_disabled:
            return Vector(0, 0)

        if self.magnet.strength == 0:
            return Vector(0,0)

        def bump(difference) -> float:
            return math.exp(1 / (difference ** 2 - 1))


        torus_diff = world_.torus_difference(self.position, pos)
        torus_diff_len = torus_diff.length()
        if torus_diff_len == 0:
            return Vector(0,0)

        r = torus_diff_len / world_.diameter() * 10
        if r >= 1:
            return Vector(0,0)
        direction = (torus_diff / torus_diff_len)
        return - direction * (self.magnet.strength * bump(r))

    def update_acceleration(self, world_: world.World):
        if self.disabled_counter == 0:
            self.acceleration = world_.torus_direction(self.position, self.target)
        else:
            self.acceleration = Vector(0, 0)

    def magnet_effective(self):
        """Return whether the magnet is on and the seeker is not disabled."""
        return self.magnet.is_on() and not self.is_disabled

    def collision(self, other: "Seeker", world_: world.World):
        if not (self.magnet_effective() or other.magnet_effective()):
            self.disable()
            other.disable()

        if self.magnet_effective():
            self.disable()
        if other.magnet_effective():
            other.disable()

        physical.Physical.collision(self, other, world_)

    # methods below are left in for compatibility
    def set_magnet_repulsive(self):
        self.magnet.set_repulsive()

    def set_magnet_attractive(self):
        self.magnet.set_attractive()

    def disable_magnet(self):
        self.magnet.disable()

    def set_magnet_disabled(self):
        self.magnet.disable()

    @property
    def max_speed(self):
        return self.base_thrust / self.friction
