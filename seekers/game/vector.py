from __future__ import annotations

import math
import threading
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

    All views of one physics state share a reentrant *lock*.  It makes
    :meth:`assign` and :meth:`copy` see/write both components as one consistent
    pair even when the gRPC thread updates a target while the game loop is
    running (``wait-for-players=false``).
    """

    __slots__ = ("_memory", "_index", "_lock")

    def __init__(
        self, memory: typing.Any, index: int, lock: typing.Any = None
    ) -> None:
        # intentionally does not call Vector.__init__: x/y are properties
        self._memory = memory
        self._index = index
        self._lock = lock if lock is not None else threading.RLock()

    @property
    def x(self) -> float:
        with self._lock:
            return self._memory[self._index, 0]

    @x.setter
    def x(self, value: float) -> None:
        with self._lock:
            self._memory[self._index, 0] = value

    @property
    def y(self) -> float:
        with self._lock:
            return self._memory[self._index, 1]

    @y.setter
    def y(self, value: float) -> None:
        with self._lock:
            self._memory[self._index, 1] = value

    def _snapshot_xy(self) -> tuple[float, float]:
        with self._lock:
            return (
                self._memory[self._index, 0],
                self._memory[self._index, 1],
            )

    def assign(self, other: Vector) -> None:
        """Copy the components of *other* into the backing array atomically."""
        if isinstance(other, VectorView):
            x, y = other._snapshot_xy()
        else:
            x, y = other.x, other.y
        index = self._index
        memory = self._memory
        with self._lock:
            memory[index, 0] = x
            memory[index, 1] = y

    def copy(self) -> Vector:
        index = self._index
        memory = self._memory
        with self._lock:
            return Vector(memory[index, 0], memory[index, 1])

    def __copy__(self) -> Vector:
        return self.copy()

    def __deepcopy__(self, memo: dict[int, typing.Any]) -> Vector:
        return self.copy()

    def __reduce__(self) -> tuple[type[Vector], tuple[float, float]]:
        x, y = self._snapshot_xy()
        return Vector, (x, y)
