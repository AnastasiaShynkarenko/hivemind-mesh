from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from enum import Enum

import httpx

from ..domain import GeoPoint, HiveState
from .protocol import ConnectResult, connect_request, telemetry_request

log = logging.getLogger(__name__)


class HealthStatus(str, Enum):
    OK = "ok"
    NOT_REGISTERED = "missing"
    UNREACHABLE = "unreachable"


@dataclass
class CallResult:
    ok: bool
    status_code: int | None
    elapsed_ms: float
    data: dict | None = None
    error: str | None = None


class CommunicationControlClient:
    def __init__(self, http: httpx.AsyncClient, base_url: str, hive_path: str, client_path: str) -> None:
        self.http = http
        self.base_url = base_url.rstrip("/")
        self.hive_path = hive_path.strip("/")
        self.client_path = client_path.strip("/")

    def _url(self, *parts: str) -> str:
        return "/".join([self.base_url, *(p.strip("/") for p in parts)])

    async def _call(self, method: str, url: str, json: dict | None = None) -> CallResult:
        started = time.perf_counter()
        try:
            resp = await self.http.request(method, url, json=json)
            elapsed = (time.perf_counter() - started) * 1000
            data = None
            if resp.content and "json" in resp.headers.get("content-type", ""):
                data = resp.json()
            log.debug("CC %s %s -> %d (%.1f ms)", method, url, resp.status_code, elapsed)
            return CallResult(resp.is_success, resp.status_code, elapsed, data,
                              None if resp.is_success else resp.text[:200])
        except httpx.HTTPError as exc:
            elapsed = (time.perf_counter() - started) * 1000
            return CallResult(False, None, elapsed, None, f"{type(exc).__name__}: {exc}")

    async def connect(self, hive_id: str, schema: str, ip: str, port: int) -> tuple[CallResult, ConnectResult | None]:
        res = await self._call("POST", self._url(self.hive_path, "connect"),
                               connect_request(hive_id, schema, ip, port))
        parsed = ConnectResult.from_cc(res.data) if res.ok and res.data else None
        return res, parsed

    async def send_telemetry(self, hive_id: str, location: GeoPoint, speed: float,
                             height: float, state: HiveState) -> CallResult:
        return await self._call("POST", self._url(self.hive_path, "telemetry"),
                                telemetry_request(hive_id, location, speed, height, state))

    async def health(self, hive_id: str) -> tuple[HealthStatus, CallResult]:
        res = await self._call("GET", self._url(self.client_path, "hive", hive_id))
        if res.ok:
            return HealthStatus.OK, res
        if res.status_code == 404:
            return HealthStatus.NOT_REGISTERED, res
        return HealthStatus.UNREACHABLE, res
