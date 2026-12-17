from __future__ import annotations

from .vector import *
from . import world

__all__ = [
    "Physical",
]


def _update_vector(current: Vector | None, value: Vector) -> Vector:
    """Store *value* in *current*, writing through a :class:`VectorView`.

    Physics state is kept in NumPy arrays (see :mod:`seekers.game.batch`).  As
    long as an attribute is backed by a view, assigning a new vector copies the
    values into that array instead of replacing the view.  This keeps the array
    authoritative while ``position = Vector(x, y)`` keeps working for arbitrary
    code.
    """
    if isinstance(current, VectorView):
        current.assign(value)
        return current
    return value


class Physical:
    def __init__(self, id_: str, position: Vector, velocity: Vector,
                 mass: float, radius: float, friction: float):
        self.id = id_

        self._position = position
        self._velocity = velocity
        self._acceleration = Vector(0, 0)

        self.mass = mass
        self.radius = radius

        self.friction = friction

    # The vector attributes are properties so that the physics backend can bind
    # them to its arrays without breaking the public ``physical.position = ...``
    # API.  They behave exactly like plain attributes for readers.

    @property
    def position(self) -> Vector:
        return self._position

    @position.setter
    def position(self, value: Vector) -> None:
        self._position = _update_vector(self._position, value)

    @property
    def velocity(self) -> Vector:
        return self._velocity

    @velocity.setter
    def velocity(self, value: Vector) -> None:
        self._velocity = _update_vector(self._velocity, value)

    @property
    def acceleration(self) -> Vector:
        return self._acceleration

    @acceleration.setter
    def acceleration(self, value: Vector) -> None:
        self._acceleration = _update_vector(self._acceleration, value)

    def _bind_vectors(
        self, position: Vector, velocity: Vector, acceleration: Vector
    ) -> None:
        """Internal: redirect the vector attributes into the physics arrays."""
        self._position = position
        self._velocity = velocity
        self._acceleration = acceleration

    def update_acceleration(self, world_: world.World):
        """Update self.acceleration. Ideally, that is a unit vector. This is supposed to be overridden by subclasses."""
        pass

    def thrust(self) -> float:
        """Return the thrust, i.e. length of applied acceleration. This is supposed to be overridden by subclasses."""
        return 1

    def move(self, world_: world.World):
        # friction
        self.velocity *= 1 - self.friction

        # acceleration
        self.update_acceleration(world_)
        self.velocity += self.acceleration * self.thrust()

        # displacement
        self.position += self.velocity

        world_.normalize_position(self.position)

    def collision(self, other: Physical, world_: world.World):
        # elastic collision
        min_dist = self.radius + other.radius

        d = world_.torus_difference(self.position, other.position)

        dn = d.normalized()
        dv = other.velocity - self.velocity
        m = 2 / (self.mass + other.mass)

        dvdn = dv.dot(dn)
        if dvdn < 0:
            self.velocity += dn * (m * other.mass * dvdn)
            other.velocity -= dn * (m * self.mass * dvdn)

        ddn = d.dot(dn)
        if ddn < min_dist:
            self.position += dn * (ddn - min_dist)
            other.position -= dn * (ddn - min_dist)
