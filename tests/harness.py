from __future__ import annotations

import asyncio
import socket
import time
from dataclasses import dataclass, field

import httpx

from hivemind_mesh.cc import CommunicationControlClient
from hivemind_mesh.cc.mock_server import create_mock_cc_app
from hivemind_mesh.config import DroneSettings, HiveSettings
from hivemind_mesh.drone.api import create_drone_app
from hivemind_mesh.drone.service import DroneService
from hivemind_mesh.hive.api import create_hive_app
from hivemind_mesh.hive.service import HiveMindService
from hivemind_mesh.net import make_server


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def wait_until(predicate, timeout: float = 5.0, interval: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = predicate()
        if asyncio.iscoroutine(result):
            result = await result
        if result:
            return True
        await asyncio.sleep(interval)
    return False


class Server:
    def __init__(self, app, port: int) -> None:
        self.app, self.port = app, port
        self.server = make_server(app, "127.0.0.1", port)
        self.task: asyncio.Task | None = None

    async def start(self) -> "Server":
        self.server = make_server(self.app, "127.0.0.1", self.port)
        self.task = asyncio.create_task(self.server.serve())
        assert await wait_until(lambda: self.server.started, 5)
        return self

    async def stop(self) -> None:
        self.server.should_exit = True
        if self.task:
            try:
                await asyncio.wait_for(asyncio.shield(self.task), 4)
            except asyncio.TimeoutError:
                self.server.force_exit = True
                await self.task


@dataclass
class Stack:
    cc_port: int = field(default_factory=free_port)
    hive_port: int = field(default_factory=free_port)
    cc: Server | None = None
    hive: HiveMindService | None = None
    hive_server: Server | None = None
    drones: dict[str, tuple[DroneService, Server]] = field(default_factory=dict)
    clients: list[httpx.AsyncClient] = field(default_factory=list)

    def _client(self) -> httpx.AsyncClient:
        c = httpx.AsyncClient(timeout=1.0)
        self.clients.append(c)
        return c

    async def start_cc(self) -> Server:
        self.cc = await Server(create_mock_cc_app({"TelemetryInterval_MS": 300, "PingInterval_MS": 200}),
                               self.cc_port).start()
        return self.cc

    async def start_hive(self, **overrides) -> HiveMindService:
        s = HiveSettings(port=self.hive_port, advertise_host="127.0.0.1",
                         cc_url=f"http://127.0.0.1:{self.cc_port}", connect_retry_interval_s=0.2,
                         telemetry_interval_ms=300, ping_interval_ms=200, max_failed_pings=3,
                         movement_tick_s=0.1, speed_factor=100, drone_stale_s=1.5, request_timeout_s=1.0)
        for k, v in overrides.items():
            setattr(s, k, v)
        cc = CommunicationControlClient(self._client(), s.cc_url, s.cc_hive_path, s.cc_client_path)
        self.hive = HiveMindService(s, cc)
        self.hive_server = await Server(create_hive_app(self.hive), self.hive_port).start()
        await self.hive.start()
        return self.hive

    async def stop_hive(self) -> None:
        await self.hive.stop()
        await self.hive_server.stop()

    async def start_drone(self, drone_id: str, drone_type: str, east_km: float, north_km: float,
                          **overrides) -> DroneService:
        port = free_port()
        s = DroneSettings(drone_id=drone_id, drone_type=drone_type, port=port, advertise_host="127.0.0.1",
                          hive_url=f"http://127.0.0.1:{self.hive_port}", offset_east_km=east_km,
                          offset_north_km=north_km, join_retry_interval_s=0.2, report_interval_s=0.3,
                          peer_ping_interval_s=0.2, peer_ping_timeout_s=0.3, max_failed_reports=2,
                          show_on_map=False, request_timeout_s=1.0)
        for k, v in overrides.items():
            setattr(s, k, v)
        drone = DroneService(s, self._client())
        server = await Server(create_drone_app(drone), port).start()
        await drone.start()
        self.drones[drone_id] = (drone, server)
        return drone

    async def stop_drone(self, drone_id: str, leave: bool = False) -> None:
        drone, server = self.drones.pop(drone_id)
        await drone.stop(leave=leave)
        await server.stop()

    async def close(self) -> None:
        for drone_id in list(self.drones):
            await self.stop_drone(drone_id)
        if self.hive:
            await self.hive.stop()
        for srv in (self.hive_server, self.cc):
            if srv and srv.task and not srv.task.done():
                await srv.stop()
        for c in self.clients:
            await c.aclose()


def run(coro_fn):
    async def wrapper():
        stack = Stack()
        try:
            await coro_fn(stack)
        finally:
            await stack.close()
    asyncio.run(wrapper())
