from __future__ import annotations

import heapq
from dataclasses import dataclass, field

from ..domain import Drone, DroneType, GeoPoint, MIN_USABLE_QUALITY
from .builders import estimate_link
from .connectivity import ConnectivityAnalyzer
from .routing import RoutePlanner, link_cost
from .topology import MeshTopology

KINDS = ("mesh", "star", "double-star", "tree", "custom")


class PlanError(ValueError):
    pass


@dataclass
class TopologyPlan:
    kind: str
    hive_id: str
    nodes: set[str]
    links: dict[frozenset[str], float] = field(default_factory=dict)
    hubs: list[str] = field(default_factory=list)
    version: int = 0

    @property
    def managed(self) -> bool:
        return self.kind != "mesh"

    def peers_of(self, node: str) -> set[str]:
        return {other for link in self.links if node in link for other in link if other != node}

    def drone_peers(self, drone_id: str) -> set[str]:
        return self.peers_of(drone_id) - {self.hive_id}

    def has_hive_link(self, drone_id: str) -> bool:
        return frozenset((self.hive_id, drone_id)) in self.links

    def covers(self, drone_id: str) -> bool:
        return drone_id in self.nodes

    def to_dict(self) -> dict:
        return {"kind": self.kind, "version": self.version, "managed": self.managed, "hubs": self.hubs,
                "linkCount": len(self.links),
                "links": sorted([sorted(l) + [round(q, 3)] for l, q in self.links.items()])}


