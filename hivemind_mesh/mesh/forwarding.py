from __future__ import annotations

import random
from dataclasses import dataclass, field

from ..domain import CommandType, MeshCommand
from ..logging_config import get_logger
from .routing import NoRouteError, RoutePlanner

log = get_logger(__name__)


@dataclass
class HopResult:
    from_node: str
    to_node: str
    ok: bool
    quality: float


@dataclass
class DeliveryResult:
    command_id: str
    target: str
    delivered: bool
    attempts: int
    final_route: list[str] = field(default_factory=list)
    hops: list[HopResult] = field(default_factory=list)
    failed_links: list[tuple[str, str]] = field(default_factory=list)
    reason: str = ""


class InMemoryForwarder:
    def __init__(self, planner: RoutePlanner, simulate_loss: bool = False, seed: int | None = None) -> None:
        self.planner = planner
        self.topology = planner.topology
        self.simulate_loss = simulate_loss
        self.rng = random.Random(seed)

    def send(
        self,
        target: str,
        command_type: CommandType,
        payload: dict | None = None,
        max_attempts: int = 3,
    ) -> DeliveryResult:
        excluded: set[tuple[str, str]] = set()
        result = DeliveryResult(command_id="", target=target, delivered=False, attempts=0)

        for attempt in range(1, max_attempts + 1):
            result.attempts = attempt
            try:
                route = self.planner.route(target, excluded_links=excluded)
            except NoRouteError:
                result.reason = "no route to target"
                log.error("command to %s: no route (attempt %d)", target, attempt)
                return result

            cmd = MeshCommand(target_drone_id=target, command_type=command_type,
                              payload=payload, route=list(route.nodes))
            result.command_id = cmd.command_id
            result.final_route = list(route.nodes)
            log.info("attempt %d: %s %s via %s", attempt, command_type.value, target, route)

            failed = self._walk(cmd, result)
            if failed is None:
                result.delivered = True
                log.info("command %s delivered to %s", cmd.command_id[:8], target)
                return result
            excluded.add(failed)
            excluded.add((failed[1], failed[0]))
            result.failed_links.append(failed)
            log.warning("NACK: link %s->%s failed, re-routing", *failed)

        result.reason = "max attempts exceeded"
        return result

    def _walk(self, cmd: MeshCommand, result: DeliveryResult) -> tuple[str, str] | None:
        while not cmd.at_destination:
            src, dst = cmd.current_node, cmd.next_node
            assert dst is not None
            link = self.topology.get_link(src, dst)
            ok = link is not None and link.usable
            if ok and self.simulate_loss:
                ok = self.rng.random() < link.quality  # type: ignore[union-attr]
            result.hops.append(HopResult(src, dst, ok, link.quality if link else 0.0))
            if not ok:
                return (src, dst)
            cmd = cmd.advance()
        return None
