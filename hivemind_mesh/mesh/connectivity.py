from __future__ import annotations

import sys
from collections import deque
from dataclasses import dataclass, field

from .topology import MeshTopology


@dataclass
class ConnectivityReport:
    hive_id: str
    total_drones: int
    reachable: set[str] = field(default_factory=set)
    unreachable: set[str] = field(default_factory=set)
    components: list[set[str]] = field(default_factory=list)
    bridges: list[tuple[str, str]] = field(default_factory=list)
    articulation_points: set[str] = field(default_factory=set)

    @property
    def fully_connected(self) -> bool:
        return not self.unreachable

    @property
    def coverage(self) -> float:
        return 1.0 if self.total_drones == 0 else len(self.reachable) / self.total_drones

    def to_dict(self) -> dict:
        return {
            "hiveId": self.hive_id,
            "fullyConnected": self.fully_connected,
            "coverage": round(self.coverage, 4),
            "totalDrones": self.total_drones,
            "reachable": sorted(self.reachable),
            "unreachable": sorted(self.unreachable),
            "components": [sorted(c) for c in self.components],
            "bridges": [list(b) for b in self.bridges],
            "articulationPoints": sorted(self.articulation_points),
        }


class ConnectivityAnalyzer:
    def __init__(self, topology: MeshTopology) -> None:
        self.topology = topology

    def _undirected_adjacency(self) -> dict[str, set[str]]:
        adj: dict[str, set[str]] = {n: set() for n in self.topology.nodes()}
        for a in self.topology.nodes():
            for b in self.topology.neighbours(a, only_usable=True):
                back = self.topology.get_link(b, a)
                if back is not None and back.usable:
                    adj[a].add(b)
                    adj[b].add(a)
        return adj

    @staticmethod
    def _bfs(adj: dict[str, set[str]], start: str) -> set[str]:
        seen = {start}
        queue = deque([start])
        while queue:
            node = queue.popleft()
            for peer in adj[node]:
                if peer not in seen:
                    seen.add(peer)
                    queue.append(peer)
        return seen

    def analyze(self) -> ConnectivityReport:
        topo = self.topology
        adj = self._undirected_adjacency()

        reachable_nodes = self._bfs(adj, topo.hive_id)
        report = ConnectivityReport(hive_id=topo.hive_id, total_drones=len(topo.drones))
        report.reachable = reachable_nodes - {topo.hive_id}
        report.unreachable = set(topo.drones) - report.reachable

        unvisited = set(adj)
        while unvisited:
            start = topo.hive_id if topo.hive_id in unvisited else next(iter(sorted(unvisited)))
            comp = self._bfs(adj, start)
            report.components.append(comp)
            unvisited -= comp

        report.bridges, report.articulation_points = self._tarjan(adj)
        return report

    @staticmethod
    def _tarjan(adj: dict[str, set[str]]) -> tuple[list[tuple[str, str]], set[str]]:
        sys.setrecursionlimit(max(10_000, sys.getrecursionlimit()))
        tin: dict[str, int] = {}
        low: dict[str, int] = {}
        bridges: list[tuple[str, str]] = []
        cut_vertices: set[str] = set()
        timer = 0

        def dfs(v: str, parent: str | None) -> None:
            nonlocal timer
            tin[v] = low[v] = timer
            timer += 1
            children = 0
            for to in sorted(adj[v]):
                if to == parent:
                    continue
                if to in tin:
                    low[v] = min(low[v], tin[to])
                else:
                    dfs(to, v)
                    low[v] = min(low[v], low[to])
                    if low[to] > tin[v]:
                        bridges.append(tuple(sorted((v, to))))  # type: ignore[arg-type]
                    if low[to] >= tin[v] and parent is not None:
                        cut_vertices.add(v)
                    children += 1
            if parent is None and children > 1:
                cut_vertices.add(v)

        for node in sorted(adj):
            if node not in tin:
                dfs(node, None)
        return sorted(bridges), cut_vertices
