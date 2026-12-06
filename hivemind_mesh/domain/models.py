from __future__ import annotations

import math
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .enums import CommandType, DroneType, HiveState, LinkState

DEGRADED_THRESHOLD = 0.3
MIN_USABLE_QUALITY = 0.05

EARTH_RADIUS_M = 6_371_000.0


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class GeoPoint:
    lat: float
    lon: float

    def distance_to(self, other: "GeoPoint") -> float:
        phi1, phi2 = math.radians(self.lat), math.radians(other.lat)
        d_phi = phi2 - phi1
        d_lambda = math.radians(other.lon - self.lon)
        a = (
            math.sin(d_phi / 2) ** 2
            + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2) ** 2
        )
        return 2 * EARTH_RADIUS_M * math.asin(math.sqrt(a))

    def offset(self, east_m: float, north_m: float) -> "GeoPoint":
        d_lat = north_m / 111_200.0
        d_lon = east_m / (111_320.0 * math.cos(math.radians(self.lat)))
        return GeoPoint(self.lat + d_lat, self.lon + d_lon)

    def offset_to(self, other: "GeoPoint") -> tuple[float, float]:
        east = (other.lon - self.lon) * 111_320.0 * math.cos(math.radians(self.lat))
        north = (other.lat - self.lat) * 111_200.0
        return east, north

    def to_dict(self) -> dict[str, float]:
        return {"Lat": self.lat, "Long": self.lon}

    def to_cc_dict(self) -> dict[str, float]:
        return {"Latitude": self.lat, "Longitude": self.lon}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "GeoPoint":
        lat = next((data[k] for k in ("Latitude", "Lat", "lat", "latitude") if k in data), None)
        lon = next((data[k] for k in ("Longitude", "Long", "Lon", "lon", "longitude") if k in data), None)
        if lat is None or lon is None:
            raise ValueError(f"cannot parse location from {data!r}")
        return cls(lat=float(lat), lon=float(lon))


