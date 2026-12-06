from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes

from ..cc import CommunicationControlClient, HealthStatus, HiveCommand, Interference
from ..config import HiveSettings
from ..domain import CommandType, GeoPoint, HiveState
from ..domain.models import utc_now
from ..mesh import ConnectivityAnalyzer, MeshTopology, NoRouteError, RoutePlanner, TopologyError
from ..mesh.registry import DroneRegistry
from .degradation import DegradationMonitor
from .delivery import DeliveryReport, MeshDelivery
from .movement import step_towards
from .topology_manager import TopologyManager
from .state import HiveRuntimeState


def ca_fingerprint(path: str | None) -> str | None:
    if not path:
        return None
    try:
        cert = x509.load_pem_x509_certificate(Path(path).read_bytes())
        return cert.fingerprint(hashes.SHA256()).hex()[:16]
    except Exception:
        return "unreadable"

log = logging.getLogger("hivemind")

DRONE_COMMANDS = {
    "Move": CommandType.MOVE,
    "Stop": CommandType.STOP,
    "GetTelemetry": CommandType.GET_TELEMETRY,
    "FollowHive": CommandType.FOLLOW_HIVE,
}


class HiveMindService:
    def __init__(self, settings: HiveSettings, cc: CommunicationControlClient) -> None:
        self.settings = settings
        self.cc = cc
        self.state = HiveRuntimeState(hive_id=settings.hive_id)
        self.topology = MeshTopology(settings.hive_id)
        self.registry = DroneRegistry(self.topology, settings.radio_range_m, settings.hive_range_m)
        self._tasks: list[asyncio.Task] = []
        self._lost = asyncio.Event()
        self.delivery = MeshDelivery(self.topology, self.registry, cc.http, settings.hop_timeout_s,
                                     settings.max_delivery_attempts, settings.suspect_link_ttl_s)
        self.topology_manager = TopologyManager(self.topology, self.registry, self.delivery,
                                                settings.radio_range_m, settings.hive_range_m)
        self.degradation = DegradationMonitor(self)
        self._started_at = time.time()

    async def start(self) -> None:
        log.info("HiveMind %s starting; Communication Control at %s", self.settings.hive_id, self.settings.cc_url)
        self._tasks = [
            asyncio.create_task(self._supervisor(), name="cc-supervisor"),
            asyncio.create_task(self._movement_loop(), name="movement"),
            asyncio.create_task(self._watchdog_loop(), name="drone-watchdog"),
            asyncio.create_task(self.degradation.run(), name="degradation"),
        ]

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        log.info("HiveMind %s stopped", self.settings.hive_id)

    @property
    def telemetry_interval_s(self) -> float:
        ms = self.settings.telemetry_interval_ms or (self.state.area.telemetry_interval_ms if self.state.area else 5000)
        return max(ms, 200) / 1000

    @property
    def ping_interval_s(self) -> float:
        ms = self.settings.ping_interval_ms or (self.state.area.ping_interval_ms if self.state.area else 15000)
        return max(ms, 200) / 1000

    async def _supervisor(self) -> None:
        while True:
            await self.connect_until_success()
            self._lost.clear()
            telemetry = asyncio.create_task(self._telemetry_loop(), name="telemetry")
            health = asyncio.create_task(self._health_loop(), name="cc-health")
            await self._lost.wait()
            for t in (telemetry, health):
                t.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await t
            self.state.connected = False
            log.warning("connection to Communication Control lost — reconnecting")

    async def connect_once(self) -> bool:
        s = self.settings
        self.state.connect_attempts += 1
        res, result = await self.cc.connect(s.hive_id, s.advertise_schema, s.advertise_host, s.public_port)
        self.state.last_cc_latency_ms = round(res.elapsed_ms, 2)
        if not res.ok or result is None or not result.ok:
            log.warning("connect attempt %d to CC failed (%s); retry in %.0f s",
                        self.state.connect_attempts, res.error or res.status_code, s.connect_retry_interval_s)
            return False

        area = result.area
        first_connect = self.state.area is None
        self.state.area = area
        if first_connect or self.state.location is None:
            if s.initial_lat is not None and s.initial_lon is not None:
                self.state.location = GeoPoint(s.initial_lat, s.initial_lon)
            else:
                self.state.location = area.initial_location
            self.state.height = area.initial_height
            self.state.state = HiveState.STOP
        old_zones = set(self.state.interferences)
        self.state.interferences = {i.interference_id: i for i in result.interferences}
        if set(self.state.interferences) != old_zones:
            self.degradation.zones_changed(f"EW zones from Communication Control: {len(self.state.interferences)}")
        self.topology.hive_location = self.state.location
        self.state.mark_connected()
        log.info("connected to CC in %.1f ms: start=(%.6f, %.6f) height=%.1f speed=%.1f "
                 "telemetry=%d ms ping=%d ms, EW zones: %d",
                 res.elapsed_ms, self.state.location.lat, self.state.location.lon, self.state.height,
                 area.speed, area.telemetry_interval_ms, area.ping_interval_ms, len(result.interferences))
        return True

    async def connect_until_success(self) -> None:
        while not await self.connect_once():
            await asyncio.sleep(self.settings.connect_retry_interval_s)

    async def send_telemetry(self) -> bool:
        st = self.state
        if st.location is None:
            return False
        res = await self.cc.send_telemetry(st.hive_id, st.location, st.current_speed, st.height, st.state)
        st.last_cc_latency_ms = round(res.elapsed_ms, 2)
        if res.ok:
            st.telemetry_sent += 1
            st.last_telemetry_at = utc_now()
            log.info("telemetry sent: (%.6f, %.6f) %s speed=%.1f [%.1f ms]",
                     st.location.lat, st.location.lon, st.state.value, st.current_speed, res.elapsed_ms)
            return True
        st.telemetry_failed += 1
        log.error("telemetry failed: %s", res.error or res.status_code)
        if res.status_code == 404:
            self._lost.set()
        return False

    async def _telemetry_loop(self) -> None:
        while True:
            await self.send_telemetry()
            await asyncio.sleep(self.telemetry_interval_s)

    async def check_cc(self) -> HealthStatus:
        status, res = await self.cc.health(self.state.hive_id)
        if status is HealthStatus.OK:
            if self.state.failed_pings:
                log.info("CC is reachable again after %d failed checks", self.state.failed_pings)
            self.state.failed_pings = 0
            if self.state.state is HiveState.ERROR:
                self.state.state = HiveState.MOVE if self.state.destination else HiveState.STOP
        elif status is HealthStatus.NOT_REGISTERED:
            log.warning("CC does not know hive %s (404) — re-registering", self.state.hive_id)
            self._lost.set()
        else:
            self.state.failed_pings += 1
            log.warning("CC health check failed %d/%d: %s", self.state.failed_pings,
                        self.settings.max_failed_pings, res.error or res.status_code)
            if self.state.failed_pings >= self.settings.max_failed_pings:
                self.state.state = HiveState.ERROR
                log.error("CC unreachable for %d checks — state Error, reconnecting", self.state.failed_pings)
                self._lost.set()
        return status

    async def _health_loop(self) -> None:
        while True:
            await asyncio.sleep(self.ping_interval_s)
            await self.check_cc()

    async def handle_command(self, cmd: HiveCommand) -> dict:
        st = self.state
        log.info("command received: %s%s", cmd.kind,
                 f" -> ({cmd.destination.lat:.6f}, {cmd.destination.lon:.6f})" if cmd.destination else "")
        if cmd.kind == "Move":
            st.destination = cmd.destination
            if cmd.height is not None:
                st.height = cmd.height
            if st.state is not HiveState.ERROR:
                st.state = HiveState.MOVE
        elif cmd.kind == "Stop":
            st.destination = None
            if st.state is not HiveState.ERROR:
                st.state = HiveState.STOP
        elif cmd.kind == "GetTelemetry":
            if st.connected:
                await self.send_telemetry()
        elif cmd.kind == "SetInterference" and cmd.interference:
            st.interferences[cmd.interference.interference_id] = cmd.interference
            z = cmd.interference
            self.degradation.zones_changed(f"EW zone {z.interference_id[:8]} from Hive Map: r={z.radius_km:.2f} km "
                                           f"at ({z.location.lat:.5f}, {z.location.lon:.5f})")
        elif cmd.kind == "DeleteInterference" and cmd.interference_id:
            removed = st.interferences.pop(cmd.interference_id, None)
            if removed:
                self.degradation.zones_changed(f"EW zone {cmd.interference_id[:8]} removed on Hive Map")
            else:
                log.info("EW zone %s not found", cmd.interference_id)
        return st.telemetry()

    def update_interferences(self, items: list[Interference]) -> None:
        self.state.interferences = {i.interference_id: i for i in items}
        self.degradation.zones_changed(f"EW zones replaced: {len(items)}")

    async def _movement_loop(self) -> None:
        tick = self.settings.movement_tick_s
        while True:
            await asyncio.sleep(tick)
            self.movement_tick(tick)

    def movement_tick(self, dt_s: float) -> None:
        st = self.state
        if st.state is not HiveState.MOVE or st.destination is None or st.location is None:
            return
        speed_mps = st.base_speed * self.settings.speed_factor
        step = step_towards(st.location, st.destination, speed_mps, dt_s)
        st.location = step.location
        self.topology.hive_location = st.location
        self.registry.refresh_all_hive_links()
        if step.arrived:
            log.info("destination reached (%.6f, %.6f) — state Stop", st.location.lat, st.location.lon)
            st.destination = None
            st.state = HiveState.STOP

    async def _watchdog_loop(self) -> None:
        while True:
            await asyncio.sleep(max(self.settings.drone_stale_s / 3, 1.0))
            for drone_id in self.registry.stale(self.settings.drone_stale_s):
                log.warning("no reports from drone %s for %.0f s — removing it from the swarm",
                            drone_id, self.settings.drone_stale_s)
                self.registry.leave(drone_id)

    def connectivity(self) -> dict:
        return ConnectivityAnalyzer(self.topology).analyze().to_dict()

    def routes(self) -> dict:
        return {k: v.to_dict() for k, v in RoutePlanner(self.topology).routes_from().items()}

    async def command_drone(self, drone_id: str, cmd: HiveCommand, origin: str = "api") -> DeliveryReport:
        if drone_id not in self.topology.drones:
            raise TopologyError(f"unknown drone '{drone_id}'")
        kind = DRONE_COMMANDS.get(cmd.kind)
        if kind is None:
            raise ValueError(f"command {cmd.kind} cannot be sent to a drone")
        payload = None
        if kind is CommandType.MOVE and cmd.destination is not None:
            payload = cmd.destination.to_cc_dict()
            if cmd.height is not None:
                payload["Height"] = cmd.height
        return await self.delivery.send(drone_id, kind, payload, origin)

    def route_options(self, drone_id: str, k: int = 3) -> dict:
        if drone_id not in self.topology.drones:
            raise TopologyError(f"unknown drone '{drone_id}'")
        planner = RoutePlanner(self.topology)
        suspects = self.delivery.suspect_links()
        try:
            best = planner.route(drone_id, excluded_links=suspects)
            alternatives = planner.k_shortest(drone_id, k, excluded_links=suspects)
            fewest = planner.fewest_hops(drone_id)
        except NoRouteError as exc:
            return {"target": drone_id, "reachable": False, "reason": str(exc)}
        return {"target": drone_id, "reachable": True, "best": best.to_dict(), "fewestHops": fewest.to_dict(),
                "alternatives": [r.to_dict() for r in alternatives],
                "suspectLinks": [list(link) for link in sorted(suspects)]}

    async def poll_drones(self) -> list[dict]:
        rows = []
        for r in await self.delivery.broadcast(CommandType.GET_TELEMETRY):
            res = r.result or {}
            rows.append({"droneId": r.target, "delivered": r.delivered, "route": r.route,
                         "hops": max(len(r.route) - 1, 0), "attempts": len(r.attempts),
                         "totalMs": round(r.total_ms, 2), "state": res.get("state"), "mode": res.get("mode"),
                         "location": res.get("location"), "reason": r.reason})
        return rows

    def view_data(self) -> dict:
        hive = self.topology.hive_location
        tm = self.topology_manager
        plan = tm.plan
        report = ConnectivityAnalyzer(self.topology).analyze()

        def xy(loc):
            if hive is None or loc is None:
                return None
            east, north = hive.offset_to(loc)
            return [round(east / 1000, 3), round(north / 1000, 3)]

        nodes = [{"id": self.state.hive_id, "type": "Hive", "xy": [0.0, 0.0], "reachable": True, "hub": True,
                  "state": self.state.state.value}]
        for d in self.topology.drones.values():
            nodes.append({"id": d.drone_id, "type": d.drone_type.value, "xy": xy(d.location),
                          "reachable": d.drone_id in report.reachable, "state": d.state.value,
                          "hub": bool(plan and d.drone_id in plan.hubs)})
        dm = self.degradation
        links = []
        for a, b, l in self.topology.undirected_edges():
            st = dm.link_state(a, b) or l.state
            links.append({"a": a, "b": b, "quality": round(dm.link_quality(a, b), 3), "state": st.value,
                          "planned": bool(plan is None or frozenset((a, b)) in plan.links),
                          "manual": frozenset((a, b)) in dm.manual,
                          "jammed": dm.pair_factor(a, b) < 0.98})
        last = tm.history[0].to_dict() if tm.history else None
        return {"hiveId": self.state.hive_id, "hiveState": self.state.state.value, "nodes": nodes, "links": links,
                "topology": tm.status(), "lastRebuild": last, "zones": dm.zones_xy(),
                "degradation": {"autoHeal": dm.auto_heal, "heals": dm.heals,
                                "events": list(dm.events)[:8],
                                "avoided": [sorted(l) for l in dm.avoided]}}

    def status(self) -> dict:
        s = self.settings
        return {**self.state.to_dict(), "drones": len(self.topology.drones),
                "uptimeS": round(time.time() - self._started_at, 1),
                "runtime": {"platform": s.platform, "publicUrl": s.public_url, "ccUrl": s.cc_url,
                            "meshTls": s.tls.enabled, "trustsDroneCa": bool(s.tls.ca_file),
                            "droneCaFingerprint": ca_fingerprint(s.tls.ca_file)}}
