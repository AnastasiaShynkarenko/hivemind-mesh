from __future__ import annotations

import argparse
import asyncio
import logging
import uuid
from datetime import datetime, timezone

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware

from ..net import make_app

log = logging.getLogger("mock-cc")

DEFAULT_AREA = {
    "Latitude": 48.697189, "Longitude": 38.066246, "Radius_KM": 5, "InitialHeight_KM": 1,
    "InitialSpeed_KM": 5, "TelemetryInterval_MS": 5000, "PingInterval_MS": 5000,
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def create_mock_cc_app(area: dict | None = None) -> FastAPI:
    area = {**DEFAULT_AREA, **(area or {})}
    app = make_app(title="Mock Communication Control")
    app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])
    hives: dict[str, dict] = {}
    interferences: dict[str, dict] = {}
    app.state.hives = hives
    app.state.interferences = interferences
    app.state.commands_sent = []

    async def send_command(hive: dict, command: dict) -> int | None:
        url = f"{hive['HiveSchema']}://{hive['HiveIP']}:{hive['HivePort']}/api/v1/command"
        app.state.commands_sent.append((hive["HiveID"], command))
        try:
            async with httpx.AsyncClient(timeout=5, verify=False) as client:
                resp = await client.post(url, json=command)
                return resp.status_code
        except httpx.HTTPError as exc:
            log.error("command to %s failed: %s", hive["HiveID"], exc)
            return None

    @app.post("/api/v1/hive/connect")
    async def connect(req: dict):
        for key in ("HiveSchema", "HiveIP", "HivePort", "HiveID"):
            if key not in req:
                raise HTTPException(status_code=400, detail=f"{key} is required")
        existing = hives.get(req["HiveID"])
        hives[req["HiveID"]] = {**req, "Telemetry": existing.get("Telemetry") if existing else None}
        log.info("%s hive %s", "reconnected" if existing else "connected", req["HiveID"])
        return {
            "ConnectResult": True,
            "OperationalArea": {
                "RadiusKM": area["Radius_KM"],
                "InitialLocation": {"Latitude": area["Latitude"], "Longitude": area["Longitude"]},
                "InitialHeight": area["InitialHeight_KM"], "Speed": area["InitialSpeed_KM"],
                "TelemetryIntervalMs": area["TelemetryInterval_MS"], "PingIntervalMs": area["PingInterval_MS"],
            },
            "Interferences": list(interferences.values()),
        }

    @app.post("/api/v1/hive/telemetry")
    async def telemetry(req: dict):
        hive = hives.get(req.get("HiveID"))
        if hive is None:
            raise HTTPException(status_code=404,
                                detail=f"Failed to write telemetry. Hive with HiveID: {req.get('HiveID')} is not connected")
        ts = _now()
        hive["Telemetry"] = {**req, "Timestamp": ts}
        return {"Timestamp": ts}

    @app.get("/api/v1/client/area")
    async def get_area():
        return area

    @app.get("/api/v1/client/hive")
    async def get_hives():
        return list(hives.values())

    @app.get("/api/v1/client/hive/{hive_id}")
    async def get_hive(hive_id: str):
        if hive_id not in hives:
            raise HTTPException(status_code=404, detail=f"Hive with HiveID: {hive_id} is not found")
        return hives[hive_id]

    @app.delete("/api/v1/client/hive/{hive_id}")
    async def disconnect(hive_id: str):
        return hives.pop(hive_id, None) is not None

    @app.patch("/api/v1/client/hive")
    async def move(req: dict):
        ids = req.get("Hives") or []
        if not ids:
            raise HTTPException(status_code=400, detail="No hive IDs provided.")
        cmd = {"commandType": "Move", "CommandType": 2, "Destination": req["Destination"], "Timestamp": _now()}
        for hive_id in ids:
            if hive_id in hives:
                asyncio.create_task(send_command(hives[hive_id], cmd))
        return "Hives are being moved asynchronously."

    @app.post("/api/v1/client/hive/stop")
    async def stop(req: dict):
        cmd = {"commandType": "Stop", "CommandType": 1, "StopImmediately": True, "Timestamp": _now()}
        for hive_id in req.get("Hives") or []:
            if hive_id in hives:
                asyncio.create_task(send_command(hives[hive_id], cmd))
        return "Hives are being stopped asynchronously."

    @app.get("/api/v1/client/interferences")
    async def get_interferences():
        return list(interferences.values())

    @app.post("/api/v1/client/interference")
    async def add_interference(req: dict):
        item = {"Id": str(uuid.uuid4()), "RadiusKM": req["RadiusKM"], "Location": req["Location"],
                "CreatedAt": _now()}
        interferences[item["Id"]] = item
        cmd = {"commandType": "SetInterference", "CommandType": 4, "Interference": item, "Timestamp": _now()}
        for hive in list(hives.values()):
            asyncio.create_task(send_command(hive, cmd))
        return {"InterferenceId": item["Id"], "Message": "Interference added successfully."}

    @app.delete("/api/v1/client/interference/{item_id}", status_code=204)
    async def delete_interference(item_id: str):
        interferences.pop(item_id, None)
        cmd = {"commandType": "DeleteInterference", "CommandType": 5, "InterferenceId": item_id,
               "Timestamp": _now()}
        for hive in list(hives.values()):
            asyncio.create_task(send_command(hive, cmd))

    @app.get("/")
    async def root(request: Request):
        return {"service": "mock Communication Control", "hives": len(hives),
                "docs": str(request.url_for("swagger_ui_html"))}

    return app


def main() -> None:
    p = argparse.ArgumentParser(description="Mock Communication Control")
    p.add_argument("--port", type=int, default=8080)
    p.add_argument("--host", default="0.0.0.0")
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s")
    uvicorn.run(create_mock_cc_app(), host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
