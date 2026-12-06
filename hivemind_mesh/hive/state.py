from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from ..cc.protocol import Interference, OperationalArea
from ..domain import GeoPoint, HiveState
from ..domain.models import utc_now


@dataclass
class HiveRuntimeState:
    hive_id: str
    connected: bool = False
    state: HiveState = HiveState.STOP
    area: OperationalArea | None = None
    location: GeoPoint | None = None
    destination: GeoPoint | None = None
    height: float = 0.0
    interferences: dict[str, Interference] = field(default_factory=dict)

    connect_attempts: int = 0
    failed_pings: int = 0
    telemetry_sent: int = 0
    telemetry_failed: int = 0
    last_telemetry_at: datetime | None = None
    connected_at: datetime | None = None
    last_cc_latency_ms: float | None = None

    @property
    def base_speed(self) -> float:
        return self.area.speed if self.area else 0.0

    @property
    def current_speed(self) -> float:
        return self.base_speed if self.state is HiveState.MOVE else 0.0

    def mark_connected(self) -> None:
        self.connected = True
        self.connected_at = utc_now()
        self.failed_pings = 0
        if self.state is HiveState.ERROR:
            self.state = HiveState.MOVE if self.destination else HiveState.STOP

    def in_interference(self) -> list[str]:
        if self.location is None:
            return []
        return [i.interference_id for i in self.interferences.values() if i.contains(self.location)]

    def telemetry(self) -> dict:
        return {
            "hiveID": self.hive_id,
            "location": self.location.to_cc_dict() if self.location else None,
            "speed": self.current_speed,
            "height": self.height,
            "state": self.state.value,
            "destination": self.destination.to_cc_dict() if self.destination else None,
            "inInterference": self.in_interference(),
            "timestamp": utc_now().isoformat(),
        }

    def to_dict(self) -> dict:
        return {
            **self.telemetry(),
            "connected": self.connected,
            "area": self.area.to_dict() if self.area else None,
            "interferences": [i.to_dict() for i in self.interferences.values()],
            "connectAttempts": self.connect_attempts,
            "failedPings": self.failed_pings,
            "telemetrySent": self.telemetry_sent,
            "telemetryFailed": self.telemetry_failed,
            "lastCcLatencyMs": self.last_cc_latency_ms,
            "connectedAt": self.connected_at.isoformat() if self.connected_at else None,
        }
