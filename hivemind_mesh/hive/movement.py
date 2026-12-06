from __future__ import annotations

import math
from dataclasses import dataclass

from ..domain import GeoPoint

ARRIVAL_TOLERANCE_M = 1.0


@dataclass(frozen=True)
class Step:
    location: GeoPoint
    arrived: bool
    remaining_m: float


def step_towards(current: GeoPoint, target: GeoPoint, speed_mps: float, dt_s: float) -> Step:
    east, north = current.offset_to(target)
    distance = math.hypot(east, north)
    travel = max(speed_mps, 0.0) * max(dt_s, 0.0)
    if distance <= ARRIVAL_TOLERANCE_M or travel >= distance:
        return Step(target, True, 0.0)
    k = travel / distance
    return Step(current.offset(east * k, north * k), False, distance - travel)
