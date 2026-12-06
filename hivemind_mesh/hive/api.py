from __future__ import annotations

import logging

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from ..cc import CommandParseError, parse_command
from ..domain import GeoPoint, HiveState, LinkInfo, LinkState
from ..domain.models import utc_now
from ..mesh import Endpoint
from ..mesh.planner import PlanError
from ..mesh.topology import TopologyError
from ..net import make_app
from .service import HiveMindService
from .view import MESH_VIEW_HTML

log = logging.getLogger("hivemind.api")


class OffsetKm(BaseModel):
    east: float = 0.0
    north: float = 0.0


class JoinRequest(BaseModel):
    droneId: str = Field(min_length=1, max_length=64)
    droneType: str = Field(pattern="^(Scout|Striker|Relay)$")
    host: str
    port: int = Field(gt=0, lt=65536)
    scheme: str = Field(default="http", pattern="^https?$")
    offsetKm: OffsetKm | None = None
    location: dict | None = None
    height: float = 0.0


class LinkReport(BaseModel):
    peerId: str
    quality: float = Field(ge=0.0, le=1.0)
    latencyMs: float = Field(default=20.0, ge=0.0)
    state: str | None = None


class RebuildRequest(BaseModel):
    kind: str = Field(pattern="^(mesh|star|double-star|tree|custom)$")
    hubs: list[str] | None = None
    links: list[list[str]] | None = None
    push: bool = True


class EmulateRequest(BaseModel):
    a: str
    b: str
    qualityFactor: float = Field(default=1.0, ge=0.0, le=1.0)
    lossRate: float = Field(default=0.0, ge=0.0, le=1.0)
    latencyMs: float = Field(default=0.0, ge=0.0, le=5000.0)
    durationS: float | None = Field(default=None, gt=0, le=3600)


class PolicyRequest(BaseModel):
    autoHeal: bool | None = None
    healDelayS: float | None = Field(default=None, ge=0.5, le=60)


class ZoneRequest(BaseModel):
    radiusKm: float = Field(gt=0, le=50)
    eastKm: float | None = None
    northKm: float | None = None
    location: dict | None = None


class LinksReport(BaseModel):
    location: dict | None = None
    state: str | None = None
    links: list[LinkReport] = []


