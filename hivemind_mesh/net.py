from __future__ import annotations

import asyncio
import inspect
import logging
import ssl

import httpx
import uvicorn
from fastapi import FastAPI

from .config import TlsSettings

log = logging.getLogger(__name__)

_NO_TELEMETRY = {"tracing": False, "metrics": False, "logs": False}


def make_app(**kwargs) -> FastAPI:
    if "telemetry" in inspect.signature(FastAPI.__init__).parameters:
        kwargs.setdefault("telemetry", dict(_NO_TELEMETRY))
    return FastAPI(**kwargs)


def make_verify(tls: TlsSettings) -> bool | ssl.SSLContext:
    if not tls.ca_file:
        return True
    ctx = ssl.create_default_context()
    ctx.load_verify_locations(cafile=tls.ca_file)
    return ctx


def make_client(tls: TlsSettings, timeout_s: float) -> httpx.AsyncClient:
    verify = make_verify(tls)
    limits = httpx.Limits(max_keepalive_connections=20, keepalive_expiry=2.0)
    return httpx.AsyncClient(timeout=timeout_s, verify=verify, limits=limits)


def make_server(app, host: str, port: int, tls: TlsSettings | None = None) -> uvicorn.Server:
    kwargs = dict(app=app, host=host, port=port, lifespan="off", log_level="warning",
                  access_log=False, timeout_graceful_shutdown=2)
    if tls and tls.enabled:
        kwargs.update(ssl_certfile=tls.cert_file, ssl_keyfile=tls.key_file)
    server = uvicorn.Server(uvicorn.Config(**kwargs))
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
    return server


async def serve_all(servers: list[uvicorn.Server]) -> None:
    tasks = [asyncio.create_task(s.serve()) for s in servers]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for t in done:
            if t.exception():
                raise t.exception()  # type: ignore[misc]
    finally:
        for s in servers:
            s.should_exit = True
        await asyncio.gather(*tasks, return_exceptions=True)
