from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import httpx

from ..domain import CommandType, MeshCommand
from ..domain.models import utc_now
from ..mesh import NoRouteError, RoutePlanner
from ..mesh.registry import DroneRegistry
from ..mesh.topology import MeshTopology, TopologyError

log = logging.getLogger("hivemind.mesh")

RELAY_PATH = "/api/v1/mesh/relay"


@dataclass
class Attempt:
    number: int
    route: list[str]
    quality: float
    delivered: bool = False
    failed_link: tuple[str, str] | None = None
    reason: str = ""
    elapsed_ms: float = 0.0

    def to_dict(self) -> dict:
        return {"attempt": self.number, "route": self.route, "hops": len(self.route) - 1,
                "routeQuality": round(self.quality, 4), "delivered": self.delivered,
                "failedLink": list(self.failed_link) if self.failed_link else None,
                "reason": self.reason, "elapsedMs": round(self.elapsed_ms, 2)}


@dataclass
class DeliveryReport:
    command_id: str
    target: str
    command_type: str
    origin: str
    delivered: bool = False
    attempts: list[Attempt] = field(default_factory=list)
    trace: list[dict] = field(default_factory=list)
    result: dict | None = None
    reason: str = ""
    total_ms: float = 0.0
    created_at: datetime = field(default_factory=utc_now)

    @property
    def route(self) -> list[str]:
        return self.attempts[-1].route if self.attempts else []

    def to_dict(self) -> dict:
        return {"commandId": self.command_id, "target": self.target, "commandType": self.command_type,
                "origin": self.origin, "delivered": self.delivered, "route": self.route,
                "hops": max(len(self.route) - 1, 0), "attempts": [a.to_dict() for a in self.attempts],
                "trace": self.trace, "result": self.result, "reason": self.reason,
                "totalMs": round(self.total_ms, 2), "createdAt": self.created_at.isoformat()}


class MeshDelivery:
    def __init__(self, topology: MeshTopology, registry: DroneRegistry, http: httpx.AsyncClient,
                 hop_timeout_s: float = 2.0, max_attempts: int = 3, suspect_ttl_s: float = 10.0,
                 history_size: int = 50) -> None:
        self.topology = topology
        self.registry = registry
        self.http = http
        self.hop_timeout_s = hop_timeout_s
        self.max_attempts = max_attempts
        self.suspect_ttl_s = suspect_ttl_s
        self.suspects: dict[tuple[str, str], datetime] = {}
        self.history: deque[DeliveryReport] = deque(maxlen=history_size)

    def suspect_links(self) -> set[tuple[str, str]]:
        now = utc_now()
        self.suspects = {link: until for link, until in self.suspects.items() if until > now}
        return set(self.suspects)

    def clear_suspects(self, links) -> int:
        wanted = {frozenset(l) for l in links}
        before = len(self.suspects)
        self.suspects = {l: t for l, t in self.suspects.items() if frozenset(l) not in wanted}
        return before - len(self.suspects)

    def mark_suspect(self, a: str, b: str) -> None:
        self.suspects[(a, b)] = utc_now() + timedelta(seconds=self.suspect_ttl_s)

    async def send(self, target: str, command_type: CommandType, payload: dict | None = None,
                   origin: str = "api", excluded_links: set[tuple[str, str]] | None = None) -> DeliveryReport:
        started = time.perf_counter()
        report = DeliveryReport(uuid.uuid4().hex, target, command_type.value, origin)
        short = report.command_id[:8]
        excluded: set[tuple[str, str]] = set(excluded_links or ())

        for number in range(1, self.max_attempts + 1):
            try:
                route = RoutePlanner(self.topology).route(target, excluded_links=excluded | self.suspect_links())
            except (NoRouteError, TopologyError) as exc:
                report.reason = f"no route to {target}: {exc}"
                log.error("cmd %s %s -> %s: no route (attempt %d)", short, command_type.value, target, number)
                break

            attempt = Attempt(number, list(route.nodes), route.quality)
            report.attempts.append(attempt)
            log.info("cmd %s %s -> %s: attempt %d via %s (P=%.3f)", short, command_type.value, target,
                     number, " -> ".join(route.nodes), route.quality)
            t0 = time.perf_counter()
            outcome = await self._send_first_hop(report.command_id, command_type, payload, attempt.route, origin)
            attempt.elapsed_ms = (time.perf_counter() - t0) * 1000

            if outcome.get("delivered"):
                attempt.delivered = True
                report.delivered = True
                report.result = outcome.get("result")
                report.trace = [{"node": self.topology.hive_id, "hop": 0, "action": "sent",
                                 "next": attempt.route[1], "ms": round(attempt.elapsed_ms, 2)},
                                *outcome.get("trace", [])]
                log.info("cmd %s delivered to %s in %.1f ms, %d hop(s)", short, target,
                         attempt.elapsed_ms, len(attempt.route) - 1)
                break

            attempt.reason = outcome.get("reason", "unknown error")
            failed = outcome.get("failedLink")
            if not failed:
                report.reason = attempt.reason
                log.error("cmd %s rejected: %s", short, attempt.reason)
                break
            attempt.failed_link = (failed[0], failed[1])
            excluded.add(attempt.failed_link)
            self.mark_suspect(*attempt.failed_link)
            log.warning("cmd %s NACK: link %s -> %s failed (%s), re-routing", short, failed[0], failed[1],
                        attempt.reason)
        else:
            report.reason = f"not delivered after {self.max_attempts} attempts"

        report.total_ms = (time.perf_counter() - started) * 1000
        self.history.appendleft(report)
        return report

    async def broadcast(self, command_type: CommandType, payload: dict | None = None,
                        origin: str = "poll") -> list[DeliveryReport]:
        targets = sorted(self.topology.drones)
        return list(await asyncio.gather(*(self.send(t, command_type, payload, origin) for t in targets)))

    async def _send_first_hop(self, command_id: str, command_type: CommandType, payload: dict | None,
                              route: list[str], origin: str) -> dict:
        hive, first = route[0], route[1]
        endpoint = self.registry.endpoints.get(first)
        if endpoint is None:
            return {"delivered": False, "failedLink": [hive, first], "reason": f"no endpoint for {first}"}
        envelope = MeshCommand(target_drone_id=route[-1], command_type=command_type, payload=payload,
                               route=route, hop_index=1, command_id=command_id, origin=origin,
                               hop_timeout_s=self.hop_timeout_s)
        timeout = self.hop_timeout_s * (len(route) - 1)
        try:
            resp = await self.http.post(endpoint.base_url + RELAY_PATH, json=envelope.to_dict(), timeout=timeout)
        except httpx.HTTPError as exc:
            detail = str(exc).strip()
            reason = f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__
            return {"delivered": False, "failedLink": [hive, first], "reason": reason[:240]}
        try:
            data = resp.json()
        except ValueError:
            return {"delivered": False, "failedLink": [hive, first], "reason": f"bad response {resp.status_code}"}
        if resp.status_code != 200:
            return {"delivered": False, "reason": str(data.get("reason") or data.get("detail") or resp.status_code)}
        return data

    def recent(self, limit: int = 10) -> list[dict]:
        return [r.to_dict() for r in list(self.history)[:limit]]