def create_hive_app(service: HiveMindService) -> FastAPI:
    app = make_app(title=f"HiveMind Mesh {service.settings.hive_id}", version="2.0")
    app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])
    app.state.service = service

    @app.get("/ping")
    @app.get("/api/v1/ping")
    async def ping():
        return {"status": "OK", "timestamp": utc_now().isoformat(),
                "Timestamp": utc_now().isoformat(), "ID": service.state.hive_id,
                "hiveID": service.state.hive_id}

    @app.post("/api/v1/command")
    async def command(request: Request):
        try:
            body = await request.json()
            cmd = parse_command(body)
        except (CommandParseError, ValueError) as exc:
            log.warning("bad command: %s", exc)
            raise HTTPException(status_code=400, detail=str(exc))
        if cmd.target_drone_id:
            return await deliver(cmd.target_drone_id, cmd, "cc")
        return await service.handle_command(cmd)

    async def deliver(drone_id: str, cmd, origin: str) -> dict:
        try:
            report = await service.command_drone(drone_id, cmd, origin)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return report.to_dict()

    @app.get("/api/v1/status")
    async def status():
        return service.status()

    @app.post("/api/v1/mesh/drones/join", status_code=201)
    async def join(req: JoinRequest):
        location = GeoPoint.from_dict(req.location) if req.location else None
        offset = (req.offsetKm.east * 1000, req.offsetKm.north * 1000) if req.offsetKm else None
        result = service.registry.join(req.droneId, req.droneType, Endpoint(req.host, req.port, req.scheme),
                                       offset, location, req.height)
        hive_loc = service.state.location
        return {
            "hiveId": service.state.hive_id,
            "rejoined": result.rejoined,
            "hiveLocation": hive_loc.to_cc_dict() if hive_loc else None,
            "droneLocation": result.location.to_cc_dict() if result.location else None,
            "hiveLink": result.hive_link.to_dict() if result.hive_link else None,
            "assignedPeers": [p.to_dict() for p in result.peers],
            "reportIntervalMs": 3000,
            "radioRangeM": service.settings.radio_range_m,
        }

    @app.put("/api/v1/mesh/drones/{drone_id}/links")
    async def report_links(drone_id: str, req: LinksReport):
        if not service.topology.has_node(drone_id) or drone_id == service.state.hive_id:
            raise HTTPException(status_code=404, detail=f"drone {drone_id} is not joined")
        links = [LinkInfo(peer_id=l.peerId, quality=l.quality, latency_ms=l.latencyMs,
                          forced_down=(l.state == "Down"),
                          state_hint=LinkState.DEGRADED if l.state == "Degraded" else None) for l in req.links]
        location = GeoPoint.from_dict(req.location) if req.location else None
        state = HiveState(req.state) if req.state in {s.value for s in HiveState} else None
        suggestions = service.registry.report(drone_id, links, location, state)
        hive_loc = service.state.location
        hive_link = service.topology.get_link(service.state.hive_id, drone_id)
        return {
            "hiveId": service.state.hive_id,
            "hiveLocation": hive_loc.to_cc_dict() if hive_loc else None,
            "hiveState": service.state.state.value,
            "topologyVersion": service.topology.version,
            "topology": service.registry.topology_info(drone_id),
            "hiveLink": hive_link.to_dict() if hive_link else None,
            "suggestedPeers": [p.to_dict() for p in suggestions],
        }

    @app.delete("/api/v1/mesh/drones/{drone_id}")
    async def leave(drone_id: str):
        if not service.registry.leave(drone_id):
            raise HTTPException(status_code=404, detail=f"drone {drone_id} is not joined")
        return {"removed": drone_id}

    @app.get("/api/v1/mesh/drones")
    async def drones():
        return service.registry.to_list()

    @app.get("/api/v1/mesh/topology")
    async def topology():
        return service.topology.snapshot()

    @app.post("/api/v1/mesh/topology/rebuild")
    async def rebuild(req: RebuildRequest):
        try:
            report = await service.topology_manager.rebuild(req.kind, req.hubs, req.links, req.push)
        except PlanError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return report.to_dict()

    @app.post("/api/v1/mesh/topology/preview")
    async def preview(req: RebuildRequest):
        try:
            return service.topology_manager.preview(req.kind, req.hubs, req.links)
        except PlanError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/v1/mesh/topology/status")
    async def topology_status():
        return service.topology_manager.status()

    @app.get("/api/v1/mesh/topology/history")
    async def topology_history():
        return [r.to_dict() for r in service.topology_manager.history]

    @app.get("/api/v1/mesh/view-data")
    async def view_data():
        return service.view_data()

    @app.get("/mesh/view", response_class=HTMLResponse)
    async def mesh_view():
        return MESH_VIEW_HTML

    @app.get("/api/v1/mesh/connectivity")
    async def connectivity():
        return service.connectivity()

    @app.get("/api/v1/mesh/routes")
    async def routes():
        return service.routes()

    @app.get("/api/v1/mesh/routes/{drone_id}")
    async def route_options(drone_id: str, k: int = 3):
        return service.route_options(drone_id, max(1, min(k, 5)))

    @app.post("/api/v1/mesh/drones/{drone_id}/command")
    async def drone_command(drone_id: str, request: Request, origin: str = "api"):
        try:
            cmd = parse_command(await request.json())
        except (CommandParseError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return await deliver(drone_id, cmd, origin)

    @app.post("/api/v1/mesh/poll")
    async def poll():
        return await service.poll_drones()

    @app.get("/api/v1/mesh/deliveries")
    async def deliveries(limit: int = 10):
        return service.delivery.recent(max(1, min(limit, 50)))

    @app.get("/api/v1/mesh/degradation")
    async def degradation_status():
        return service.degradation.status()

    @app.get("/api/v1/mesh/degradation/events")
    async def degradation_events(limit: int = 30):
        return list(service.degradation.events)[:max(1, min(limit, 200))]

    @app.post("/api/v1/mesh/degradation/links")
    async def emulate_link(req: EmulateRequest):
        try:
            return await service.degradation.emulate(req.a, req.b, req.qualityFactor, req.lossRate,
                                                     req.latencyMs, req.durationS)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"unknown node {exc}")

    @app.delete("/api/v1/mesh/degradation/links/{a}/{b}")
    async def restore_link(a: str, b: str):
        return {"restored": await service.degradation.restore(a, b), "link": sorted((a, b))}

    @app.delete("/api/v1/mesh/degradation/links")
    async def restore_all_links():
        return {"restored": await service.degradation.restore_all()}

    @app.put("/api/v1/mesh/degradation/policy")
    async def degradation_policy(req: PolicyRequest):
        dm = service.degradation
        if req.autoHeal is not None:
            dm.auto_heal = req.autoHeal
            dm.event("policy", f"self-healing {'enabled' if req.autoHeal else 'disabled'}")
        if req.healDelayS is not None:
            dm.heal_delay_s = req.healDelayS
        return {"autoHeal": dm.auto_heal, "healDelayS": dm.heal_delay_s}

    @app.post("/api/v1/mesh/degradation/zones", status_code=201)
    async def add_zone(req: ZoneRequest):
        if req.location:
            center = GeoPoint.from_dict(req.location)
        else:
            hive = service.topology.hive_location
            if hive is None:
                raise HTTPException(status_code=409, detail="HiveMind location is unknown yet")
            center = hive.offset((req.eastKm or 0) * 1000, (req.northKm or 0) * 1000)
        zone = service.degradation.add_local_zone(center, req.radiusKm)
        return {"id": zone.zone_id, "radiusKm": req.radiusKm, "location": center.to_cc_dict()}

    @app.delete("/api/v1/mesh/degradation/zones/{zone_id}")
    async def remove_zone(zone_id: str):
        if not service.degradation.remove_local_zone(zone_id):
            raise HTTPException(status_code=404, detail=f"no local EW zone {zone_id}")
        return {"removed": zone_id}

    @app.exception_handler(TopologyError)
    async def topology_error(_: Request, exc: TopologyError):
        return JSONResponse(status_code=404, content={"detail": str(exc)})

    return app
