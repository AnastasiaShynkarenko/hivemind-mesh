from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections import OrderedDict
from dataclasses import dataclass, field

import httpx

from ..cc import CommunicationControlClient
from ..config import DroneSettings
from ..domain import CommandType, GeoPoint, HiveState, LinkInfo, LinkState, MeshCommand, MIN_USABLE_QUALITY
from ..domain.models import utc_now
from ..hive.movement import step_towards
from ..mesh import Endpoint, estimate_link
from ..mesh.health import Impairment, LinkHealth, combine, roll_loss

log = logging.getLogger("drone")

RELAY_PATH = "/api/v1/mesh/relay"
EXECUTED_CACHE_SIZE = 256


@dataclass
class Peer:
    peer_id: str
    endpoint: Endpoint
    drone_type: str | None = None
    location: GeoPoint | None = None
    link: LinkInfo = field(default_factory=lambda: LinkInfo(peer_id="?"))
    failures: int = 0
    real_failures: int = 0
    geo_quality: float = 1.0
    health: LinkHealth = field(default_factory=LinkHealth)

    def to_dict(self) -> dict:
        return {"peerId": self.peer_id, "droneType": self.drone_type, **self.endpoint.to_dict(),
                "location": self.location.to_cc_dict() if self.location else None,
                "failures": self.failures, "link": self.link.to_dict(),
                "geoQuality": round(self.geo_quality, 4), "delivery": round(self.health.delivery, 3)}


