from __future__ import annotations

import logging

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ..domain.models import utc_now
from ..net import make_app
from .service import DroneService

log = logging.getLogger("drone.api")


class FaultRequest(BaseModel):
    peerId: str = Field(min_length=1, max_length=64)
    enabled: bool = True


class DegradationRequest(BaseModel):
    qualityFactor: float = Field(default=1.0, ge=0.0, le=1.0)
    lossRate: float = Field(default=0.0, ge=0.0, le=1.0)
    latencyMs: float = Field(default=0.0, ge=0.0, le=5000.0)
    durationS: float | None = Field(default=None, gt=0, le=3600)
    source: str = Field(default="api", min_length=1, max_length=40)


class HandshakeRequest(BaseModel):
    peerId: str = Field(min_length=1, max_length=64)
    droneType: str | None = None
    host: str
    port: int = Field(gt=0, lt=65536)
    scheme: str = Field(default="http", pattern="^https?$")
    location: dict | None = None
    topologyVersion: int = 0


def create_drone_app(service: DroneService) -> FastAPI:
    app = make_app(title=f"Drone {service.s.drone_id}", version="2.0")
    app.state.service = service

    @app.get("/ping")
    @app.get("/api/v1/ping")
    async def ping():
        return {"status": "OK", "droneId": service.s.drone_id, "droneType": service.s.drone_type,
                "location": service.location.to_cc_dict() if service.location else None,
                "timestamp": utc_now().isoformat()}

    @app.get("/api/v1/drone/info")
    async def info():
        return service.info()

    @app.get("/api/v1/drone/links")
    async def links():
        return {"droneId": service.s.drone_id,
                "links": [l.to_dict() for l in service.links()],
                "peers": [p.to_dict() for p in service.peers.values()]}

    @app.post("/api/v1/drone/links")
    async def handshake(req: HandshakeRequest):
        try:
            return await service.accept_peer(req.model_dump())
        except PermissionError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.delete("/api/v1/drone/links/{peer_id}")
    async def unlink(peer_id: str):
        if not service.remove_peer(peer_id):
            raise HTTPException(status_code=404, detail=f"no link with {peer_id}")
        return {"removed": peer_id}

    @app.get("/api/v1/drone/telemetry")
    async def telemetry():
        return service.telemetry()

    @app.post("/api/v1/mesh/relay")
    async def relay(request: Request):
        try:
            data = await request.json()
        except ValueError:
            raise HTTPException(status_code=400, detail="JSON body expected")
        status, body = await service.relay(data)
        return JSONResponse(status_code=status, content=body)

    @app.get("/api/v1/drone/faults")
    async def faults():
        return {"droneId": service.s.drone_id, "blockedPeers": sorted(service.blocked_peers)}

    @app.post("/api/v1/drone/faults")
    async def set_fault(req: FaultRequest):
        return {"droneId": service.s.drone_id, "blockedPeers": service.set_fault(req.peerId, req.enabled)}

    @app.get("/api/v1/drone/degradation")
    async def degradation():
        return service.degradation_info()

    @app.put("/api/v1/drone/links/{peer_id}/degradation")
    async def degrade(peer_id: str, req: DegradationRequest):
        if peer_id == service.s.drone_id:
            raise HTTPException(status_code=400, detail="cannot degrade a link to itself")
        return service.set_impairment(peer_id, req.qualityFactor, req.lossRate, req.latencyMs,
                                      req.durationS, req.source)

    @app.delete("/api/v1/drone/links/{peer_id}/degradation")
    async def restore(peer_id: str, source: str | None = None):
        return {"removed": service.clear_impairment(peer_id, source), **service.link_status(peer_id)}

    @app.delete("/api/v1/drone/degradation")
    async def restore_all(source: str | None = None):
        return {"removed": service.clear_impairment(None, source)}

    @app.post("/api/v1/command")
    async def cc_command(request: Request):
        try:
            body = await request.json()
        except ValueError:
            body = {}
        log.info("command from Communication Control ignored (%s): drones are controlled by HiveMind",
                 body.get("commandType"))
        return {"ignored": True, "reason": "drone is controlled by HiveMind over the mesh", **service.telemetry()}

    return app
