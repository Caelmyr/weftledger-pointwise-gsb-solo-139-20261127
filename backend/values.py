import math
from dataclasses import dataclass

import numpy as np


class ClientError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def bounded_number(value, name, minimum, maximum):
    if isinstance(value, bool):
        raise ClientError(f'{name} must be numeric.')
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ClientError(f'{name} must be numeric.') from None
    if not math.isfinite(value) or value < minimum or value > maximum:
        raise ClientError(f'{name} must be between {minimum:g} and {maximum:g}.')
    return value


def bounded_integer(value, name, minimum, maximum):
    value = bounded_number(value, name, minimum, maximum)
    if not value.is_integer():
        raise ClientError(f'{name} must be a whole number.')
    return int(value)


def required_text(value, name, limit, optional=False):
    if value is None and optional:
        return ''
    if not isinstance(value, str):
        raise ClientError(f'{name} must be text.')
    value = value.strip()
    if not optional and not value:
        raise ClientError(f'{name} is required.')
    if len(value) > limit or any(ord(c) < 32 and c not in '\n\t' for c in value):
        raise ClientError(f'{name} must be at most {limit} characters of text.')
    return value


def choice(value, name, options):
    if not isinstance(value, str) or value not in options:
        raise ClientError(f'{name} must be one of {", ".join(options)}.')
    return value


def item_list(value, name, minimum, maximum):
    if not isinstance(value, list) or not minimum <= len(value) <= maximum:
        raise ClientError(f'{name} requires {minimum} to {maximum} items.')
    return value


def mapping(value, name):
    if not isinstance(value, dict):
        raise ClientError(f'{name} must be an object.')
    return value


def point(value, width, height, name='Point'):
    x, y = item_list(value, name, 2, 2)
    return (
        bounded_number(x, f'{name} X', 0, width - 1),
        bounded_number(y, f'{name} Y', 0, height - 1),
    )


@dataclass(frozen=True)
class Region:
    left: int
    top: int
    right: int
    bottom: int

    @property
    def width(self):
        return self.right - self.left

    @property
    def height(self):
        return self.bottom - self.top

    @property
    def area(self):
        return self.width * self.height

    @property
    def center(self):
        return [(self.left + self.right - 1) / 2, (self.top + self.bottom - 1) / 2]

    def payload(self):
        return [self.left, self.top, self.right, self.bottom]

    def slices(self):
        return slice(self.top, self.bottom), slice(self.left, self.right)

    def crop(self, array):
        return array[self.slices()]

    def translated(self, x, y):
        return Region(self.left + x, self.top + y, self.right + x, self.bottom + y)

    def intersect(self, other):
        left = max(self.left, other.left)
        top = max(self.top, other.top)
        right = min(self.right, other.right)
        bottom = min(self.bottom, other.bottom)
        if right <= left or bottom <= top:
            return None
        return Region(left, top, right, bottom)


def region(value, width, height, name='Region', minimum=4, maximum_area=None):
    if value is None:
        value = [0, 0, width, height]
    left, top, right, bottom = item_list(value, name, 4, 4)
    left = bounded_integer(left, f'{name} left', 0, width)
    right = bounded_integer(right, f'{name} right', 0, width)
    top = bounded_integer(top, f'{name} top', 0, height)
    bottom = bounded_integer(bottom, f'{name} bottom', 0, height)
    result = Region(left, top, right, bottom)
    if result.width < minimum or result.height < minimum:
        raise ClientError(f'{name} must measure at least {minimum} × {minimum} pixels.')
    if maximum_area is not None and result.area > maximum_area:
        raise ClientError(f'{name} is too large for this inspection. Draw a smaller region.')
    return result


def mask_runs(mask):
    edges = np.diff(np.r_[False, np.asarray(mask, dtype=bool), False].astype(np.int8))
    return list(zip(np.flatnonzero(edges == 1).tolist(), np.flatnonzero(edges == -1).tolist()))


def robust_spread(values, center=None):
    if center is None:
        center = np.median(values)
    return float(1.4826 * np.median(np.abs(values - center)))


def percentiles(values, positions=(5, 50, 95)):
    return [round(float(value), 4) for value in np.percentile(values, positions)] if len(values) else []


def finite_list(values, decimals=4):
    return [round(float(value), decimals) if np.isfinite(value) else None for value in values]


def pearson(first, second, minimum_energy=1e-12):
    a = np.asarray(first, dtype=np.float64)
    b = np.asarray(second, dtype=np.float64)
    a = a - a.mean()
    b = b - b.mean()
    energy = np.dot(a, a) * np.dot(b, b)
    if energy <= minimum_energy:
        return None
    return float(np.clip(np.dot(a, b) / math.sqrt(energy), -1, 1))


def angle_delta(first, second, period=180):
    return (second - first + period / 2) % period - period / 2


def distance(a, b):
    return math.hypot(b[0] - a[0], b[1] - a[1])


def quantize(value, places=4):
    return round(float(value), places)