class DroneService:
    def __init__(self, settings: DroneSettings, http: httpx.AsyncClient) -> None:
        self.s = settings
        self.http = http
        self.hive_url = settings.hive_url.rstrip("/")
        self.joined = False
        self.hive_id: str | None = None
        self.hive_location: GeoPoint | None = None
        self.location: GeoPoint | None = None
        self.state = HiveState.STOP
        self.hive_link: LinkInfo | None = None
        self.peers: dict[str, Peer] = {}
        self.join_attempts = 0
        self.failed_reports = 0
        self.reports_sent = 0
        self.map_registered = False
        self.mode = "formation"
        self.destination: GeoPoint | None = None
        self.speed = 0.0
        self.blocked_peers: set[str] = set()
        self.impairments: dict[str, dict[str, Impairment]] = {}
        self.executed: OrderedDict[str, dict] = OrderedDict()
        self.relayed = 0
        self.nacks = 0
        self.isolated_since: float | None = None
        self.topology_version = 0
        self.topology_kind = "mesh"
        self.allowed_peers: set[str] | None = None
        self.topology_phase = "full"
        self._tasks: list[asyncio.Task] = []
        self._lock = asyncio.Lock()

    @property
    def endpoint(self) -> Endpoint:
        return Endpoint(self.s.advertise_host, self.s.port, self.s.scheme)

    def peer_url(self, endpoint: Endpoint) -> str:
        if self.s.local_peer_host and endpoint.host == self.s.advertise_host:
            return f"{endpoint.scheme}://{self.s.local_peer_host}:{endpoint.port}"
        return endpoint.base_url

    @property
    def offset_m(self) -> tuple[float, float]:
        return self.s.offset_east_km * 1000, self.s.offset_north_km * 1000

    def my_info(self) -> dict:
        return {"peerId": self.s.drone_id, "droneType": self.s.drone_type, **self.endpoint.to_dict(),
                "location": self.location.to_cc_dict() if self.location else None,
                "topologyVersion": self.topology_version}

    def links(self) -> list[LinkInfo]:
        result = [p.link for p in self.peers.values()]
        if self.hive_link is not None and self.hive_id:
            result.append(LinkInfo(peer_id=self.hive_id, quality=self.hive_link.quality,
                                   latency_ms=self.hive_link.latency_ms))
        return result

    async def start(self) -> None:
        log.info("drone %s (%s) starting; HiveMind at %s", self.s.drone_id, self.s.drone_type, self.hive_url)
        self._tasks = [asyncio.create_task(self._lifecycle(), name="hive-link"),
                       asyncio.create_task(self._peer_loop(), name="peers"),
                       asyncio.create_task(self._movement_loop(), name="movement")]
        if self.s.show_on_map:
            self._tasks.append(asyncio.create_task(self._map_loop(), name="map"))

    async def stop(self, leave: bool = True) -> None:
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        if leave and self.joined:
            with contextlib.suppress(httpx.HTTPError):
                await self.http.delete(f"{self.hive_url}/api/v1/mesh/drones/{self.s.drone_id}")
        log.info("drone %s stopped", self.s.drone_id)

    async def _lifecycle(self) -> None:
        while True:
            if not self.joined:
                if not await self.join_once():
                    await asyncio.sleep(self.s.join_retry_interval_s)
                    continue
            await asyncio.sleep(self.s.report_interval_s)
            await self.report_once()

    async def join_once(self) -> bool:
        self.join_attempts += 1
        body = {"droneId": self.s.drone_id, "droneType": self.s.drone_type, **self.endpoint.to_dict(),
                "offsetKm": {"east": self.s.offset_east_km, "north": self.s.offset_north_km},
                "height": self.s.height}
        try:
            resp = await self.http.post(f"{self.hive_url}/api/v1/mesh/drones/join", json=body)
        except httpx.HTTPError as exc:
            log.warning("join attempt %d failed: %s: %s; retry in %.0f s", self.join_attempts,
                        type(exc).__name__, exc, self.s.join_retry_interval_s)
            return False
        if resp.status_code != 201:
            log.warning("join attempt %d rejected: %d %s", self.join_attempts, resp.status_code, resp.text[:200])
            return False

        data = resp.json()
        self.hive_id = data["hiveId"]
        self._apply_hive_position(data.get("hiveLocation"), data.get("droneLocation"))
        self.hive_link = LinkInfo.from_dict(data["hiveLink"]) if data.get("hiveLink") else None
        self.joined = True
        self.failed_reports = 0
        log.info("joined %s%s; position (%s); hive link q=%s; peers to connect: %s",
                 self.hive_id, " (re-join)" if data.get("rejoined") else "",
                 f"{self.location.lat:.5f}, {self.location.lon:.5f}" if self.location else "unknown",
                 f"{self.hive_link.quality:.2f}" if self.hive_link else "none",
                 [p["peerId"] for p in data.get("assignedPeers", [])])
        await self._connect_suggested(data.get("assignedPeers", []))
        await self.report_once()
        return True

    def _apply_hive_position(self, hive_loc: dict | None, drone_loc: dict | None = None) -> None:
        if hive_loc:
            self.hive_location = GeoPoint.from_dict(hive_loc)
            if self.mode == "formation" or self.location is None:
                self.location = self.hive_location.offset(*self.offset_m)
        elif drone_loc and self.location is None:
            self.location = GeoPoint.from_dict(drone_loc)

    async def report_once(self) -> bool:
        if not self.joined:
            return False
        body = {"location": self.location.to_cc_dict() if self.location else None,
                "state": self.state.value,
                "links": [{"peerId": l.peer_id, "quality": round(l.quality, 4),
                           "latencyMs": round(l.latency_ms, 2), "state": l.state.value} for l in self.links()]}
        try:
            resp = await self.http.put(f"{self.hive_url}/api/v1/mesh/drones/{self.s.drone_id}/links", json=body)
        except httpx.HTTPError as exc:
            self.failed_reports += 1
            log.warning("report to HiveMind failed %d/%d: %s", self.failed_reports,
                        self.s.max_failed_reports, type(exc).__name__)
            if self.failed_reports >= self.s.max_failed_reports:
                log.error("HiveMind unreachable — will re-join")
                self.joined = False
            return False
        if resp.status_code == 404:
            log.warning("HiveMind does not know this drone (restarted?) — re-joining")
            self.joined = False
            return False
        if not resp.is_success:
            self.failed_reports += 1
            return False

        self.failed_reports = 0
        self.reports_sent += 1
        data = resp.json()
        if self.mode == "formation" and data.get("hiveState"):
            self.state = HiveState(data["hiveState"])
        self._apply_hive_position(data.get("hiveLocation"))
        self.hive_link = LinkInfo.from_dict(data["hiveLink"]) if data.get("hiveLink") else None
        topo = data.get("topology") or {}
        enforce = bool(topo.get("enforce"))
        if int(topo.get("version", 0)) > self.topology_version:
            log.info("topology v%s (%s) picked up from the report — syncing", topo["version"], topo.get("kind"))
            await self.apply_topology({**topo, "phase": "full" if enforce else "add",
                                       "peers": [{"peerId": p} for p in topo.get("allowed", [])]},
                                      data.get("suggestedPeers", []))
        elif data.get("suggestedPeers"):
            await self._connect_suggested(data["suggestedPeers"])
        if enforce and self.topology_phase == "add":
            self.topology_phase = "prune"
        if self.allowed_peers is not None and self.topology_phase != "add":
            for pid in [p for p in self.peers if p not in self.allowed_peers]:
                await self.drop_peer(pid)
        return True

    async def _connect_suggested(self, suggestions: list[dict]) -> None:
        for s in suggestions:
            if self.allowed_peers is not None and s["peerId"] not in self.allowed_peers:
                continue
            if s["peerId"] not in self.peers and s["peerId"] != self.s.drone_id:
                await self.connect_peer(s["peerId"], Endpoint(s["host"], int(s["port"]), s.get("scheme", "http")))

    async def connect_peer(self, peer_id: str, endpoint: Endpoint) -> bool:
        started = time.perf_counter()
        try:
            resp = await self.http.post(f"{self.peer_url(endpoint)}/api/v1/drone/links", json=self.my_info())
        except httpx.HTTPError as exc:
            log.warning("handshake with %s failed: %s", peer_id, type(exc).__name__)
            return False
        rtt = (time.perf_counter() - started) * 1000
        if not resp.is_success:
            log.warning("handshake with %s rejected: %d", peer_id, resp.status_code)
            return False
        data = resp.json()
        peer = self._upsert_peer(peer_id, endpoint, data.get("droneType"), data.get("location"))
        peer.link.latency_ms = rtt
        log.info("linked with %s (%s): q=%.2f, RTT %.1f ms", peer_id, peer.drone_type,
                 peer.link.quality, rtt)
        return True

    async def accept_peer(self, info: dict) -> dict:
        peer_id = info["peerId"]
        if peer_id == self.s.drone_id:
            raise ValueError("cannot link to itself")
        if (self.allowed_peers is not None and peer_id not in self.allowed_peers
                and int(info.get("topologyVersion") or 0) <= self.topology_version):
            log.info("link request from %s refused: not in topology v%d (%s)", peer_id, self.topology_version,
                     self.topology_kind)
            raise PermissionError(f"{peer_id} is not in topology v{self.topology_version}")
        endpoint = Endpoint(info["host"], int(info["port"]), info.get("scheme", "http"))
        peer = self._upsert_peer(peer_id, endpoint, info.get("droneType"), info.get("location"))
        log.info("accepted link from %s (%s): q=%.2f", peer_id, peer.drone_type, peer.link.quality)
        return self.my_info()

    async def drop_peer(self, peer_id: str) -> None:
        peer = self.peers.get(peer_id)
        if peer is None:
            return
        with contextlib.suppress(httpx.HTTPError):
            await self.http.delete(f"{self.peer_url(peer.endpoint)}/api/v1/drone/links/{self.s.drone_id}",
                                   timeout=self.s.peer_ping_timeout_s)
        self.remove_peer(peer_id)

    async def apply_topology(self, payload: dict, endpoints: list[dict] | None = None) -> dict:
        version = int(payload.get("version", 0))
        phase = payload.get("phase", "full")
        if version < self.topology_version:
            return {"version": self.topology_version, "stale": True, "peers": sorted(self.peers)}
        self.topology_version = version
        self.topology_kind = payload.get("kind", "mesh")
        self.topology_phase = phase
        managed = bool(payload.get("managed"))
        planned = {p["peerId"]: p for p in payload.get("peers", [])}
        for e in endpoints or []:
            if e.get("peerId") in planned and "host" in e:
                planned[e["peerId"]] = e
        self.allowed_peers = set(planned) if managed else None
        added, removed = [], []
        if phase in ("add", "full"):
            for pid, p in planned.items():
                if pid not in self.peers and "host" in p:
                    if await self.connect_peer(pid, Endpoint(p["host"], int(p["port"]), p.get("scheme", "http"))):
                        added.append(pid)
        if phase in ("prune", "full") and managed:
            for pid in [p for p in self.peers if p not in planned]:
                await self.drop_peer(pid)
                removed.append(pid)
        log.info("topology v%d (%s), phase %s: +%s -%s; peers now %s", version, self.topology_kind, phase,
                 added or "[]", removed or "[]", sorted(self.peers))
        return {"version": version, "phase": phase, "added": added, "removed": removed, "peers": sorted(self.peers)}

    def remove_peer(self, peer_id: str) -> bool:
        removed = self.peers.pop(peer_id, None) is not None
        if removed:
            log.info("link with %s removed", peer_id)
        return removed

    def _upsert_peer(self, peer_id: str, endpoint: Endpoint, drone_type: str | None,
                     location: dict | None) -> Peer:
        peer = self.peers.get(peer_id) or Peer(peer_id, endpoint, link=LinkInfo(peer_id=peer_id))
        peer.endpoint = endpoint
        peer.drone_type = drone_type or peer.drone_type
        if location:
            peer.location = GeoPoint.from_dict(location)
        peer.failures = 0
        self._update_quality(peer)
        self.peers[peer_id] = peer
        return peer

    def impairment(self, peer_id: str) -> Impairment:
        now = time.monotonic()
        items = self.impairments.get(peer_id, {})
        for src in [k for k, v in items.items() if v.expired(now)]:
            items.pop(src)
            log.info("degradation of link to %s (%s) expired", peer_id, src)
        if not items:
            self.impairments.pop(peer_id, None)
        return combine(list(items.values()))

    def set_impairment(self, peer_id: str, factor: float = 1.0, loss: float = 0.0, latency_ms: float = 0.0,
                       duration_s: float | None = None, source: str = "api") -> dict:
        imp = Impairment(factor, loss, latency_ms, source, time.monotonic() + duration_s if duration_s else None)
        self.impairments.setdefault(peer_id, {})[source] = imp
        log.warning("link to %s degraded by %s: quality x%.2f, loss %.0f%%, +%.0f ms%s", peer_id, source,
                    factor, loss * 100, latency_ms, f" for {duration_s:.0f} s" if duration_s else "")
        if peer_id in self.peers:
            self._update_quality(self.peers[peer_id])
        return self.link_status(peer_id)

    def clear_impairment(self, peer_id: str | None = None, source: str | None = None) -> int:
        removed = 0
        for pid in [peer_id] if peer_id else list(self.impairments):
            items = self.impairments.get(pid, {})
            for src in [k for k in items if source is None or k == source]:
                items.pop(src)
                removed += 1
            if not items:
                self.impairments.pop(pid, None)
            if pid in self.peers:
                self._update_quality(self.peers[pid])
        if removed:
            log.info("degradation cleared: %s%s (%d)", peer_id or "all links",
                     f", source {source}" if source else "", removed)
        return removed

    def link_status(self, peer_id: str) -> dict:
        peer = self.peers.get(peer_id)
        imp = self.impairment(peer_id)
        return {"peerId": peer_id, "linked": peer is not None,
                "link": peer.link.to_dict() if peer else None,
                "geoQuality": round(peer.geo_quality, 4) if peer else None,
                "delivery": round(peer.health.delivery, 3) if peer else None,
                "impairment": imp.to_dict() if peer_id in self.impairments else None,
                "sources": {k: v.to_dict() for k, v in self.impairments.get(peer_id, {}).items()}}

    def degradation_info(self) -> dict:
        return {"droneId": self.s.drone_id,
                "links": [self.link_status(pid) for pid in sorted(set(self.peers) | set(self.impairments))]}

    def _update_quality(self, peer: Peer) -> None:
        est = estimate_link(self.location, peer.location, self.s.radio_range_m)
        imp = self.impairment(peer.peer_id)
        peer.geo_quality = est.quality
        quality = max(0.0, min(1.0, est.quality * imp.quality_factor * peer.health.delivery))
        forced = peer.failures >= self.s.max_failed_peer_pings
        old = peer.health.state
        state = peer.health.classify(quality, forced)
        peer.link.quality = round(quality, 4)
        peer.link.forced_down = state is LinkState.DOWN
        peer.link.state_hint = state if state is not LinkState.DOWN else None
        peer.link.updated_at = utc_now()
        if state is not old:
            level = logging.INFO if state is LinkState.ACTIVE else logging.WARNING
            log.log(level, "link with %s: %s -> %s (q=%.2f, delivery %.0f%%)", peer.peer_id, old.value,
                    state.value, quality, peer.health.delivery * 100)

    async def ping_peer(self, peer: Peer) -> bool:
        imp = self.impairment(peer.peer_id)
        started = time.perf_counter()
        if imp.latency_ms > 0:
            await asyncio.sleep(imp.latency_ms / 1000)
        real_ok = True
        if peer.peer_id in self.blocked_peers or roll_loss(imp.loss):
            ok = False
        else:
            try:
                resp = await self.http.get(f"{self.peer_url(peer.endpoint)}/api/v1/ping",
                                           timeout=self.s.peer_ping_timeout_s)
                ok = resp.is_success
            except httpx.HTTPError:
                ok = False
            real_ok = ok
        peer.health.observe(ok, (time.perf_counter() - started) * 1000 if ok else None)
        peer.real_failures = 0 if real_ok else peer.real_failures + 1
        if ok:
            data = resp.json()
            peer.link.latency_ms = round((time.perf_counter() - started) * 1000, 2)
            if data.get("location"):
                peer.location = GeoPoint.from_dict(data["location"])
            if peer.failures >= self.s.max_failed_peer_pings:
                log.info("link with %s restored", peer.peer_id)
            peer.failures = 0
        else:
            peer.failures += 1
            if peer.failures == self.s.max_failed_peer_pings:
                log.warning("peer %s does not respond — link Down", peer.peer_id)
        self._update_quality(peer)
        if peer.real_failures >= self.s.max_failed_peer_pings * 3:
            self.remove_peer(peer.peer_id)
        return ok

    async def _peer_loop(self) -> None:
        while True:
            await asyncio.sleep(self.s.peer_ping_interval_s)
            await asyncio.gather(*(self.ping_peer(p) for p in list(self.peers.values())))

    @property
    def map_id(self) -> str:
        return f"{self.hive_id or 'HIVE'}.{self.s.drone_id}"

    async def _map_loop(self) -> None:
        cc = CommunicationControlClient(self.http, self.s.cc_url, "api/v1/hive", "api/v1/client")
        while True:
            await asyncio.sleep(self.s.map_telemetry_interval_s)
            if not self.joined or self.location is None:
                continue
            if not self.map_registered:
                res, _ = await cc.connect(self.map_id, "http", self.s.map_advertise_host, self.s.cc_port)
                self.map_registered = res.ok
                if not res.ok:
                    log.debug("map registration failed: %s", res.error or res.status_code)
                    continue
                log.info("registered on Hive Map as %s", self.map_id)
            res = await cc.send_telemetry(self.map_id, self.location, self.speed, self.s.height, self.state)
            if not res.ok:
                self.map_registered = False

    async def _movement_loop(self) -> None:
        while True:
            await asyncio.sleep(self.s.movement_tick_s)
            self.movement_tick(self.s.movement_tick_s)

    def has_usable_link(self) -> bool:
        if self.hive_link is not None and self.hive_link.quality >= MIN_USABLE_QUALITY:
            return True
        return any(p.link.usable and p.peer_id not in self.blocked_peers for p in self.peers.values())

    def check_failsafe(self) -> None:
        if self.mode != "autonomous" or self.has_usable_link():
            self.isolated_since = None
            return
        now = time.monotonic()
        if self.isolated_since is None:
            self.isolated_since = now
            log.warning("no usable radio links — HiveMind cannot reach this drone")
        elif now - self.isolated_since >= self.s.link_loss_failsafe_s:
            log.warning("no links for %.0f s — failsafe: returning to formation", now - self.isolated_since)
            self.isolated_since = None
            self.mode, self.destination, self.state = "returning", None, HiveState.MOVE

    def movement_tick(self, dt_s: float) -> None:
        if self.location is None:
            return
        self.check_failsafe()
        if self.mode == "autonomous" and self.destination is not None:
            step = step_towards(self.location, self.destination, self.s.speed_mps, dt_s)
            self.location, self.speed = step.location, self.s.speed_mps
            if step.arrived:
                log.info("destination reached (%.6f, %.6f) — holding position", self.location.lat,
                         self.location.lon)
                self.destination, self.state, self.speed = None, HiveState.STOP, 0.0
        elif self.mode == "returning" and self.hive_location is not None:
            slot = self.hive_location.offset(*self.offset_m)
            step = step_towards(self.location, slot, self.s.speed_mps, dt_s)
            self.location, self.speed = step.location, self.s.speed_mps
            if step.arrived:
                log.info("back in formation with %s", self.hive_id)
                self.mode, self.state, self.speed = "formation", HiveState.STOP, 0.0

    def telemetry(self) -> dict:
        return {"droneId": self.s.drone_id, "droneType": self.s.drone_type, "state": self.state.value,
                "mode": self.mode, "location": self.location.to_cc_dict() if self.location else None,
                "destination": self.destination.to_cc_dict() if self.destination else None,
                "speed": self.speed, "height": self.s.height, "peers": len(self.peers),
                "relayed": self.relayed, "executed": len(self.executed), "timestamp": utc_now().isoformat()}

    def execute(self, cmd: MeshCommand) -> dict:
        kind = cmd.command_type
        if kind is CommandType.MOVE:
            self.destination = GeoPoint.from_dict(cmd.payload or {})
            self.mode, self.state = "autonomous", HiveState.MOVE
        elif kind is CommandType.STOP:
            self.mode, self.destination, self.state, self.speed = "autonomous", None, HiveState.STOP, 0.0
        elif kind is CommandType.FOLLOW_HIVE:
            self.mode, self.destination, self.state = "returning", None, HiveState.MOVE
        elif kind not in (CommandType.GET_TELEMETRY, CommandType.SET_TOPOLOGY):
            raise ValueError(f"command {kind.value} is not supported by a drone")
        log.info("cmd %s %s executed (from %s via %s)", cmd.command_id[:8], kind.value, cmd.origin,
                 " -> ".join(cmd.route))
        return self.telemetry()

    async def relay(self, data: dict) -> tuple[int, dict]:
        try:
            cmd = MeshCommand.from_dict(data)
        except (KeyError, ValueError) as exc:
            return 422, {"delivered": False, "reason": f"bad envelope: {exc}"}
        me = self.s.drone_id
        if cmd.hop_index >= len(cmd.route) or cmd.current_node != me:
            return 409, {"delivered": False, "reason": f"misrouted: {me} is not hop {cmd.hop_index} of {cmd.route}"}
        if cmd.ttl <= 0:
            return 409, {"delivered": False, "reason": "TTL expired"}
        short = cmd.command_id[:8]

        if cmd.at_destination:
            started = time.perf_counter()
            action = "executed"
            if cmd.command_id in self.executed:
                action = "duplicate"
                result = self.executed[cmd.command_id]
                log.info("cmd %s already executed — returning the saved result", short)
            else:
                try:
                    result = self.execute(cmd)
                    if cmd.command_type is CommandType.SET_TOPOLOGY:
                        result = {**result, "topology": await self.apply_topology(cmd.payload or {})}
                except ValueError as exc:
                    return 422, {"delivered": False, "reason": str(exc)}
                self.executed[cmd.command_id] = result
                while len(self.executed) > EXECUTED_CACHE_SIZE:
                    self.executed.popitem(last=False)
            hop = {"node": me, "hop": cmd.hop_index, "action": action,
                   "ms": round((time.perf_counter() - started) * 1000, 2)}
            return 200, {"delivered": True, "commandId": cmd.command_id, "result": result, "trace": [hop]}

        nxt = cmd.next_node
        peer = self.peers.get(nxt)
        if peer is None:
            return 200, self._nack(cmd, nxt, "no link")
        if nxt in self.blocked_peers:
            return 200, self._nack(cmd, nxt, "link fault")
        if not peer.link.usable:
            return 200, self._nack(cmd, nxt, f"link {peer.link.state.value}")
        imp = self.impairment(nxt)
        if imp.latency_ms > 0:
            await asyncio.sleep(imp.latency_ms / 1000)
        if roll_loss(imp.loss):
            return 200, self._nack(cmd, nxt, "packet lost (link degradation)")

        log.info("cmd %s %s -> %s: forwarding to %s (hop %d/%d)", short, cmd.command_type.value,
                 cmd.target_drone_id, nxt, cmd.hop_index + 1, len(cmd.route) - 1)
        started = time.perf_counter()
        try:
            resp = await self.http.post(self.peer_url(peer.endpoint) + RELAY_PATH, json=cmd.advance().to_dict(),
                                        timeout=cmd.hop_timeout_s * cmd.remaining_hops)
            body = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            return 200, self._nack(cmd, nxt, type(exc).__name__)
        if resp.status_code != 200:
            return resp.status_code, body
        self.relayed += 1
        body.setdefault("trace", []).insert(0, {"node": me, "hop": cmd.hop_index, "action": "forwarded",
                                                "next": nxt, "ms": round((time.perf_counter() - started) * 1000, 2)})
        return 200, body

    def _nack(self, cmd: MeshCommand, nxt: str | None, reason: str) -> dict:
        self.nacks += 1
        log.warning("cmd %s: cannot forward to %s (%s) — NACK to %s", cmd.command_id[:8], nxt, reason,
                    cmd.route[0])
        return {"delivered": False, "commandId": cmd.command_id, "failedLink": [self.s.drone_id, nxt],
                "reason": reason}

    def set_fault(self, peer_id: str, enabled: bool) -> list[str]:
        if enabled:
            self.blocked_peers.add(peer_id)
            log.warning("fault injected: radio link to %s is lost", peer_id)
        elif peer_id in self.blocked_peers:
            self.blocked_peers.discard(peer_id)
            log.info("fault cleared: radio link to %s is back", peer_id)
        return sorted(self.blocked_peers)

    def info(self) -> dict:
        return {
            "droneId": self.s.drone_id, "droneType": self.s.drone_type, "joined": self.joined,
            "hiveId": self.hive_id, "state": self.state.value,
            "location": self.location.to_cc_dict() if self.location else None,
            "offsetKm": {"east": self.s.offset_east_km, "north": self.s.offset_north_km},
            "height": self.s.height, "hiveLink": self.hive_link.to_dict() if self.hive_link else None,
            "peers": [p.to_dict() for p in self.peers.values()],
            "usableLinks": sum(1 for l in self.links() if l.quality >= MIN_USABLE_QUALITY and l.usable),
            "joinAttempts": self.join_attempts, "reportsSent": self.reports_sent,
            "mapId": self.map_id if self.map_registered else None,
            "mode": self.mode, "destination": self.destination.to_cc_dict() if self.destination else None,
            "blockedPeers": sorted(self.blocked_peers), "relayed": self.relayed, "nacks": self.nacks,
            "degradedLinks": sorted(self.impairments),
            "topologyVersion": self.topology_version, "topologyKind": self.topology_kind,
            "allowedPeers": sorted(self.allowed_peers) if self.allowed_peers is not None else None,
            "executed": len(self.executed),
        }
