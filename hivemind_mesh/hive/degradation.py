from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from typing import TYPE_CHECKING

import httpx

from ..domain import GeoPoint, LinkState
from ..domain.models import utc_now
from ..mesh import ConnectivityAnalyzer
from ..mesh.health import JamZone, jam_factor, jam_loss

if TYPE_CHECKING:
    from .service import HiveMindService

log = logging.getLogger("hivemind.degradation")

SEVERITY = {LinkState.ACTIVE: 0, LinkState.DEGRADED: 1, LinkState.DOWN: 2}
EW_MIN_CHANGE = 0.03


class DegradationMonitor:
    def __init__(self, service: "HiveMindService", tick_s: float = 1.0, heal_delay_s: float = 3.0,
                 min_heal_interval_s: float = 5.0, avoid_ttl_s: float = 120.0) -> None:
        self.svc = service
        self.topology = service.topology
        self.registry = service.registry
        self.manager = service.topology_manager
        self.tick_s = tick_s
        self.heal_delay_s = heal_delay_s
        self.min_heal_interval_s = min_heal_interval_s
        self.avoid_ttl_s = avoid_ttl_s
        self.auto_heal = True
        self.events: deque[dict] = deque(maxlen=200)
        self.local_zones: dict[str, JamZone] = {}
        self.applied_ew: dict[frozenset[str], float] = {}
        self.manual: dict[frozenset[str], dict] = {}
        self.hive_manual: dict[str, float] = {}
        self.avoided: dict[frozenset[str], tuple[str, float]] = {}
        self.bad_since: dict[frozenset[str], float] = {}
        self.plan_bad_since: dict[frozenset[str], float] = {}
        self.states: dict[frozenset[str], LinkState] = {}
        self.unreachable: set[str] = set()
        self.alerted: set[str] = set()
        self.zone_version = 0
        self.handled_zone_version = 0
        self.last_heal = 0.0
        self.heals = 0
        self._zone_lock = asyncio.Lock()
        self.registry.pair_factor = self.pair_factor

    @property
    def hive_id(self) -> str:
        return self.topology.hive_id

    def zones(self) -> list[JamZone]:
        cc = [JamZone(i.interference_id, i.location, i.radius_km * 1000)
              for i in self.svc.state.interferences.values()]
        return cc + list(self.local_zones.values())

    def pair_factor(self, a: str, b: str) -> float:
        zones = self.zones()
        f = jam_factor(zones, self.topology.location_of(a)) * jam_factor(zones, self.topology.location_of(b))
        if f < 1.0 and self.hive_id not in (a, b):
            f *= 1.0 - jam_loss(f)
        if self.hive_id in (a, b):
            f *= self.hive_manual.get(b if a == self.hive_id else a, 1.0)
        return f

    def link_state(self, a: str, b: str) -> LinkState | None:
        ab, ba = self.topology.get_link(a, b), self.topology.get_link(b, a)
        states = [l.state for l in (ab, ba) if l is not None]
        if not states:
            return None
        return max(states, key=SEVERITY.get)

    def link_quality(self, a: str, b: str) -> float:
        ab, ba = self.topology.get_link(a, b), self.topology.get_link(b, a)
        qs = [l.quality for l in (ab, ba) if l is not None]
        return min(qs) if qs else 0.0

    def event(self, kind: str, text: str, level: int = logging.INFO, **data) -> dict:
        ev = {"time": utc_now().isoformat(), "kind": kind, "text": text, **data}
        self.events.appendleft(ev)
        log.log(level, "%s", text)
        return ev

    def zones_changed(self, text: str) -> None:
        self.zone_version += 1
        self.event("zone", text, logging.WARNING)

    def add_local_zone(self, center: GeoPoint, radius_km: float) -> JamZone:
        zone = JamZone(f"local-{len(self.local_zones) + 1}", center, radius_km * 1000)
        self.local_zones[zone.zone_id] = zone
        self.zones_changed(f"EW zone {zone.zone_id} added locally: r={radius_km:.2f} km")
        return zone

    def remove_local_zone(self, zone_id: str) -> bool:
        if self.local_zones.pop(zone_id, None) is None:
            return False
        self.zones_changed(f"EW zone {zone_id} removed")
        return True

    async def run(self) -> None:
        while True:
            await asyncio.sleep(self.tick_s)
            try:
                await self.tick()
            except Exception:
                log.exception("degradation monitor tick failed")

    async def tick(self) -> None:
        await self.apply_ew()
        self.registry.refresh_all_hive_links()
        self.detect()
        await self.react()

    async def _drone_call(self, method: str, drone: str, path: str, body: dict | None = None) -> bool:
        ep = self.registry.endpoints.get(drone)
        if ep is None:
            return False
        try:
            resp = await self.svc.cc.http.request(method, ep.base_url + path, json=body, timeout=2.0)
            return resp.is_success
        except httpx.HTTPError as exc:
            log.debug("degradation call to %s failed: %s", drone, type(exc).__name__)
            return False

    async def _set_pair(self, a: str, b: str, body: dict) -> bool:
        results = await asyncio.gather(
            self._drone_call("PUT", a, f"/api/v1/drone/links/{b}/degradation", body),
            self._drone_call("PUT", b, f"/api/v1/drone/links/{a}/degradation", body))
        return all(results)

    async def _clear_pair(self, a: str, b: str, source: str) -> None:
        await asyncio.gather(
            self._drone_call("DELETE", a, f"/api/v1/drone/links/{b}/degradation?source={source}"),
            self._drone_call("DELETE", b, f"/api/v1/drone/links/{a}/degradation?source={source}"))

    async def apply_ew(self) -> None:
        async with self._zone_lock:
            desired: dict[frozenset[str], float] = {}
            if self.zones():
                for a, b, _ in self.topology.undirected_edges():
                    if self.hive_id in (a, b):
                        continue
                    f = jam_factor(self.zones(), self.topology.location_of(a)) * \
                        jam_factor(self.zones(), self.topology.location_of(b))
                    if f < 0.98:
                        desired[frozenset((a, b))] = round(f, 3)
            jobs = []
            for link, f in desired.items():
                if abs(self.applied_ew.get(link, 1.0) - f) >= EW_MIN_CHANGE:
                    jobs.append((link, f))
            gone = [l for l in self.applied_ew if l not in desired]
            for link, f in jobs:
                a, b = sorted(link)
                if await self._set_pair(a, b, {"qualityFactor": f, "lossRate": jam_loss(f), "source": "ew"}):
                    self.applied_ew[link] = f
            for link in gone:
                a, b = sorted(link)
                await self._clear_pair(a, b, "ew")
                self.applied_ew.pop(link, None)
            if jobs or gone:
                log.info("EW jamming applied to %d link(s), cleared on %d", len(jobs), len(gone))

    async def emulate(self, a: str, b: str, factor: float = 1.0, loss: float = 0.0, latency_ms: float = 0.0,
                      duration_s: float | None = None) -> dict:
        for n in (a, b):
            if not self.topology.has_node(n):
                raise KeyError(n)
        link = frozenset((a, b))
        if self.hive_id in link:
            drone = b if a == self.hive_id else a
            self.hive_manual[drone] = factor
            self.registry.refresh_hive_link(drone)
            ok = True
        else:
            body = {"qualityFactor": factor, "lossRate": loss, "latencyMs": latency_ms, "source": "manual"}
            if duration_s:
                body["durationS"] = duration_s
            ok = await self._set_pair(a, b, body)
        self.manual[link] = {"qualityFactor": factor, "lossRate": loss, "latencyMs": latency_ms,
                             "until": time.monotonic() + duration_s if duration_s else None}
        self.event("emulated", f"link {a} - {b} degraded by the emulator: quality x{factor:.2f}, "
                               f"loss {loss * 100:.0f}%, +{latency_ms:.0f} ms", logging.WARNING,
                   link=sorted(link))
        return {"link": sorted(link), "applied": ok, **self.manual[link]}

    async def restore(self, a: str, b: str) -> bool:
        link = frozenset((a, b))
        if self.hive_id in link:
            drone = b if a == self.hive_id else a
            self.hive_manual.pop(drone, None)
            if self.topology.has_node(drone):
                self.registry.refresh_hive_link(drone)
        else:
            await self._clear_pair(a, b, "manual")
        existed = self.manual.pop(link, None) is not None
        self.event("restored", f"link {a} - {b} restored by the emulator", link=sorted(link))
        if self.avoided.pop(link, None) is not None:
            await self.replan(f"link {a} - {b} is healthy again — restoring the optimal plan", "restore")
        return existed

    async def restore_all(self) -> int:
        n = len(self.manual)
        self.hive_manual.clear()
        await asyncio.gather(*(self._drone_call("DELETE", d, "/api/v1/drone/degradation?source=manual")
                               for d in list(self.registry.endpoints)))
        self.manual.clear()
        self.registry.refresh_all_hive_links()
        had_manual = [l for l, (cause, _) in self.avoided.items() if cause != "ew"]
        for l in had_manual:
            self.avoided.pop(l, None)
        self.event("restored", f"all emulated degradations cleared ({n})")
        if had_manual:
            await self.replan("emulated degradations cleared — restoring the optimal plan", "restore")
        return n

    def _expire_manual(self) -> None:
        now = time.monotonic()
        for link in [l for l, m in self.manual.items() if m["until"] is not None and m["until"] <= now]:
            self.manual.pop(link)
            a, b = sorted(link)
            if self.hive_id in link:
                self.hive_manual.pop(b if a == self.hive_id else a, None)
            self.event("restored", f"emulated degradation of {a} - {b} expired", link=sorted(link))

    def detect(self) -> None:
        self._expire_manual()
        now = time.monotonic()
        current: dict[frozenset[str], LinkState] = {}
        for a, b, _ in self.topology.undirected_edges():
            link = frozenset((a, b))
            if link in current:
                continue
            st = self.link_state(a, b)
            if st is None:
                continue
            current[link] = st
            old = self.states.get(link)
            if old is not None and st is not old:
                q = self.link_quality(a, b)
                x, y = sorted(link)
                if st is LinkState.ACTIVE:
                    self.event("recovered", f"link {x} - {y} recovered: {old.value} -> Active (q={q:.2f})",
                               link=[x, y], quality=round(q, 3))
                else:
                    self.event(st.value.lower(), f"link {x} - {y}: {old.value} -> {st.value} (q={q:.2f})",
                               logging.WARNING, link=[x, y], quality=round(q, 3))
            if st is LinkState.ACTIVE:
                self.bad_since.pop(link, None)
            else:
                self.bad_since.setdefault(link, now)
        for link in [l for l in self.bad_since if l not in current]:
            self.bad_since.pop(link)
        self.states = current
        report = ConnectivityAnalyzer(self.topology).analyze()
        unreachable = set(report.unreachable)
        settled = utc_now().timestamp() - 10
        lost = {d for d in unreachable - self.alerted
                if d in self.registry.joined_at and self.registry.joined_at[d].timestamp() < settled}
        back = self.alerted - unreachable
        if lost:
            self.event("isolated", f"drones cut off from HiveMind: {', '.join(sorted(lost))} "
                                   f"(coverage {report.coverage * 100:.0f}%)", logging.ERROR,
                       drones=sorted(lost))
        if back:
            self.event("reachable", f"drones reachable again: {', '.join(sorted(back))}", drones=sorted(back))
        self.alerted = (self.alerted | lost) - back
        self.unreachable = unreachable
        for link in [l for l, (_, until) in self.avoided.items() if until <= now]:
            self.avoided.pop(link)

    def _cause(self, link: frozenset[str]) -> str:
        if link in self.manual:
            return "manual"
        a, b = sorted(link)
        return "ew" if self.pair_factor(a, b) < 0.9 else "measured"

    async def react(self) -> None:
        plan = self.manager.plan
        managed = plan is not None and plan.managed and plan.kind != "custom"
        if self.zone_version != self.handled_zone_version:
            self.handled_zone_version = self.zone_version
            for link in [l for l, (cause, _) in self.avoided.items() if cause == "ew"]:
                self.avoided.pop(link)
            if managed and self.auto_heal:
                await self.replan("EW zones changed — re-planning around the jammed area", "ew-zone")
            return
        if not (managed and self.auto_heal) or self.manager.busy:
            return
        now = time.monotonic()
        for link, expected in plan.links.items():
            a, b = sorted(link)
            st = self.link_state(a, b)
            worse = st is LinkState.DOWN or (st is LinkState.DEGRADED and
                                             self.link_quality(a, b) < 0.5 * expected)
            if worse:
                self.plan_bad_since.setdefault(link, now)
            else:
                self.plan_bad_since.pop(link, None)
        for link in [l for l in self.plan_bad_since if l not in plan.links]:
            self.plan_bad_since.pop(link)
        bad = [l for l, t in self.plan_bad_since.items()
               if now - t >= self.heal_delay_s and l not in self.avoided]
        if not bad or now - self.last_heal < self.min_heal_interval_s:
            return
        for link in bad:
            self.avoided[link] = (self._cause(link), now + self.avoid_ttl_s)
        names = ", ".join(" - ".join(sorted(l)) for l in bad)
        await self.replan(f"planned link(s) {names} degraded for {self.heal_delay_s:.0f}+ s — self-healing", "heal")

    async def replan(self, why: str, reason: str) -> dict | None:
        plan = self.manager.plan
        if plan is None or not plan.managed or plan.kind == "custom":
            return None
        self.last_heal = time.monotonic()
        self.event("replan", why, logging.WARNING)
        hubs = self.manager.requested_hubs if plan.kind == "double-star" else None
        report = await self.manager.rebuild(plan.kind, hubs, None, True, avoid=set(self.avoided), reason=reason)
        self.heals += 1
        self.plan_bad_since.clear()
        b, a = report.before, report.after
        self.event("healed", f"topology v{report.version} ({report.kind}) rebuilt in {report.total_ms / 1000:.1f} s: "
                             f"{b['links']} -> {a['links']} links, coverage {b['coverage'] * 100:.0f}% -> "
                             f"{a['coverage'] * 100:.0f}%, min P {b['minRouteQuality']:.3f} -> "
                             f"{a['minRouteQuality']:.3f}", version=report.version, reason=reason,
                   totalMs=round(report.total_ms, 1), before=b, after=a)
        self.bad_since.clear()
        return report.to_dict()

    def zones_xy(self) -> list[dict]:
        hive = self.topology.hive_location
        out = []
        for z in self.zones():
            item = {"id": z.zone_id, "radiusKm": round(z.radius_m / 1000, 3),
                    "location": z.center.to_cc_dict(), "local": z.zone_id in self.local_zones}
            if hive is not None:
                e, n = hive.offset_to(z.center)
                item["xy"] = [round(e / 1000, 3), round(n / 1000, 3)]
            out.append(item)
        return out

    def links(self) -> list[dict]:
        plan = self.manager.plan
        rows = []
        seen = set()
        for a, b, _ in self.topology.undirected_edges():
            link = frozenset((a, b))
            if link in seen:
                continue
            seen.add(link)
            st = self.link_state(a, b)
            x, y = sorted(link)
            rows.append({"a": x, "b": y, "state": st.value if st else None,
                         "quality": round(self.link_quality(a, b), 3),
                         "ewFactor": round(self.pair_factor(a, b), 3),
                         "manual": self.manual.get(link) and {k: v for k, v in self.manual[link].items()
                                                              if k != "until"},
                         "planned": bool(plan is None or link in plan.links),
                         "avoided": link in self.avoided})
        return sorted(rows, key=lambda r: (SEVERITY.get(LinkState(r["state"]), 0) if r["state"] else 3,
                                           r["a"], r["b"]), reverse=True)

    def status(self) -> dict:
        rows = self.links()
        return {"autoHeal": self.auto_heal, "healDelayS": self.heal_delay_s, "heals": self.heals,
                "counts": {s.value: sum(1 for r in rows if r["state"] == s.value) for s in LinkState},
                "unreachable": sorted(self.unreachable), "zones": self.zones_xy(),
                "avoided": [{"link": sorted(l), "cause": c} for l, (c, _) in self.avoided.items()],
                "links": rows, "events": list(self.events)[:30]}
