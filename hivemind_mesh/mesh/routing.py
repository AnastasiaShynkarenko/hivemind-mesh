from __future__ import annotations

import heapq
import math
from dataclasses import dataclass, field

from ..domain import Route
from .topology import MeshTopology, TopologyError

DEFAULT_HOP_PENALTY = 0.01
FEWEST_HOPS_PENALTY = 1000.0


class NoRouteError(Exception):
    pass


def link_cost(quality: float, hop_penalty: float = DEFAULT_HOP_PENALTY) -> float:
    if quality <= 0:
        return math.inf
    return -math.log(quality) + hop_penalty


@dataclass
class ShortestPathTree:
    source: str
    dist: dict[str, float] = field(default_factory=dict)
    prev: dict[str, str] = field(default_factory=dict)

    def reachable(self) -> set[str]:
        return set(self.dist)

    def path_to(self, target: str) -> list[str]:
        if target not in self.dist:
            raise NoRouteError(f"{target} is unreachable from {self.source}")
        path = [target]
        while path[-1] != self.source:
            path.append(self.prev[path[-1]])
        path.reverse()
        return path


class RoutePlanner:
    def __init__(self, topology: MeshTopology, hop_penalty: float = DEFAULT_HOP_PENALTY) -> None:
        self.topology = topology
        self.hop_penalty = hop_penalty

    def shortest_path_tree(
        self,
        source: str,
        excluded_nodes: set[str] | None = None,
        excluded_links: set[tuple[str, str]] | None = None,
    ) -> ShortestPathTree:
        if not self.topology.has_node(source):
            raise TopologyError(f"unknown node '{source}'")
        excluded_nodes = excluded_nodes or set()
        excluded_links = excluded_links or set()

        tree = ShortestPathTree(source=source)
        tree.dist[source] = 0.0
        heap: list[tuple[float, str]] = [(0.0, source)]
        visited: set[str] = set()

        while heap:
            d, node = heapq.heappop(heap)
            if node in visited:
                continue
            visited.add(node)
            for peer in self.topology.neighbours(node, only_usable=True):
                if peer in excluded_nodes or (node, peer) in excluded_links:
                    continue
                link = self.topology.get_link(node, peer)
                assert link is not None
                nd = d + link_cost(link.quality, self.hop_penalty)
                if nd < tree.dist.get(peer, math.inf):
                    tree.dist[peer] = nd
                    tree.prev[peer] = node
                    heapq.heappush(heap, (nd, peer))
        return tree

    def route(
        self,
        target: str,
        source: str | None = None,
        excluded_nodes: set[str] | None = None,
        excluded_links: set[tuple[str, str]] | None = None,
    ) -> Route:
        source = source or self.topology.hive_id
        if not self.topology.has_node(target):
            raise TopologyError(f"unknown node '{target}'")
        tree = self.shortest_path_tree(source, excluded_nodes, excluded_links)
        return self._build_route(tree.path_to(target))

    def routes_from(self, source: str | None = None) -> dict[str, Route]:
        source = source or self.topology.hive_id
        tree = self.shortest_path_tree(source)
        return {
            node: self._build_route(tree.path_to(node))
            for node in tree.reachable()
            if node != source
        }

    def fewest_hops(self, target: str, source: str | None = None) -> Route:
        planner = RoutePlanner(self.topology, hop_penalty=FEWEST_HOPS_PENALTY)
        route = planner.route(target, source)
        return self._build_route(list(route.nodes))

    def k_shortest(self, target: str, k: int = 3, source: str | None = None,
                   excluded_links: set[tuple[str, str]] | None = None) -> list[Route]:
        source = source or self.topology.hive_id
        excluded_links = set(excluded_links or ())
        found = [self.route(target, source, excluded_links=excluded_links)]
        seen = {found[0].nodes}
        candidates: list[tuple[float, tuple[str, ...]]] = []
        while len(found) < k:
            last = found[-1].nodes
            for i in range(len(last) - 1):
                root = last[: i + 1]
                blocked = set(excluded_links)
                for r in found:
                    if r.nodes[: i + 1] == root and len(r.nodes) > i + 1:
                        blocked.add((r.nodes[i], r.nodes[i + 1]))
                try:
                    spur = self.shortest_path_tree(root[-1], set(root[:-1]), blocked).path_to(target)
                except NoRouteError:
                    continue
                nodes = root[:-1] + tuple(spur)
                if nodes not in seen:
                    seen.add(nodes)
                    heapq.heappush(candidates, (self._build_route(list(nodes)).cost, nodes))
            if not candidates:
                break
            found.append(self._build_route(list(heapq.heappop(candidates)[1])))
        return found

    def _build_route(self, nodes: list[str]) -> Route:
        quality, latency, cost = 1.0, 0.0, 0.0
        for a, b in zip(nodes, nodes[1:]):
            link = self.topology.get_link(a, b)
            assert link is not None
            quality *= link.quality
            latency += link.latency_ms
            cost += link_cost(link.quality, self.hop_penalty)
        return Route(nodes=tuple(nodes), cost=cost, quality=quality, latency_ms=latency)