class TopologyPlanner:
    def __init__(self, hive_id: str, hive_location: GeoPoint | None, drones: list[Drone],
                 radio_range_m: float, hive_range_m: float, factor=None,
                 avoid: set[frozenset[str]] | None = None) -> None:
        self.hive_id = hive_id
        self.locations: dict[str, GeoPoint | None] = {hive_id: hive_location}
        self.types: dict[str, DroneType] = {}
        for d in drones:
            self.locations[d.drone_id] = d.location
            self.types[d.drone_id] = d.drone_type
        self.drones = sorted(self.types)
        self.radio_range_m = radio_range_m
        self.hive_range_m = hive_range_m
        self.factor = factor or (lambda a, b: 1.0)
        self.avoid = set(avoid or ())

    def quality(self, a: str, b: str) -> float:
        if frozenset((a, b)) in self.avoid:
            return 0.0
        rng = self.hive_range_m if self.hive_id in (a, b) else self.radio_range_m
        q = estimate_link(self.locations.get(a), self.locations.get(b), rng).quality * self.factor(a, b)
        return q if q >= MIN_USABLE_QUALITY else 0.0

    def feasible(self) -> dict[frozenset[str], float]:
        nodes = [self.hive_id, *self.drones]
        out = {}
        for i, a in enumerate(nodes):
            for b in nodes[i + 1:]:
                q = self.quality(a, b)
                if q > 0:
                    out[frozenset((a, b))] = q
        return out

    def build(self, kind: str, hubs: list[str] | None = None,
              links: list[list[str]] | None = None) -> TopologyPlan:
        if kind not in KINDS:
            raise PlanError(f"unknown topology '{kind}', expected one of {', '.join(KINDS)}")
        plan = TopologyPlan(kind, self.hive_id, set(self.drones))
        builder = {"mesh": self._mesh, "star": self._star, "double-star": self._double_star,
                   "tree": self._tree, "custom": self._custom}[kind]
        builder(plan, hubs=hubs, links=links)
        return plan

    def _mesh(self, plan: TopologyPlan, **_) -> None:
        plan.links = self.feasible()

    def _star(self, plan: TopologyPlan, **_) -> None:
        plan.hubs = [self.hive_id]
        for d in self.drones:
            self._add(plan, self.hive_id, d)

    def _double_star(self, plan: TopologyPlan, hubs: list[str] | None = None, **_) -> None:
        hubs = hubs or [d for d in self.drones if self.types[d] is DroneType.RELAY]
        unknown = [h for h in hubs if h not in self.types]
        if unknown:
            raise PlanError(f"unknown hub drone(s): {', '.join(unknown)}")
        if not hubs:
            raise PlanError("double-star needs at least one hub (Relay drone)")
        plan.hubs = list(hubs)
        for i, h in enumerate(hubs):
            self._add(plan, self.hive_id, h)
            for other in hubs[i + 1:]:
                self._add(plan, h, other)
        for d in self.drones:
            if d in hubs:
                continue
            best = max(hubs, key=lambda h: self.quality(h, d))
            if self.quality(best, d) > 0:
                self._add(plan, best, d)
            else:
                self._add(plan, self.hive_id, d)

    def _tree(self, plan: TopologyPlan, **_) -> None:
        feasible = self.feasible()
        adj: dict[str, list[tuple[str, float]]] = {n: [] for n in [self.hive_id, *self.drones]}
        for link, q in feasible.items():
            a, b = tuple(link)
            adj[a].append((b, q))
            adj[b].append((a, q))
        dist = {self.hive_id: 0.0}
        prev: dict[str, str] = {}
        heap = [(0.0, self.hive_id)]
        done: set[str] = set()
        while heap:
            d, node = heapq.heappop(heap)
            if node in done:
                continue
            done.add(node)
            for peer, q in adj[node]:
                nd = d + link_cost(q)
                if nd < dist.get(peer, float("inf")):
                    dist[peer], prev[peer] = nd, node
                    heapq.heappush(heap, (nd, peer))
        plan.hubs = [self.hive_id]
        for child, parent in prev.items():
            self._add(plan, parent, child)

    def _custom(self, plan: TopologyPlan, links: list[list[str]] | None = None, **_) -> None:
        if not links:
            raise PlanError("custom topology needs a list of links, e.g. [[\"HIVE-01\", \"R1\"], [\"R1\", \"S2\"]]")
        for pair in links:
            if len(pair) != 2 or pair[0] == pair[1]:
                raise PlanError(f"bad link {pair}")
            a, b = pair
            for n in (a, b):
                if n != self.hive_id and n not in self.types:
                    raise PlanError(f"unknown node '{n}'")
            if not self._add(plan, a, b):
                raise PlanError(f"link {a} - {b} is out of radio range")

    def _add(self, plan: TopologyPlan, a: str, b: str) -> bool:
        q = self.quality(a, b)
        if q <= 0:
            return False
        plan.links[frozenset((a, b))] = q
        return True

    def as_topology(self, plan: TopologyPlan) -> MeshTopology:
        topo = MeshTopology(self.hive_id, self.locations[self.hive_id])
        for d in self.drones:
            topo.add_drone(Drone(drone_id=d, drone_type=self.types[d], location=self.locations[d]))
        for link, q in plan.links.items():
            a, b = tuple(link)
            topo.connect(a, b, quality=q)
        return topo


def topology_metrics(topology: MeshTopology) -> dict:
    report = ConnectivityAnalyzer(topology).analyze()
    routes = {d: r for d, r in RoutePlanner(topology).routes_from().items() if d not in report.unreachable}
    qualities = [r.quality for r in routes.values()]
    hops = [r.hops for r in routes.values()]
    return {
        "links": sum(1 for a, b, _ in topology.undirected_edges(only_usable=True)
                     if (back := topology.get_link(b, a)) is not None and back.usable
                     and (fwd := topology.get_link(a, b)) is not None and fwd.usable),
        "drones": report.total_drones,
        "coverage": round(report.coverage, 4),
        "unreachable": sorted(report.unreachable),
        "bridges": len(report.bridges),
        "articulationPoints": sorted(report.articulation_points),
        "avgHops": round(sum(hops) / len(hops), 2) if hops else 0.0,
        "maxHops": max(hops) if hops else 0,
        "avgRouteQuality": round(sum(qualities) / len(qualities), 3) if qualities else 0.0,
        "minRouteQuality": round(min(qualities), 3) if qualities else 0.0,
    }
