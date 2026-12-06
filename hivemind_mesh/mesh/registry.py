from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from ..domain import Drone, DroneType, GeoPoint, HiveState, LinkInfo, MIN_USABLE_QUALITY
from ..domain.models import utc_now
from .builders import estimate_link
from .topology import MeshTopology

if TYPE_CHECKING:
    from .planner import TopologyPlan

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Endpoint:
    host: str
    port: int
    scheme: str = "http"

    @property
    def base_url(self) -> str:
        return f"{self.scheme}://{self.host}:{self.port}"

    def to_dict(self) -> dict:
        return {"host": self.host, "port": self.port, "scheme": self.scheme}


@dataclass
class PeerSuggestion:
    peer_id: str
    endpoint: Endpoint
    expected_quality: float

    def to_dict(self) -> dict:
        return {"peerId": self.peer_id, **self.endpoint.to_dict(),
                "expectedQuality": round(self.expected_quality, 4)}


@dataclass
class JoinResult:
    drone: Drone
    rejoined: bool
    location: GeoPoint | None
    hive_link: LinkInfo | None
    peers: list[PeerSuggestion] = field(default_factory=list)


class DroneRegistry:
    def __init__(self, topology: MeshTopology, radio_range_m: float, hive_range_m: float) -> None:
        self.topology = topology
        self.radio_range_m = radio_range_m
        self.hive_range_m = hive_range_m
        self.endpoints: dict[str, Endpoint] = {}
        self.offsets: dict[str, tuple[float, float]] = {}
        self.last_seen: dict[str, datetime] = {}
        self.joined_at: dict[str, datetime] = {}
        self.plan: TopologyPlan | None = None
        self.enforce = False
        self.pair_factor = lambda a, b: 1.0

    def expected_location(self, drone_id: str) -> GeoPoint | None:
        hive = self.topology.hive_location
        if hive is None or drone_id not in self.offsets:
            return None
        east, north = self.offsets[drone_id]
        return hive.offset(east, north)

    def join(self, drone_id: str, drone_type: str, endpoint: Endpoint,
             offset_m: tuple[float, float] | None = None,
             location: GeoPoint | None = None, height: float = 0.0) -> JoinResult:
        rejoined = self.topology.has_node(drone_id)
        if rejoined:
            self.topology.remove_drone(drone_id)
        if offset_m is not None:
            self.offsets[drone_id] = offset_m
        loc = location or self.expected_location(drone_id)

        drone = Drone(drone_id=drone_id, drone_type=DroneType(drone_type), host=endpoint.host,
                      port=endpoint.port, location=loc, height=height)
        self.topology.add_drone(drone)
        self.endpoints[drone_id] = endpoint
        self.last_seen[drone_id] = self.joined_at[drone_id] = utc_now()

        hive_link = self.refresh_hive_link(drone_id)
        peers = self.suggest_peers(drone_id)
        log.info("drone %s (%s) %s at %s; hive link q=%s; suggested peers: %s",
                 drone_id, drone_type, "re-joined" if rejoined else "joined",
                 f"{loc.lat:.5f},{loc.lon:.5f}" if loc else "unknown",
                 f"{hive_link.quality:.2f}" if hive_link else "none",
                 [p.peer_id for p in peers])
        return JoinResult(drone, rejoined, loc, hive_link, peers)

    def leave(self, drone_id: str) -> bool:
        removed = self.topology.remove_drone(drone_id) is not None
        for d in (self.endpoints, self.offsets, self.last_seen, self.joined_at):
            d.pop(drone_id, None)
        if removed:
            log.info("drone %s left the swarm", drone_id)
        return removed

    def report(self, drone_id: str, links: list[LinkInfo], location: GeoPoint | None = None,
               state: HiveState | None = None) -> list[PeerSuggestion]:
        drone = self.topology.get_drone(drone_id)
        if location is not None:
            drone.location = location
        if state is not None:
            drone.state = state
        drone.last_seen = self.last_seen[drone_id] = utc_now()

        peer_links = [l for l in links if l.peer_id != self.topology.hive_id]
        self.topology.replace_links(drone_id, peer_links)
        self.refresh_hive_link(drone_id)
        return self.suggest_peers(drone_id)

    def refresh_hive_link(self, drone_id: str) -> LinkInfo | None:
        hive_id = self.topology.hive_id
        drone = self.topology.get_drone(drone_id)
        est = estimate_link(self.topology.hive_location, drone.location, self.hive_range_m)
        factor = self.pair_factor(hive_id, drone_id)
        if factor < 1.0:
            est = type(est)(round(est.quality * factor, 4), est.latency_ms)
        existing = self.topology.get_link(hive_id, drone_id)
        reverse = self.topology.get_link(drone_id, hive_id)
        if self._hive_link_forbidden(drone_id):
            if existing is not None or reverse is not None:
                self.topology.disconnect(hive_id, drone_id)
                log.info("hive link with %s removed: not in topology v%d (%s)", drone_id,
                         self.plan.version, self.plan.kind)
            return None
        if est.quality < MIN_USABLE_QUALITY:
            if existing is not None or reverse is not None:
                self.topology.disconnect(hive_id, drone_id)
                log.warning("drone %s is out of HiveMind radio range", drone_id)
            return None
        if existing is None or reverse is None:
            self.topology.connect(hive_id, drone_id, est.quality, est.latency_ms)
        elif abs(existing.quality - est.quality) > 1e-3:
            self.topology.set_link_quality(hive_id, drone_id, est.quality, est.latency_ms)
        return self.topology.get_link(hive_id, drone_id)

    def refresh_all_hive_links(self) -> None:
        for drone_id in list(self.topology.drones):
            self.refresh_hive_link(drone_id)

    def _managed(self, drone_id: str) -> bool:
        return self.plan is not None and self.plan.managed and self.plan.covers(drone_id)

    def _hive_link_forbidden(self, drone_id: str) -> bool:
        return self.enforce and self._managed(drone_id) and not self.plan.has_hive_link(drone_id)

    def topology_info(self, drone_id: str) -> dict:
        if self.plan is None:
            return {"version": 0, "kind": "mesh", "managed": False}
        info = {"version": self.plan.version, "kind": self.plan.kind, "managed": self._managed(drone_id),
                "enforce": self.enforce}
        if info["managed"]:
            info["allowed"] = sorted(self.plan.drone_peers(drone_id))
            info["hiveLink"] = self.plan.has_hive_link(drone_id)
        return info

    def suggest_peers(self, drone_id: str) -> list[PeerSuggestion]:
        me = self.topology.get_drone(drone_id)
        allowed = self.plan.drone_peers(drone_id) if self._managed(drone_id) else None
        result = []
        for other_id, other in self.topology.drones.items():
            if other_id == drone_id or other_id in me.links or other_id not in self.endpoints:
                continue
            if allowed is not None and other_id not in allowed:
                continue
            est = estimate_link(me.location, other.location, self.radio_range_m)
            if me.location is None or other.location is None or \
                    est.quality * self.pair_factor(drone_id, other_id) < MIN_USABLE_QUALITY:
                continue
            result.append(PeerSuggestion(other_id, self.endpoints[other_id], est.quality))
        return sorted(result, key=lambda p: -p.expected_quality)

    def stale(self, timeout_s: float) -> list[str]:
        limit = utc_now() - timedelta(seconds=timeout_s)
        return [d for d, seen in self.last_seen.items() if seen < limit]

    def to_list(self) -> list[dict]:
        out = []
        for drone_id, drone in self.topology.drones.items():
            d = drone.to_dict()
            ep = self.endpoints.get(drone_id)
            d["endpoint"] = ep.to_dict() if ep else None
            d["secondsSinceReport"] = round((utc_now() - self.last_seen[drone_id]).total_seconds(), 1) \
                if drone_id in self.last_seen else None
            out.append(d)
        return out
