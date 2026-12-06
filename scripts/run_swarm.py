from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from hivemind_mesh.domain import GeoPoint  # noqa: E402

COLORS = ["\033[96m", "\033[92m", "\033[93m", "\033[95m", "\033[94m", "\033[91m", "\033[36m", "\033[33m", "\033[35m"]
RESET = "\033[0m"


def pump(proc: subprocess.Popen, prefix: str, color: str) -> None:
    assert proc.stdout is not None
    for line in proc.stdout:
        sys.stdout.write(f"{color}{prefix:<8}{RESET}| {line}")
        sys.stdout.flush()


def wait_http(url: str, timeout_s: float = 20.0, ca: str | None = None) -> bool:
    import ssl
    ctx = ssl.create_default_context(cafile=ca) if ca and url.startswith("https") else None
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1, context=ctx) as r:
                if r.status < 500:
                    return True
        except Exception:
            time.sleep(0.3)
    return False


def main() -> None:
    p = argparse.ArgumentParser(description="Run HiveMind + drones")
    p.add_argument("--config", default=str(ROOT / "config" / "swarm_demo.json"))
    p.add_argument("--cc-url", default="http://127.0.0.1:8080")
    p.add_argument("--mock-cc", action="store_true", help="запустити mock Communication Control")
    p.add_argument("--advertise-host", default=None,
                   help="адреса HiveMind для CC; за замовч. host.docker.internal (127.0.0.1 з --mock-cc)")
    p.add_argument("--drones", nargs="*", help="ID дронів для запуску (за замовч. усі)")
    p.add_argument("--no-tls", action="store_true")
    p.add_argument("--no-map", action="store_true", help="не показувати дрони на Hive Map")
    p.add_argument("--telemetry-interval-ms", type=int, default=5000)
    p.add_argument("--log-level", default="INFO")
    args = p.parse_args()

    cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
    hive_loc = GeoPoint.from_dict(cfg["hiveLocation"])
    drones = [d for d in cfg["drones"] if not args.drones or d["droneId"] in args.drones]
    advertise = args.advertise_host or ("127.0.0.1" if args.mock_cc else "host.docker.internal")

    env = {**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8", "LOG_LEVEL": args.log_level}
    tls_args: list[str] = []
    ca = None
    if not args.no_tls:
        certs = ROOT / "certs"
        if not (certs / "server.pem").exists():
            subprocess.run([sys.executable, str(ROOT / "scripts" / "gen_certs.py")], check=True)
        ca = str(certs / "ca.pem")
        tls_args = ["--tls-cert", str(certs / "server.pem"), "--tls-key", str(certs / "server.key"), "--tls-ca", ca]

    procs: list[tuple[str, subprocess.Popen]] = []

    def spawn(name: str, cmd: list[str], color: str) -> subprocess.Popen:
        proc = subprocess.Popen(cmd, cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, encoding="utf-8", errors="replace")
        threading.Thread(target=pump, args=(proc, name, color), daemon=True).start()
        procs.append((name, proc))
        return proc

    try:
        if args.mock_cc:
            spawn("CC", [sys.executable, "-m", "hivemind_mesh.cc.mock_server", "--port",
                         args.cc_url.rsplit(":", 1)[-1].strip("/")], "\033[90m")
            if not wait_http(f"{args.cc_url}/api/v1/client/area"):
                sys.exit("mock CC did not start")

        hive_cmd = [sys.executable, "-m", "hivemind_mesh.hive", "--hive-id", cfg["hiveId"],
                    "--cc-url", args.cc_url, "--advertise-host", advertise,
                    "--telemetry-interval-ms", str(args.telemetry_interval_ms), *tls_args]
        spawn("HIVE", hive_cmd, COLORS[0])
        if not wait_http("http://127.0.0.1:5149/api/v1/ping"):
            sys.exit("HiveMind did not start")
        hive_url = "https://127.0.0.1:5443" if tls_args else "http://127.0.0.1:5149"

        for i, d in enumerate(drones):
            east, north = hive_loc.offset_to(GeoPoint.from_dict(d["location"]))
            cmd = [sys.executable, "-m", "hivemind_mesh.drone", "--drone-id", d["droneId"],
                   "--drone-type", d["droneType"], "--port", str(d.get("port", 9101 + i)),
                   "--hive-url", hive_url, "--cc-url", args.cc_url,
                   "--offset-east-km", f"{east / 1000:.3f}", "--offset-north-km", f"{north / 1000:.3f}",
                   "--height", str(d.get("height", 120)), "--map-advertise-host", advertise, *tls_args]
            if args.no_map:
                cmd.append("--no-map")
            spawn(d["droneId"], cmd, COLORS[(i + 1) % len(COLORS)])
            time.sleep(0.4)

        print(f"\nSwarm is up: HiveMind + {len(drones)} drones. "
              f"Mesh API: http://127.0.0.1:5149/docs   Ctrl+C to stop.\n")
        while all(proc.poll() is None for _, proc in procs):
            time.sleep(0.5)
        dead = [n for n, proc in procs if proc.poll() is not None]
        print(f"process(es) exited: {dead} — stopping the swarm")
    except KeyboardInterrupt:
        print("\nstopping the swarm...")
    finally:
        for _, proc in reversed(procs):
            if proc.poll() is None:
                if os.name == "nt":
                    proc.terminate()
                else:
                    proc.send_signal(signal.SIGINT)
        for _, proc in procs:
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


if __name__ == "__main__":
    main()
