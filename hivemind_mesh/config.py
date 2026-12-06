from __future__ import annotations

import base64
import json
import os
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any, TypeVar

T = TypeVar("T")


@dataclass
class TlsSettings:
    cert_file: str | None = None
    key_file: str | None = None
    ca_file: str | None = None

    @property
    def enabled(self) -> bool:
        return bool(self.cert_file and self.key_file)


@dataclass
class HiveSettings:
    hive_id: str = "HIVE-01"
    bind_host: str = "0.0.0.0"
    port: int = 5149
    mesh_port: int = 5443
    advertise_host: str = "host.docker.internal"
    advertise_schema: str = "http"
    advertise_port: int | None = None
    platform: str = "local"

    cc_url: str = "http://127.0.0.1:8080"
    cc_hive_path: str = "api/v1/hive"
    cc_client_path: str = "api/v1/client"

    initial_lat: float | None = None
    initial_lon: float | None = None

    connect_retry_interval_s: float = 3.0
    telemetry_interval_ms: int | None = None
    ping_interval_ms: int | None = None
    max_failed_pings: int = 10
    request_timeout_s: float = 5.0

    speed_factor: float = 10.0
    movement_tick_s: float = 1.0

    radio_range_m: float = 4_000.0
    hive_range_m: float = 6_500.0
    drone_stale_s: float = 15.0

    hop_timeout_s: float = 2.0
    max_delivery_attempts: int = 3
    suspect_link_ttl_s: float = 10.0

    tls_cert: str | None = None
    tls_key: str | None = None
    tls_ca: str | None = None
    tls_ca_b64: str | None = None

    @property
    def tls(self) -> TlsSettings:
        return TlsSettings(self.tls_cert, self.tls_key, self.tls_ca)

    @property
    def public_port(self) -> int:
        return self.advertise_port or self.port

    @property
    def public_url(self) -> str:
        default = 443 if self.advertise_schema == "https" else 80
        port = "" if self.public_port == default else f":{self.public_port}"
        return f"{self.advertise_schema}://{self.advertise_host}{port}"


@dataclass
class DroneSettings:
    drone_id: str = "S1"
    drone_type: str = "Scout"
    bind_host: str = "0.0.0.0"
    port: int = 9101
    advertise_host: str = "127.0.0.1"
    map_advertise_host: str = "host.docker.internal"
    local_peer_host: str | None = None

    hive_url: str = "http://127.0.0.1:5149"
    offset_east_km: float = 0.0
    offset_north_km: float = 0.0
    height: float = 120.0

    join_retry_interval_s: float = 3.0
    report_interval_s: float = 3.0
    peer_ping_interval_s: float = 2.0
    peer_ping_timeout_s: float = 1.0
    max_failed_reports: int = 3
    max_failed_peer_pings: int = 3
    request_timeout_s: float = 3.0
    radio_range_m: float = 4_000.0
    speed_mps: float = 80.0
    movement_tick_s: float = 1.0
    link_loss_failsafe_s: float = 10.0
    map_port: int | None = None

    show_on_map: bool = True
    cc_url: str = "http://127.0.0.1:8080"
    map_telemetry_interval_s: float = 5.0

    tls_cert: str | None = None
    tls_key: str | None = None
    tls_ca: str | None = None

    @property
    def tls(self) -> TlsSettings:
        return TlsSettings(self.tls_cert, self.tls_key, self.tls_ca)

    @property
    def scheme(self) -> str:
        return "https" if self.tls.enabled else "http"

    @property
    def cc_port(self) -> int:
        if self.map_port:
            return self.map_port
        return self.port + 100 if self.tls.enabled else self.port


def apply_cloud_defaults(settings: HiveSettings) -> HiveSettings:
    port = os.getenv("PORT")
    if port and not os.getenv("HIVE_PORT"):
        settings.port = int(port)
    host = os.getenv("RENDER_EXTERNAL_HOSTNAME")
    if host and not os.getenv("HIVE_ADVERTISE_HOST"):
        settings.advertise_host = host
        settings.advertise_schema = "https"
        settings.advertise_port = 443
        settings.platform = "render"
    if settings.tls_ca_b64 and not settings.tls_ca:
        target = Path(os.getenv("TMPDIR", "/tmp")) / "hivemind-mesh-ca.pem"
        target.write_bytes(base64.b64decode(settings.tls_ca_b64))
        settings.tls_ca = str(target)
    return settings


def _coerce(value: str, current: Any, annotation: str) -> Any:
    if "bool" in annotation:
        return value.strip().lower() in {"1", "true", "yes", "on"}
    if "int" in annotation and "float" not in annotation:
        return int(value)
    if "float" in annotation:
        return float(value)
    return value


def load_settings(cls: type[T], prefix: str, config_file: str | None = None,
                  overrides: dict[str, Any] | None = None) -> T:
    obj = cls()
    names = {f.name: f for f in fields(cls)}

    if config_file:
        data = json.loads(Path(config_file).read_text(encoding="utf-8"))
        for key, value in data.items():
            if key in names:
                setattr(obj, key, value)

    for name, f in names.items():
        env_value = os.getenv(f"{prefix}{name.upper()}")
        if env_value is not None and env_value != "":
            setattr(obj, name, _coerce(env_value, getattr(obj, name), str(f.type)))

    for key, value in (overrides or {}).items():
        if value is not None and key in names:
            setattr(obj, key, value)
    return obj
