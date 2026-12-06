from __future__ import annotations

import random
import time
from dataclasses import dataclass, field

from ..domain import DEGRADED_THRESHOLD, GeoPoint, LinkState, MIN_USABLE_QUALITY

RECOVER_THRESHOLD = 0.35
DOWN_RECOVER_THRESHOLD = 0.08
EWMA_ALPHA = 0.35
JAM_FLOOR = 0.05


@dataclass
class Impairment:
    quality_factor: float = 1.0
    loss: float = 0.0
    latency_ms: float = 0.0
    source: str = "api"
    until: float | None = None

    def expired(self, now: float | None = None) -> bool:
        return self.until is not None and (now or time.monotonic()) >= self.until

    def to_dict(self) -> dict:
        left = None if self.until is None else max(0.0, round(self.until - time.monotonic(), 1))
        return {"qualityFactor": round(self.quality_factor, 3), "lossRate": round(self.loss, 3),
                "latencyMs": round(self.latency_ms, 1), "source": self.source, "expiresInS": left}


def combine(items: list[Impairment]) -> Impairment:
    factor, keep, latency = 1.0, 1.0, 0.0
    for i in items:
        factor *= i.quality_factor
        keep *= 1.0 - i.loss
        latency += i.latency_ms
    return Impairment(factor, 1.0 - keep, latency, "+".join(sorted({i.source for i in items})) or "none")


@dataclass
class LinkHealth:
    delivery: float = 1.0
    rtt_ms: float | None = None
    state: LinkState = LinkState.ACTIVE
    samples: int = 0
    transitions: list[tuple[float, str, str, float]] = field(default_factory=list)

    def observe(self, ok: bool, rtt_ms: float | None = None) -> None:
        self.samples += 1
        self.delivery += EWMA_ALPHA * ((1.0 if ok else 0.0) - self.delivery)
        if ok and rtt_ms is not None:
            self.rtt_ms = rtt_ms if self.rtt_ms is None else self.rtt_ms + EWMA_ALPHA * (rtt_ms - self.rtt_ms)

    def classify(self, quality: float, forced_down: bool = False) -> LinkState:
        old = self.state
        if forced_down or quality < MIN_USABLE_QUALITY:
            new = LinkState.DOWN
        elif old is LinkState.DOWN:
            new = LinkState.DOWN if quality < DOWN_RECOVER_THRESHOLD else (
                LinkState.ACTIVE if quality >= RECOVER_THRESHOLD else LinkState.DEGRADED)
        elif old is LinkState.DEGRADED:
            new = LinkState.ACTIVE if quality >= RECOVER_THRESHOLD else LinkState.DEGRADED
        else:
            new = LinkState.DEGRADED if quality < DEGRADED_THRESHOLD else LinkState.ACTIVE
        if new is not old:
            self.transitions.append((time.time(), old.value, new.value, round(quality, 3)))
            del self.transitions[:-20]
        self.state = new
        return new


def roll_loss(loss: float, rng: random.Random | None = None) -> bool:
    return loss > 0 and (rng or random).random() < loss


@dataclass(frozen=True)
class JamZone:
    zone_id: str
    center: GeoPoint
    radius_m: float

    def factor_at(self, point: GeoPoint | None) -> float:
        if point is None or self.radius_m <= 0:
            return 1.0
        d = self.center.distance_to(point)
        if d >= self.radius_m:
            return 1.0
        return JAM_FLOOR + (1.0 - JAM_FLOOR) * (d / self.radius_m) ** 2


def jam_factor(zones, point: GeoPoint | None) -> float:
    f = 1.0
    for z in zones:
        f *= z.factor_at(point)
    return f


def jam_loss(factor: float) -> float:
    return round(min(0.8, max(0.0, 0.5 * (1.0 - factor))), 3)
