from __future__ import annotations

from dataclasses import dataclass

from ..domain import DroneType, GeoPoint, TopologyKind
from ..logging_config import get_logger
from .topology import MeshTopology, TopologyError

log = get_logger(__name__)

DEFAULT_RADIO_RANGE_M = 4_000.0
DEFAULT_HIVE_RANGE_M = 6_500.0
Q_MAX = 0.98
DEFAULT_QUALITY = 0.9


@dataclass(frozen=True)
class LinkEstimate:
    quality: float
    latency_ms: float


def estimate_link(a: GeoPoint | None, b: GeoPoint | None, radio_range_m: float) -> LinkEstimate:
    if a is None or b is None:
        return LinkEstimate(DEFAULT_QUALITY, 20.0)
    d = a.distance_to(b)
    if d >= radio_range_m:
        return LinkEstimate(0.0, 0.0)
    quality = Q_MAX * (1.0 - (d / radio_range_m) ** 2)
    return LinkEstimate(round(quality, 4), round(5.0 + d / 200.0, 2))


class TopologyBuilder:
    def __init__(
        self,
        topology: MeshTopology,
        radio_range_m: float = DEFAULT_RADIO_RANGE_M,
        hive_range_m: float = DEFAULT_HIVE_RANGE_M,
    ) -> None:
        self.topo = topology
        self.radio_range_m = radio_range_m
        self.hive_range_m = hive_range_m

    def build(self, kind: TopologyKind | str, **kwargs) -> int:
        kind = TopologyKind(kind)
        handler = {
            TopologyKind.STAR: self.star,
            TopologyKind.DOUBLE_STAR: self.double_star,
            TopologyKind.TREE: self.tree,
            TopologyKind.PROXIMITY: self.proximity,
        }[kind]
        created = handler(**kwargs)
        log.info("topology rebuilt as %s: %d links", kind.value, created)
        return created

    def star(self) -> int:
        self.topo.clear_links()
        created = 0
        for drone_id in self.topo.drones:
            created += self._link(self.topo.hive_id, drone_id, self.hive_range_m)
        return created

    def double_star(self, second_hub: str | None = None) -> int:
        hub = second_hub or self._pick_relay()
        if hub is None:
            raise TopologyError("double star needs at least one Relay drone")
        self.topo.clear_links()
        hive = self.topo.hive_id
        created = self._link(hive, hub, self.hive_range_m)
        for drone_id in self.topo.drones:
            if drone_id == hub:
                continue
            created += self._link(hive, drone_id, self.hive_range_m)
            created += self._link(hub, drone_id, self.radio_range_m)
        return created

    def tree(self) -> int:
        self.topo.clear_links()
        hive = self.topo.hive_id
        relays = [d.drone_id for d in self.topo.drones.values() if d.drone_type is DroneType.RELAY]
        created = sum(self._link(hive, r, self.hive_range_m) for r in relays)
        for drone_id, drone in self.topo.drones.items():
            if drone_id in relays:
                continue
            candidates = [(hive, self.hive_range_m)] + [(r, self.radio_range_m) for r in relays]
            best = max(
                candidates,
                key=lambda c: estimate_link(self.topo.location_of(c[0]), drone.location, c[1]).quality,
            )
            created += self._link(best[0], drone_id, best[1])
        return created

    def proximity(self, include_hive: bool = True) -> int:
        self.topo.clear_links()
        nodes = list(self.topo.drones)
        created = 0
        for i, a in enumerate(nodes):
            for b in nodes[i + 1:]:
                created += self._link(a, b, self.radio_range_m)
        if include_hive:
            for d in nodes:
                created += self._link(self.topo.hive_id, d, self.hive_range_m)
        return created

    def _link(self, a: str, b: str, range_m: float) -> int:
        est = estimate_link(self.topo.location_of(a), self.topo.location_of(b), range_m)
        if est.quality <= 0:
            return 0
        self.topo.connect(a, b, quality=est.quality, latency_ms=est.latency_ms)
        return 1

    def _pick_relay(self) -> str | None:
        relays = [d for d in self.topo.drones.values() if d.drone_type is DroneType.RELAY]
        if not relays:
            return None
        hive_loc = self.topo.hive_location
        if hive_loc is None:
            return relays[0].drone_id
        located = [d.location for d in self.topo.drones.values() if d.location]
        if not located:
            return relays[0].drone_id
        centre = GeoPoint(sum(p.lat for p in located) / len(located),
                          sum(p.lon for p in located) / len(located))
        return min(relays, key=lambda r: r.location.distance_to(centre) if r.location else 1e12).drone_id
