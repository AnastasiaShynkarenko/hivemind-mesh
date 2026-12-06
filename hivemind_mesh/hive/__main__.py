from __future__ import annotations

import argparse
import asyncio
import logging

from ..cc import CommunicationControlClient
from ..config import HiveSettings, apply_cloud_defaults, load_settings
from ..logging_config import setup_logging
from ..net import make_client, make_server, serve_all
from .api import create_hive_app
from .service import HiveMindService

log = logging.getLogger("hivemind")


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="HiveMind Mesh service")
    p.add_argument("--config", help="JSON-файл з налаштуваннями")
    p.add_argument("--hive-id")
    p.add_argument("--port", type=int)
    p.add_argument("--mesh-port", type=int)
    p.add_argument("--cc-url")
    p.add_argument("--advertise-host", help="адреса HiveMind для CC (за замовч. host.docker.internal)")
    p.add_argument("--telemetry-interval-ms", type=int)
    p.add_argument("--ping-interval-ms", type=int)
    p.add_argument("--tls-cert")
    p.add_argument("--tls-key")
    p.add_argument("--tls-ca")
    p.add_argument("--log-level", default=None)
    return p.parse_args()


async def run(settings: HiveSettings) -> None:
    async with make_client(settings.tls, settings.request_timeout_s) as http:
        cc = CommunicationControlClient(http, settings.cc_url, settings.cc_hive_path, settings.cc_client_path)
        service = HiveMindService(settings, cc)
        app = create_hive_app(service)
        servers = [make_server(app, settings.bind_host, settings.port)]
        if settings.tls.enabled:
            servers.append(make_server(app, settings.bind_host, settings.mesh_port, settings.tls))
        log.info("HiveMind %s on %s: public %s, port %d, CC %s", settings.hive_id, settings.platform,
                 settings.public_url, settings.port, settings.cc_url)
        await service.start()
        try:
            await serve_all(servers)
        finally:
            await service.stop()


def main() -> None:
    args = parse_args()
    setup_logging(args.log_level)
    settings = apply_cloud_defaults(load_settings(HiveSettings, "HIVE_", args.config, {
        "hive_id": args.hive_id, "port": args.port, "mesh_port": args.mesh_port, "cc_url": args.cc_url,
        "advertise_host": args.advertise_host, "telemetry_interval_ms": args.telemetry_interval_ms,
        "ping_interval_ms": args.ping_interval_ms, "tls_cert": args.tls_cert, "tls_key": args.tls_key,
        "tls_ca": args.tls_ca,
    }))
    try:
        asyncio.run(run(settings))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
