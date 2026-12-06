from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime

from ..domain import CommandType
from ..domain.models import utc_now
from ..mesh.planner import TopologyPlan, TopologyPlanner, topology_metrics
from ..mesh.registry import DroneRegistry
from ..mesh.routing import RoutePlanner
from ..mesh.topology import MeshTopology
from .delivery import MeshDelivery

log = logging.getLogger("hivemind.topology")


@dataclass
class PhaseResult:
    phase: str
    targets: int = 0
    delivered: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    elapsed_ms: float = 0.0

    def to_dict(self) -> dict:
        return {"phase": self.phase, "targets": self.targets, "delivered": sorted(self.delivered),
                "failed": sorted(self.failed), "elapsedMs": round(self.elapsed_ms, 1)}


@dataclass
class RebuildReport:
    version: int
    kind: str
    hubs: list[str]
    planned_links: int
    before: dict
    expected: dict
    after: dict = field(default_factory=dict)
    phases: list[PhaseResult] = field(default_factory=list)
    converged: bool = False
    total_ms: float = 0.0
    created_at: datetime = field(default_factory=utc_now)
    reason: str = "operator"
    avoided: list = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"version": self.version, "kind": self.kind, "hubs": self.hubs, "plannedLinks": self.planned_links,
                "reason": self.reason, "avoided": self.avoided,
                "before": self.before, "expected": self.expected, "after": self.after,
                "phases": [p.to_dict() for p in self.phases], "converged": self.converged,
                "totalMs": round(self.total_ms, 1), "createdAt": self.created_at.isoformat()}


