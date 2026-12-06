from __future__ import annotations

from dataclasses import dataclass
from typing import Iterator

from ..domain import Drone, GeoPoint, LinkInfo, LinkState
from ..domain.models import utc_now
from ..logging_config import get_logger

log = get_logger(__name__)


class TopologyError(Exception):
    pass


@dataclass(frozen=True)
class Edge:
    source: str
    target: str
    link: LinkInfo


class MeshTopology:
    def __init__(self, hive_id: str, hive_location: GeoPoint | None = None) -> None:
        self.hive_id = hive_id
        self.hive_location = hive_location
        self.drones: dict[str, Drone] = {}
        self.hive_links: dict[str, LinkInfo] = {}
        self.version = 0

    def add_drone(self, drone: Drone) -> None:
        if drone.drone_id == self.hive_id:
            raise TopologyError("drone id clashes with hive id")
        self.drones[drone.drone_id] = drone
        self._touch()
        log.debug("drone %s (%s) added to topology", drone.drone_id, drone.drone_type.value)

    def remove_drone(self, drone_id: str) -> Drone | None:
        drone = self.drones.pop(drone_id, None)
        if drone is None:
            return None
        for node in self.nodes():
            self._links_of(node).pop(drone_id, None)
        self._touch()
        log.info("drone %s removed from topology", drone_id)
        return drone

    def nodes(self) -> list[str]:
        return [self.hive_id, *self.drones.keys()]

    def has_node(self, node_id: str) -> bool:
        return node_id == self.hive_id or node_id in self.drones

    def location_of(self, node_id: str) -> GeoPoint | None:
        if node_id == self.hive_id:
            return self.hive_location
        return self.get_drone(node_id).location

    def get_drone(self, drone_id: str) -> Drone:
        try:
            return self.drones[drone_id]
        except KeyError as exc:
            raise TopologyError(f"unknown drone '{drone_id}'") from exc

    def connect(
        self,
        a: str,
        b: str,
        quality: float = 1.0,
        latency_ms: float = 20.0,
        bidirectional: bool = True,
    ) -> None:
        self._check_pair(a, b)
        self._links_of(a)[b] = LinkInfo(peer_id=b, quality=quality, latency_ms=latency_ms)
        if bidirectional:
            self._links_of(b)[a] = LinkInfo(peer_id=a, quality=quality, latency_ms=latency_ms)
        self._touch()

    def disconnect(self, a: str, b: str, bidirectional: bool = True) -> None:
        self._check_pair(a, b)
        self._links_of(a).pop(b, None)
        if bidirectional:
            self._links_of(b).pop(a, None)
        self._touch()

    def set_link_quality(
        self,
        a: str,
        b: str,
        quality: float,
        latency_ms: float | None = None,
        bidirectional: bool = True,
    ) -> None:
        pairs = [(a, b), (b, a)] if bidirectional else [(a, b)]
        for src, dst in pairs:
            link = self.get_link(src, dst)
            if link is None:
                raise TopologyError(f"link {src}->{dst} does not exist")
            old_state = link.state
            if not 0.0 <= quality <= 1.0:
                raise ValueError("quality must be in [0, 1]")
            link.quality = quality
            if latency_ms is not None:
                link.latency_ms = latency_ms
            link.forced_down = False
            link.updated_at = utc_now()
            if link.state is not old_state:
                log.warning("link %s->%s: %s -> %s (q=%.2f)", src, dst,
                            old_state.value, link.state.value, quality)
        self._touch()

    def set_link_down(self, a: str, b: str, down: bool = True, bidirectional: bool = True) -> None:
        pairs = [(a, b), (b, a)] if bidirectional else [(a, b)]
        for src, dst in pairs:
            link = self.get_link(src, dst)
            if link is None:
                raise TopologyError(f"link {src}->{dst} does not exist")
            link.forced_down = down
            link.updated_at = utc_now()
        log.warning("link %s<->%s forced %s", a, b, "DOWN" if down else "UP")
        self._touch()

    def replace_links(self, node_id: str, links: list[LinkInfo]) -> None:
        if not self.has_node(node_id):
            raise TopologyError(f"unknown node '{node_id}'")
        target = self._links_of(node_id)
        target.clear()
        for link in links:
            if self.has_node(link.peer_id) and link.peer_id != node_id:
                target[link.peer_id] = link
        self._touch()

    def clear_links(self) -> None:
        for node in self.nodes():
            self._links_of(node).clear()
        self._touch()

    def get_link(self, a: str, b: str) -> LinkInfo | None:
        if not self.has_node(a):
            return None
        return self._links_of(a).get(b)

    def neighbours(self, node_id: str, only_usable: bool = True) -> list[str]:
        return [
            peer for peer, link in self._links_of(node_id).items()
            if (link.usable or not only_usable) and self.has_node(peer)
        ]

    def edges(self, only_usable: bool = False) -> Iterator[Edge]:
        for node in self.nodes():
            for peer, link in self._links_of(node).items():
                if only_usable and not link.usable:
                    continue
                yield Edge(node, peer, link)

    def undirected_edges(self, only_usable: bool = False) -> list[tuple[str, str, LinkInfo]]:
        seen: dict[frozenset[str], tuple[str, str, LinkInfo]] = {}
        for e in self.edges(only_usable=False):
            key = frozenset((e.source, e.target))
            prev = seen.get(key)
            if prev is None or e.link.quality < prev[2].quality or not e.link.usable:
                seen[key] = (e.source, e.target, e.link)
        result = list(seen.values())
        if only_usable:
            result = [r for r in result if r[2].usable]
        return result

    def link_state_counts(self) -> dict[LinkState, int]:
        counts = {state: 0 for state in LinkState}
        for _, _, link in self.undirected_edges():
            counts[link.state] += 1
        return counts

    def snapshot(self) -> dict:
        return {
            "hiveId": self.hive_id,
            "version": self.version,
            "drones": [d.to_dict() for d in self.drones.values()],
            "links": [
                {"a": a, "b": b, **link.to_dict()} for a, b, link in self.undirected_edges()
            ],
        }

    def _links_of(self, node_id: str) -> dict[str, LinkInfo]:
        if node_id == self.hive_id:
            return self.hive_links
        try:
            return self.drones[node_id].links
        except KeyError as exc:
            raise TopologyError(f"unknown node '{node_id}'") from exc

    def _check_pair(self, a: str, b: str) -> None:
        if a == b:
            raise TopologyError("self-loops are not allowed")
        for n in (a, b):
            if not self.has_node(n):
                raise TopologyError(f"unknown node '{n}'")

    def _touch(self) -> None:
        self.version += 1

    def __len__(self) -> int:
        return len(self.drones)

    def __repr__(self) -> str:
        return (f"MeshTopology(hive={self.hive_id!r}, drones={len(self.drones)}, "
                f"links={len(self.undirected_edges())}, v={self.version})")
