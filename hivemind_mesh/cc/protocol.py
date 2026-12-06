from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import IntEnum
from typing import Any

from ..domain import GeoPoint, HiveState


class CcHiveMindState(IntEnum):
    NONE = 0
    STOP = 1
    MOVE = 2
    ERROR = 3
    SET_INTERFERENCE = 4
    DELETE_INTERFERENCE = 5


STATE_TO_CC = {HiveState.STOP: CcHiveMindState.STOP, HiveState.MOVE: CcHiveMindState.MOVE,
               HiveState.ERROR: CcHiveMindState.ERROR}


@dataclass
class OperationalArea:
    radius_km: float
    initial_location: GeoPoint
    initial_height: float
    speed: float
    telemetry_interval_ms: int
    ping_interval_ms: int

    @classmethod
    def from_cc(cls, data: dict[str, Any]) -> "OperationalArea":
        return cls(
            radius_km=float(data.get("RadiusKM", 0) or 0),
            initial_location=GeoPoint.from_dict(data["InitialLocation"]),
            initial_height=float(data.get("InitialHeight", 0) or 0),
            speed=float(data.get("Speed", 0) or 0),
            telemetry_interval_ms=int(data.get("TelemetryIntervalMs", 5000) or 5000),
            ping_interval_ms=int(data.get("PingIntervalMs", 15000) or 15000),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "radiusKm": self.radius_km, "initialLocation": self.initial_location.to_cc_dict(),
            "initialHeight": self.initial_height, "speed": self.speed,
            "telemetryIntervalMs": self.telemetry_interval_ms, "pingIntervalMs": self.ping_interval_ms,
        }


@dataclass
class Interference:
    interference_id: str
    radius_km: float
    location: GeoPoint
    created_at: str | None = None

    @classmethod
    def from_cc(cls, data: dict[str, Any]) -> "Interference":
        return cls(
            interference_id=str(data.get("Id") or data.get("id")),
            radius_km=float(data.get("RadiusKM", data.get("radiusKm", 0))),
            location=GeoPoint.from_dict(data["Location"]),
            created_at=data.get("CreatedAt"),
        )

    def contains(self, point: GeoPoint) -> bool:
        return self.location.distance_to(point) <= self.radius_km * 1000

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.interference_id, "radiusKm": self.radius_km,
                "location": self.location.to_cc_dict(), "createdAt": self.created_at}


@dataclass
class ConnectResult:
    ok: bool
    area: OperationalArea | None
    interferences: list[Interference] = field(default_factory=list)

    @classmethod
    def from_cc(cls, data: dict[str, Any]) -> "ConnectResult":
        if "OperationalArea" in data:
            return cls(
                ok=bool(data.get("ConnectResult", True)),
                area=OperationalArea.from_cc(data["OperationalArea"]),
                interferences=[Interference.from_cc(i) for i in data.get("Interferences") or []],
            )
        return cls(ok=True, area=OperationalArea(
            radius_km=0.0,
            initial_location=GeoPoint.from_dict(data["initLocation"]),
            initial_height=float(data.get("initHeigh", data.get("initHeight", 0))),
            speed=float(data.get("speed", 0)),
            telemetry_interval_ms=int(data.get("telemetryIntervalMs", 5000)),
            ping_interval_ms=int(data.get("pingIntervalMs", 15000)),
        ))


def connect_request(hive_id: str, schema: str, ip: str, port: int) -> dict[str, Any]:
    return {"HiveSchema": schema, "HiveIP": ip, "HivePort": port, "HiveID": hive_id}


def telemetry_request(hive_id: str, location: GeoPoint, speed: float, height: float,
                      state: HiveState) -> dict[str, Any]:
    return {
        "HiveID": hive_id,
        "Location": location.to_cc_dict(),
        "Speed": round(speed, 3),
        "Height": round(height, 3),
        "State": int(STATE_TO_CC[state]),
    }


COMMAND_ALIASES = {
    "move": "Move", "2": "Move",
    "stop": "Stop", "1": "Stop",
    "gettelemetry": "GetTelemetry", "telemetry": "GetTelemetry",
    "followhive": "FollowHive", "follow": "FollowHive", "rejoin": "FollowHive",
    "setinterference": "SetInterference", "4": "SetInterference",
    "updateewzones": "SetInterference",
    "deleteinterference": "DeleteInterference", "5": "DeleteInterference",
}


@dataclass
class HiveCommand:
    kind: str
    destination: GeoPoint | None = None
    height: float | None = None
    stop_immediately: bool = True
    interference: Interference | None = None
    interference_id: str | None = None
    target_drone_id: str | None = None
    timestamp: str | None = None


class CommandParseError(ValueError):
    pass


def parse_command(data: dict[str, Any]) -> HiveCommand:
    raw = data.get("commandType", data.get("CommandType"))
    if raw is None:
        raise CommandParseError("commandType is missing")
    kind = COMMAND_ALIASES.get(str(raw).replace("_", "").lower())
    if kind is None:
        raise CommandParseError(f"unknown commandType {raw!r}")

    cmd = HiveCommand(kind=kind, timestamp=data.get("Timestamp", data.get("timestamp")),
                      target_drone_id=data.get("targetDroneId") or data.get("TargetDroneId"))
    payload = data.get("commandPayload") or {}

    if kind == "Move":
        dest = data.get("Destination") or data.get("destination") or payload
        if not dest:
            raise CommandParseError("Move command requires Destination")
        cmd.destination = GeoPoint.from_dict(dest)
        h = dest.get("Height", dest.get("height")) if isinstance(dest, dict) else None
        cmd.height = float(h) if h is not None else None
    elif kind == "Stop":
        cmd.stop_immediately = bool(data.get("StopImmediately", True))
    elif kind == "SetInterference":
        source = data.get("Interference") or payload
        if not source:
            raise CommandParseError("SetInterference requires Interference")
        cmd.interference = Interference.from_cc(source)
    elif kind == "DeleteInterference":
        cmd.interference_id = str(data.get("InterferenceId") or payload.get("Id") or "")
        if not cmd.interference_id:
            raise CommandParseError("DeleteInterference requires InterferenceId")
    return cmd


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()
