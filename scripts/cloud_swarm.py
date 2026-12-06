from __future__ import annotations

import argparse
import base64
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from hivemind_mesh.domain import GeoPoint  # noqa: E402

TLS_FILES = {"SWARM_TLS_CERT_B64": "server.pem", "SWARM_TLS_KEY_B64": "server.key", "SWARM_TLS_CA_B64": "ca.pem"}


def env(name: str, default: str | None = None) -> str:
    value = os.getenv(name, default)
    if not value:
        sys.exit(f"cloud_swarm: змінна оточення {name} не задана")
    return value


def write_tls(out: Path) -> list[str]:
    present = [k for k in TLS_FILES if os.getenv(k)]
    if not present:
        print("cloud_swarm: TLS-сертифікати не передані — дрони працюють по HTTP", flush=True)
        return []
    if len(present) != len(TLS_FILES):
        sys.exit(f"cloud_swarm: потрібні всі три змінні {', '.join(TLS_FILES)}")
    out.mkdir(parents=True, exist_ok=True)
    for var, name in TLS_FILES.items():
        (out / name).write_bytes(base64.b64decode(os.environ[var]))
    os.chmod(out / "server.key", 0o600)
    return ["--tls-cert", str(out / "server.pem"), "--tls-key", str(out / "server.key"),
            "--tls-ca", str(out / "ca.pem")]


def pump(proc: subprocess.Popen, prefix: str) -> None:
    assert proc.stdout is not None
    for line in proc.stdout:
        sys.stdout.write(f"{prefix:<4}| {line}")
        sys.stdout.flush()


def main() -> None:
    p = argparse.ArgumentParser(description="Рій дронів в одному контейнері (CaaS)")
    p.add_argument("--config", default=os.getenv("SWARM_CONFIG", str(ROOT / "config" / "swarm_demo.json")))
    p.add_argument("--drones", nargs="*", default=(os.getenv("SWARM_DRONES") or "").split() or None)
    args = p.parse_args()

    hive_url = env("HIVE_URL").rstrip("/")
    cc_url = env("CC_URL").rstrip("/")
    public_host = env("PUBLIC_HOST")
    port_base = int(os.getenv("PORT_BASE", "9101"))
    map_port_base = int(os.getenv("MAP_PORT_BASE", "9201"))
    tls_args = write_tls(Path(os.getenv("SWARM_TLS_DIR", "/tmp/swarm-certs")))

    cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
    hive_loc = GeoPoint.from_dict(cfg["hiveLocation"])
    drones = [d for d in cfg["drones"] if not args.drones or d["droneId"] in args.drones]

    base_env = {**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8",
                "DRONE_ADVERTISE_HOST": public_host, "DRONE_LOCAL_PEER_HOST": "127.0.0.1"}
    commands: dict[str, list[str]] = {}
    for i, d in enumerate(drones):
        east, north = hive_loc.offset_to(GeoPoint.from_dict(d["location"]))
        commands[d["droneId"]] = [
            sys.executable, "-m", "hivemind_mesh.drone", "--drone-id", d["droneId"],
            "--drone-type", d["droneType"], "--port", str(port_base + i), "--map-port", str(map_port_base + i),
            "--hive-url", hive_url, "--cc-url", cc_url, "--map-advertise-host", public_host,
            "--offset-east-km", f"{east / 1000:.3f}", "--offset-north-km", f"{north / 1000:.3f}",
            "--height", str(d.get("height", 120)), *tls_args]

    print(f"cloud_swarm: {len(commands)} дронів, публічна адреса {public_host}, "
          f"порти {port_base}-{port_base + len(commands) - 1} (mesh) і "
          f"{map_port_base}-{map_port_base + len(commands) - 1} (команди CC); HiveMind {hive_url}; CC {cc_url}",
          flush=True)

    procs: dict[str, subprocess.Popen] = {}
    restarts: dict[str, int] = {k: 0 for k in commands}
    stopping = False

    def spawn(drone_id: str) -> None:
        proc = subprocess.Popen(commands[drone_id], cwd=ROOT, env=base_env, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
        threading.Thread(target=pump, args=(proc, drone_id), daemon=True).start()
        procs[drone_id] = proc

    def stop(*_) -> None:
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    for drone_id in commands:
        spawn(drone_id)
        time.sleep(0.4)

    while not stopping:
        time.sleep(1)
        for drone_id, proc in list(procs.items()):
            if proc.poll() is not None and not stopping:
                restarts[drone_id] += 1
                print(f"cloud_swarm: {drone_id} завершився (код {proc.returncode}), "
                      f"перезапуск #{restarts[drone_id]}", flush=True)
                time.sleep(min(10, 2 * restarts[drone_id]))
                spawn(drone_id)

    print("cloud_swarm: зупиняю дрони...", flush=True)
    for proc in procs.values():
        if proc.poll() is None:
            proc.send_signal(signal.SIGINT)
    for proc in procs.values():
        try:
            proc.wait(timeout=6)
        except subprocess.TimeoutExpired:
            proc.kill()


if __name__ == "__main__":
    main()
