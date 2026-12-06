from __future__ import annotations

import argparse
import asyncio

from ..config import DroneSettings, load_settings
from ..logging_config import setup_logging
from ..net import make_client, make_server, serve_all
from .api import create_drone_app
from .service import DroneService


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Drone service")
    p.add_argument("--config", help="JSON-файл з налаштуваннями")
    p.add_argument("--drone-id")
    p.add_argument("--drone-type", choices=["Scout", "Striker", "Relay"])
    p.add_argument("--port", type=int)
    p.add_argument("--map-port", type=int, help="HTTP-порт для команд від Communication Control")
    p.add_argument("--hive-url", help="адреса HiveMind, напр. https://127.0.0.1:5443")
    p.add_argument("--offset-east-km", type=float)
    p.add_argument("--offset-north-km", type=float)
    p.add_argument("--height", type=float)
    p.add_argument("--cc-url")
    p.add_argument("--map-advertise-host", help="адреса дрона для Communication Control")
    p.add_argument("--no-map", action="store_true", help="не показувати дрон на Hive Map")
    p.add_argument("--tls-cert")
    p.add_argument("--tls-key")
    p.add_argument("--tls-ca")
    p.add_argument("--log-level", default=None)
    return p.parse_args()


async def run(settings: DroneSettings) -> None:
    async with make_client(settings.tls, settings.request_timeout_s) as http:
        service = DroneService(settings, http)
        app = create_drone_app(service)
        servers = [make_server(app, settings.bind_host, settings.port, settings.tls)]
        if settings.cc_port != settings.port:
            servers.append(make_server(app, settings.bind_host, settings.cc_port))
        await service.start()
        try:
            await serve_all(servers)
        finally:
            await service.stop()


def main() -> None:
    args = parse_args()
    setup_logging(args.log_level)
    settings = load_settings(DroneSettings, "DRONE_", args.config, {
        "drone_id": args.drone_id, "drone_type": args.drone_type, "port": args.port, "map_port": args.map_port,
        "hive_url": args.hive_url, "offset_east_km": args.offset_east_km,
        "offset_north_km": args.offset_north_km, "height": args.height, "cc_url": args.cc_url,
        "map_advertise_host": args.map_advertise_host,
        "show_on_map": False if args.no_map else None,
        "tls_cert": args.tls_cert, "tls_key": args.tls_key, "tls_ca": args.tls_ca,
    })
    try:
        asyncio.run(run(settings))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