class TopologyManager:
    def __init__(self, topology: MeshTopology, registry: DroneRegistry, delivery: MeshDelivery,
                 radio_range_m: float, hive_range_m: float, converge_timeout_s: float = 12.0) -> None:
        self.topology = topology
        self.registry = registry
        self.delivery = delivery
        self.radio_range_m = radio_range_m
        self.hive_range_m = hive_range_m
        self.converge_timeout_s = converge_timeout_s
        self.version = 0
        self.plan: TopologyPlan | None = None
        self.history: deque[RebuildReport] = deque(maxlen=20)
        self.requested_hubs: list[str] | None = None
        self._lock = asyncio.Lock()

    def planner(self, avoid: set[frozenset[str]] | None = None) -> TopologyPlanner:
        return TopologyPlanner(self.topology.hive_id, self.topology.hive_location,
                               list(self.topology.drones.values()), self.radio_range_m, self.hive_range_m,
                               factor=self.registry.pair_factor, avoid=avoid)

    @property
    def busy(self) -> bool:
        return self._lock.locked()

    def preview(self, kind: str, hubs: list[str] | None = None, links: list[list[str]] | None = None) -> dict:
        planner = self.planner()
        plan = planner.build(kind, hubs, links)
        return {**plan.to_dict(), "expected": topology_metrics(planner.as_topology(plan))}

    async def rebuild(self, kind: str, hubs: list[str] | None = None, links: list[list[str]] | None = None,
                      push: bool = True, avoid: set[frozenset[str]] | None = None,
                      reason: str = "operator") -> RebuildReport:
        async with self._lock:
            started = time.perf_counter()
            planner = self.planner(avoid)
            plan = planner.build(kind, hubs, links)
            self.version += 1
            plan.version = self.version
            report = RebuildReport(plan.version, kind, plan.hubs, len(plan.links),
                                   topology_metrics(self.topology), topology_metrics(planner.as_topology(plan)),
                                   reason=reason, avoided=sorted(sorted(l) for l in planner.avoid))
            self.requested_hubs = list(hubs) if hubs else None
            log.info("topology v%d: rebuild to %s requested — %d links planned (now %d), expected coverage %.0f%%",
                     plan.version, kind, len(plan.links), report.before["links"],
                     report.expected["coverage"] * 100)

            self.plan = plan
            self.registry.plan = plan
            self.registry.enforce = False
            if push:
                report.phases.append(await self._phase(plan, "add"))
                await self._wait(lambda: self._links_present(plan), self.converge_timeout_s / 2)
                self.delivery.clear_suspects(self._live_links() & set(plan.links))
            self.registry.enforce = True
            self.registry.refresh_all_hive_links()
            if push and plan.managed:
                report.phases.append(await self._phase(plan, "prune"))
            report.converged = await self._wait(lambda: self._converged(plan), self.converge_timeout_s)
            report.after = topology_metrics(self.topology)
            report.total_ms = (time.perf_counter() - started) * 1000
            log.info("topology v%d (%s) %s in %.0f ms: %d links, coverage %.0f%%, %d bridge(s)",
                     plan.version, kind, "converged" if report.converged else "NOT converged yet",
                     report.total_ms, report.after["links"], report.after["coverage"] * 100,
                     report.after["bridges"])
            self.history.appendleft(report)
            return report

    def payload_for(self, plan: TopologyPlan, drone_id: str, phase: str) -> dict:
        peers = []
        for p in sorted(plan.drone_peers(drone_id)):
            ep = self.registry.endpoints.get(p)
            if ep is not None:
                peers.append({"peerId": p, **ep.to_dict()})
        return {"version": plan.version, "kind": plan.kind, "phase": phase, "managed": plan.managed,
                "hiveLink": plan.has_hive_link(drone_id), "peers": peers}

    async def _phase(self, plan: TopologyPlan, phase: str) -> PhaseResult:
        started = time.perf_counter()
        targets = sorted(d for d in plan.nodes if d in self.topology.drones)
        result = PhaseResult(phase, len(targets))
        excluded: set[tuple[str, str]] = set()
        if phase == "prune":
            for a, b, _ in self.topology.undirected_edges():
                if frozenset((a, b)) not in plan.links:
                    excluded |= {(a, b), (b, a)}
        planned_reachable = self._reachable_in_plan(plan)
        hops = {d: r.hops for d, r in RoutePlanner(self.topology).routes_from().items()}
        first = sorted((d for d in targets if d not in planned_reachable), key=lambda d: -hops.get(d, 0))
        rest = [d for d in targets if d in planned_reachable]
        reports = []
        for d in first:
            reports.append(await self.delivery.send(d, CommandType.SET_TOPOLOGY, self.payload_for(plan, d, phase),
                                                    origin="topology"))
        reports += await asyncio.gather(*(
            self.delivery.send(d, CommandType.SET_TOPOLOGY, self.payload_for(plan, d, phase),
                               origin="topology", excluded_links=excluded) for d in rest))
        for r in reports:
            (result.delivered if r.delivered else result.failed).append(r.target)
        result.elapsed_ms = (time.perf_counter() - started) * 1000
        log.info("topology v%d phase %s: delivered to %d/%d drones in %.0f ms%s", plan.version, phase,
                 len(result.delivered), result.targets, result.elapsed_ms,
                 f"; not reached (will sync from their reports): {', '.join(result.failed)}" if result.failed else "")
        return result

    def _reachable_in_plan(self, plan: TopologyPlan) -> set[str]:
        hive = self.topology.hive_id
        seen, stack = {hive}, [hive]
        while stack:
            node = stack.pop()
            for peer in plan.peers_of(node):
                if peer not in seen:
                    seen.add(peer)
                    stack.append(peer)
        return seen - {hive}

    def _live_links(self) -> set[frozenset[str]]:
        live = set()
        for a, b, _ in self.topology.undirected_edges():
            ab, ba = self.topology.get_link(a, b), self.topology.get_link(b, a)
            if ab is not None and ba is not None and ab.usable and ba.usable:
                live.add(frozenset((a, b)))
        return live

    def _links_present(self, plan: TopologyPlan) -> bool:
        live = self._live_links()
        return all(link in live for link in plan.links if all(n in self.topology.nodes() for n in link))

    def _converged(self, plan: TopologyPlan) -> bool:
        wanted = {l for l in plan.links if all(n in self.topology.nodes() for n in l)}
        if plan.managed:
            return self._live_links() == wanted
        present = {frozenset((a, b)) for a, b, _ in self.topology.undirected_edges()}
        return wanted <= present

    @staticmethod
    async def _wait(cond, timeout_s: float, step: float = 0.2) -> bool:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if cond():
                return True
            await asyncio.sleep(step)
        return cond()

    def status(self) -> dict:
        plan = self.plan
        return {"version": self.version, "plan": plan.to_dict() if plan else {"kind": "mesh", "managed": False},
                "live": topology_metrics(self.topology),
                "converged": self._converged(plan) if plan else True}
