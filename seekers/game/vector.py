from __future__ import annotations

import math
import typing


__all__ = [
    "Vector",
    "VectorView",
]


class Vector:
    __slots__ = ("x", "y")

    def __init__(self, x: float = 0, y: float = 0):
        self.x = x
        self.y = y

    @staticmethod
    def from_polar(angle: float, radius: float = 1) -> Vector:
        return Vector(math.cos(angle) * radius, math.sin(angle) * radius)

    def rotated(self, angle: float) -> Vector:
        return Vector(
            math.cos(angle) * self.x - math.sin(angle) * self.y,
            math.sin(angle) * self.x + math.cos(angle) * self.y,
        )

    def rotated90(self) -> Vector:
        return Vector(-self.y, self.x)

    def __iter__(self):
        return iter((self.x, self.y))

    def __getitem__(self, i: int):
        if i == 0:
            return self.x
        elif i == 1:
            return self.y

        raise IndexError

    def __add__(self, other: Vector):
        return Vector(self.x + other.x, self.y + other.y)

    def __sub__(self, other: Vector):
        return Vector(self.x - other.x, self.y - other.y)

    def __mul__(self, factor: float):
        return factor * self

    def __rmul__(self, factor: float):
        if isinstance(factor, Vector):
            return NotImplemented
        else:
            return Vector(factor * self.x, factor * self.y)

    def __truediv__(self, divisor: float):
        if isinstance(divisor, Vector):
            return NotImplemented
        else:
            return Vector(self.x / divisor, self.y / divisor)

    def __rtruediv__(self, dividend: float):
        if isinstance(dividend, Vector):
            return NotImplemented
        else:
            return Vector(dividend / self.x, dividend / self.y)

    def __neg__(self):
        return -1 * self

    def __bool__(self):
        return self.x or self.y

    def dot(self, other: Vector) -> float:
        return self.x * other.x + self.y * other.y

    def squared_length(self) -> float:
        return self.x * self.x + self.y * self.y

    def length(self) -> float:
        return math.sqrt(self.x * self.x + self.y * self.y)

    def norm(self):
        return self.length()

    def normalized(self):
        norm = self.length()
        if norm == 0:
            return Vector(0, 0)
        else:
            return Vector(self.x / norm, self.y / norm)

    def map(self, func: typing.Callable[[float], float]) -> Vector:
        return Vector(func(self.x), func(self.y))

    def copy(self) -> Vector:
        return Vector(self.x, self.y)

    def __repr__(self):
        return f"Vector({self.x}, {self.y})"

    def __format__(self, format_spec):
        return f"Vector({self.x:{format_spec}}, {self.y:{format_spec}})"


class VectorView(Vector):
    """A :class:`Vector` whose x/y values live in a NumPy array.

    The physics backend of the game stores positions, velocities, accelerations
    and targets in contiguous arrays and exposes them to the rest of the code
    through these views.  Reading or writing ``position.x`` therefore always
    touches the authoritative simulation state - there is no second copy that
    could go out of sync, and arbitrary code may freely inspect or modify the
    vectors.

    The backing object is a writable two dimensional ``memoryview`` (shape
    ``(n, 2)``); ``index`` selects the row.  Arithmetic and :meth:`copy` return
    ordinary, detached :class:`Vector` instances.
    """

    __slots__ = ("_memory", "_index")

    def __init__(self, memory, index: int):
        # intentionally does not call Vector.__init__: x/y are properties
        self._memory = memory
        self._index = index

    @property
    def x(self) -> float:
        return self._memory[self._index, 0]

    @x.setter
    def x(self, value: float):
        self._memory[self._index, 0] = value

    @property
    def y(self) -> float:
        return self._memory[self._index, 1]

    @y.setter
    def y(self, value: float):
        self._memory[self._index, 1] = value

    def assign(self, other):
        """Copy the components of *other* into the backing array."""
        index = self._index
        memory = self._memory
        memory[index, 0] = other.x
        memory[index, 1] = other.y

    def copy(self) -> Vector:
        index = self._index
        memory = self._memory
        return Vector(memory[index, 0], memory[index, 1])

    def __copy__(self) -> Vector:
        return self.copy()

    def __deepcopy__(self, memo) -> Vector:
        return self.copy()

    def __reduce__(self):
        return Vector, (self.x, self.y)