@dataclass
class LinkInfo:
    peer_id: str
    quality: float = 1.0
    latency_ms: float = 20.0
    forced_down: bool = False
    updated_at: datetime = field(default_factory=utc_now)
    state_hint: LinkState | None = None

    def __post_init__(self) -> None:
        if not 0.0 <= self.quality <= 1.0:
            raise ValueError(f"quality must be in [0, 1], got {self.quality}")
        if self.latency_ms < 0:
            raise ValueError("latency_ms must be >= 0")

    @property
    def state(self) -> LinkState:
        if self.forced_down or self.quality < MIN_USABLE_QUALITY:
            return LinkState.DOWN
        if self.state_hint is not None:
            return self.state_hint
        if self.quality < DEGRADED_THRESHOLD:
            return LinkState.DEGRADED
        return LinkState.ACTIVE

    @property
    def usable(self) -> bool:
        return self.state is not LinkState.DOWN

    def to_dict(self) -> dict[str, Any]:
        return {
            "peerId": self.peer_id,
            "quality": round(self.quality, 4),
            "latencyMs": round(self.latency_ms, 2),
            "state": self.state.value,
            "updatedAt": self.updated_at.isoformat(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "LinkInfo":
        return cls(
            peer_id=data["peerId"],
            quality=float(data.get("quality", 1.0)),
            latency_ms=float(data.get("latencyMs", 20.0)),
            forced_down=data.get("state") == LinkState.DOWN.value,
            state_hint=LinkState.DEGRADED if data.get("state") == LinkState.DEGRADED.value else None,
        )


@dataclass
class Drone:
    drone_id: str
    drone_type: DroneType
    host: str = "127.0.0.1"
    port: int = 0
    location: GeoPoint | None = None
    height: float = 0.0
    state: HiveState = HiveState.STOP
    links: dict[str, LinkInfo] = field(default_factory=dict)
    last_seen: datetime = field(default_factory=utc_now)

    def connect(self, peer_id: str, quality: float = 1.0, latency_ms: float = 20.0) -> LinkInfo:
        if peer_id == self.drone_id:
            raise ValueError("drone cannot connect to itself")
        link = LinkInfo(peer_id=peer_id, quality=quality, latency_ms=latency_ms)
        self.links[peer_id] = link
        return link

    def disconnect(self, peer_id: str) -> bool:
        return self.links.pop(peer_id, None) is not None

    def neighbours(self, only_usable: bool = True) -> list[str]:
        return [p for p, link in self.links.items() if link.usable or not only_usable]

    @property
    def base_url(self) -> str:
        return f"https://{self.host}:{self.port}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "droneId": self.drone_id,
            "droneType": self.drone_type.value,
            "host": self.host,
            "port": self.port,
            "location": self.location.to_dict() if self.location else None,
            "height": self.height,
            "state": self.state.value,
            "links": [link.to_dict() for link in self.links.values()],
            "lastSeen": self.last_seen.isoformat(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Drone":
        drone = cls(
            drone_id=data["droneId"],
            drone_type=DroneType(data.get("droneType", DroneType.SCOUT.value)),
            host=data.get("host", "127.0.0.1"),
            port=int(data.get("port", 0)),
            location=GeoPoint.from_dict(data["location"]) if data.get("location") else None,
            height=float(data.get("height", 0.0)),
            state=HiveState(data.get("state", HiveState.STOP.value)),
        )
        for link in data.get("links", []):
            info = LinkInfo.from_dict(link)
            drone.links[info.peer_id] = info
        return drone


@dataclass(frozen=True)
class Route:
    nodes: tuple[str, ...]
    cost: float
    quality: float
    latency_ms: float

    @property
    def source(self) -> str:
        return self.nodes[0]

    @property
    def target(self) -> str:
        return self.nodes[-1]

    @property
    def hops(self) -> int:
        return len(self.nodes) - 1

    def next_hop(self, current: str) -> str | None:
        idx = self.nodes.index(current)
        return self.nodes[idx + 1] if idx + 1 < len(self.nodes) else None

    def __str__(self) -> str:
        return (
            " -> ".join(self.nodes)
            + f"  (hops={self.hops}, quality={self.quality:.3f}, latency={self.latency_ms:.0f} ms)"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "nodes": list(self.nodes),
            "hops": self.hops,
            "cost": round(self.cost, 5),
            "quality": round(self.quality, 5),
            "latencyMs": round(self.latency_ms, 2),
        }


@dataclass
class MeshCommand:
    target_drone_id: str
    command_type: CommandType
    payload: dict[str, Any] | None = None
    route: list[str] = field(default_factory=list)
    hop_index: int = 0
    ttl: int = 16
    command_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    timestamp: datetime = field(default_factory=utc_now)
    origin: str = "api"
    hop_timeout_s: float = 2.0

    @property
    def remaining_hops(self) -> int:
        return max(len(self.route) - 1 - self.hop_index, 0)

    @property
    def current_node(self) -> str:
        return self.route[self.hop_index]

    @property
    def next_node(self) -> str | None:
        nxt = self.hop_index + 1
        return self.route[nxt] if nxt < len(self.route) else None

    @property
    def at_destination(self) -> bool:
        return bool(self.route) and self.current_node == self.target_drone_id

    def advance(self) -> "MeshCommand":
        if self.next_node is None:
            raise ValueError("command already at the last node of the route")
        if self.ttl <= 0:
            raise ValueError("TTL expired")
        return MeshCommand(
            target_drone_id=self.target_drone_id,
            command_type=self.command_type,
            payload=self.payload,
            route=list(self.route),
            hop_index=self.hop_index + 1,
            ttl=self.ttl - 1,
            command_id=self.command_id,
            timestamp=self.timestamp,
            origin=self.origin,
            hop_timeout_s=self.hop_timeout_s,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "commandId": self.command_id,
            "targetDroneId": self.target_drone_id,
            "commandType": self.command_type.value,
            "commandPayload": self.payload,
            "route": self.route,
            "hopIndex": self.hop_index,
            "ttl": self.ttl,
            "timestamp": self.timestamp.isoformat(),
            "origin": self.origin,
            "hopTimeoutMs": int(self.hop_timeout_s * 1000),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "MeshCommand":
        return cls(
            target_drone_id=data["targetDroneId"],
            command_type=CommandType(data["commandType"]),
            payload=data.get("commandPayload"),
            route=list(data.get("route", [])),
            hop_index=int(data.get("hopIndex", 0)),
            ttl=int(data.get("ttl", 16)),
            command_id=data.get("commandId", uuid.uuid4().hex),
            timestamp=datetime.fromisoformat(data["timestamp"]) if data.get("timestamp") else utc_now(),
            origin=str(data.get("origin", "api")),
            hop_timeout_s=float(data.get("hopTimeoutMs", 2000)) / 1000,
        )
