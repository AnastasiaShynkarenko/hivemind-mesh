from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

CC = "http://127.0.0.1:8080"
MAP = "http://127.0.0.1:3000"
HIVE = "http://127.0.0.1:5149"
HIVE_ID = "HIVE-01"
CONTAINERS = ["hm-redis", "hm-com-control", "hm-map-client"]
SWARM_PORTS = [5149, 5443] + list(range(9101, 9109)) + list(range(9201, 9209))
COMPOSE = ["docker", "compose", "-f", str(ROOT / "docker" / "docker-compose.yml")]

if os.name == "nt":
    os.system("")
try:
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
except Exception:
    pass

GREEN, RED, YELLOW, GREY, BOLD, RESET = "\033[92m", "\033[91m", "\033[93m", "\033[90m", "\033[1m", "\033[0m"
problems: list[tuple[str, str]] = []
warnings: list[str] = []


def section(title: str) -> None:
    print(f"\n{BOLD}== {title} =={RESET}")


def ok(msg: str) -> None:
    print(f"  {GREEN}[OK]{RESET} {msg}")


def fail(msg: str, hint: str) -> None:
    print(f"  {RED}[!!]{RESET} {msg}\n       {YELLOW}Що зробити:{RESET} {hint}")
    problems.append((msg, hint))


def warn(msg: str) -> None:
    print(f"  {YELLOW}[..]{RESET} {msg}")
    warnings.append(msg)


def info(msg: str) -> None:
    print(f"  {GREY}     {msg}{RESET}")


def http(method: str, url: str, body: dict | None = None, timeout: float = 4.0):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            status = r.status
    except urllib.error.HTTPError as e:
        raw, status = e.read(), e.code
    except Exception:
        return None, None
    try:
        return status, json.loads(raw or b"null")
    except ValueError:
        return status, raw.decode("utf-8", "replace")


def wait_for(cond, timeout_s: float, step: float = 1.0):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        res = cond()
        if res:
            return res
        time.sleep(step)
    return None


def port_free(port: int) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.5)
    try:
        s.connect(("127.0.0.1", port))
        return False
    except OSError:
        return True
    finally:
        s.close()


def run(cmd: list[str], timeout: float = 30.0) -> tuple[int | None, str]:
    try:
        p = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=timeout)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except FileNotFoundError:
        return None, "not found"
    except subprocess.TimeoutExpired:
        return None, "timeout"


def check_environment() -> bool:
    section("1. Python і проєкт")
    v = sys.version_info
    if v >= (3, 11):
        ok(f"Python {v.major}.{v.minor}.{v.micro}")
    else:
        fail(f"Python {v.major}.{v.minor} — потрібен 3.11 або новіший", "встановіть Python 3.11+ і створіть .venv заново")

    if sys.prefix != sys.base_prefix:
        ok(f"віртуальне середовище активне ({Path(sys.prefix).name})")
    else:
        fail("віртуальне середовище .venv НЕ активне",
             r"виконайте  .venv\Scripts\activate  — на початку рядка має з'явитися (.venv)")

    if Path.cwd().resolve() == ROOT:
        ok("термінал відкритий у папці проєкту")
    else:
        fail(f"термінал відкритий не в папці проєкту ({Path.cwd()})",
             f'виконайте  cd "{ROOT}"  або відкрийте у VS Code саме цю папку (File → Open Folder)')

    missing = []
    for mod in ("fastapi", "uvicorn", "httpx", "cryptography", "pytest"):
        try:
            __import__(mod)
        except Exception:
            missing.append(mod)
    if missing:
        fail(f"не встановлені пакети: {', '.join(missing)}", "pip install -r requirements.txt")
        return False
    ok("пакети fastapi, uvicorn, httpx, cryptography, pytest встановлені")

    try:
        import hivemind_mesh.drone  # noqa: F401
        import hivemind_mesh.hive  # noqa: F401
        ok("код проєкту імпортується без помилок")
    except Exception as exc:
        fail(f"код проєкту не імпортується: {type(exc).__name__}: {exc}",
             "перевірте, що архів розпакований повністю і файли не змінені")
        return False

    certs = ROOT / "certs"
    if not (certs / "server.pem").exists() or not (certs / "ca.pem").exists():
        code, out = run([sys.executable, str(ROOT / "scripts" / "gen_certs.py")])
        if code == 0:
            ok("сертифікати HTTPS створено (папка certs/)")
        else:
            fail("не вдалося створити сертифікати", "python scripts/gen_certs.py  — і подивіться текст помилки")
    else:
        try:
            import datetime as dt
            from cryptography import x509
            cert = x509.load_pem_x509_certificate((certs / "server.pem").read_bytes())
            until = getattr(cert, "not_valid_after_utc", None) or cert.not_valid_after.replace(tzinfo=dt.timezone.utc)
            if until > dt.datetime.now(dt.timezone.utc):
                ok(f"сертифікати HTTPS на місці (дійсні до {until:%d.%m.%Y})")
            else:
                fail("сертифікат прострочений", "видаліть папку certs/ і запустіть preflight ще раз")
        except Exception as exc:
            fail(f"сертифікат пошкоджений ({exc})", "видаліть папку certs/ і запустіть preflight ще раз")

    cfg_path = ROOT / "docker" / "map-config.json"
    try:
        api = json.loads(cfg_path.read_text(encoding="utf-8")).get("API", "")
        if "127.0.0.1:8080" in api:
            ok(f"docker/map-config.json → {api}")
        else:
            fail(f"docker/map-config.json містить {api!r}",
                 'замініть на {"API": "http://127.0.0.1:8080/api/v1/client"} і перезапустіть map-client (див. --fix)')
    except Exception as exc:
        fail(f"не читається docker/map-config.json ({exc})", "поверніть файл з архіву")
    return True


def check_docker(fix: bool) -> bool:
    section("2. Docker: Redis, Communication Control, Hive Map")
    code, out = run(["docker", "info", "--format", "{{.ServerVersion}}"], timeout=20)
    if code is None and out == "not found":
        fail("команда docker не знайдена", "встановіть Docker Desktop або перезапустіть VS Code після встановлення")
        return False
    if code != 0:
        fail("Docker Engine не запущений", "відкрийте Docker Desktop і дочекайтесь зеленого «Engine running» внизу зліва")
        return False
    ok(f"Docker Engine працює (версія {out.strip()})")

    def running() -> dict[str, str]:
        _, ps = run(["docker", "ps", "-a", "--format", "{{.Names}}\t{{.Status}}"])
        return dict(line.split("\t", 1) for line in ps.strip().splitlines() if "\t" in line)

    states = running()
    down = [c for c in CONTAINERS if not states.get(c, "").startswith("Up")]
    if down and fix:
        info(f"запускаю контейнери: {' '.join(COMPOSE[1:])} up -d ...")
        run(COMPOSE + ["up", "-d"], timeout=180)
        time.sleep(3)
        states = running()
        down = [c for c in CONTAINERS if not states.get(c, "").startswith("Up")]
    for c in CONTAINERS:
        st = states.get(c)
        if st and st.startswith("Up"):
            ok(f"{c:<15} {st}")
        else:
            fail(f"{c:<15} {st or 'не створений'}", "docker compose -f docker/docker-compose.yml up -d   (або preflight --fix)")
    return not down


def check_cc(fix: bool, mock: bool) -> bool:
    section("3. Communication Control (127.0.0.1:8080)")
    st, area = http("GET", f"{CC}/api/v1/client/area")
    if st is None and not mock:
        st, area = (wait_for(lambda: (lambda r: r if r[0] else None)(http("GET", f"{CC}/api/v1/client/area")), 15)
                    or (None, None))
    if st != 200:
        if mock:
            info("mock CC запуститься разом із роєм (--full)")
            return True
        fail(f"CC не відповідає (статус {st})",
             "подивіться логи: docker logs hm-com-control ; перезапуск: docker restart hm-com-control")
        return False
    lat = area.get("Latitude") if isinstance(area, dict) else None
    lon = area.get("Longitude") if isinstance(area, dict) else None
    ok(f"CC відповідає; робоча зона: ({lat}, {lon})")
    ok("Swagger CC: http://127.0.0.1:8080/swagger") if http("GET", f"{CC}/swagger/index.html")[0] == 200 else None

    st, hives = http("GET", f"{CC}/api/v1/client/hive")
    ids = [h.get("HiveID") for h in hives] if isinstance(hives, list) else []
    stale = [i for i in ids if i and (i == HIVE_ID or i.startswith(HIVE_ID + "."))]
    swarm_running = http("GET", f"{HIVE}/api/v1/ping", timeout=2)[0] == 200
    if stale and not swarm_running:
        if fix:
            for i in stale:
                http("DELETE", f"{CC}/api/v1/client/hive/{i}")
            ok(f"прибрано {len(stale)} старих точок з мапи (з минулого запуску)")
        else:
            warn(f"у CC залишились {len(stale)} точок з минулого запуску — на мапі вони стоять нерухомо, "
                 f"доки не запустите рій (прибрати: preflight --fix)")
    elif not stale:
        ok("у CC немає старих записів — мапа чиста")

    st, zones = http("GET", f"{CC}/api/v1/client/interferences")
    zone_ids = [z.get("Id") or z.get("id") for z in zones if isinstance(z, dict)] if st == 200 and isinstance(zones, list) else []
    if zone_ids:
        if fix:
            for z in zone_ids:
                http("DELETE", f"{CC}/api/v1/client/interference/{z}")
            ok(f"прибрано {len(zone_ids)} старих зон РЕБ з мапи")
        else:
            warn(f"на мапі вже стоїть {len(zone_ids)} зон(и) РЕБ з минулих спроб — рій стартує з ними "
                 f"(прибрати: preflight --fix або Remove Interference на Hive Map)")
    elif st == 200:
        ok("зон РЕБ на мапі немає — ЛР5 стартує з чистого стану")
    return True


def check_map(fix: bool) -> None:
    section("4. Hive Map (127.0.0.1:3000)")
    st, _ = http("GET", f"{MAP}/")
    if st != 200:
        fail(f"мапа не відповідає (статус {st})", "docker restart hm-map-client ; відкривайте саме http://127.0.0.1:3000")
        return
    ok("сторінка мапи відкривається")
    st, cfg = http("GET", f"{MAP}/config.json")
    api = cfg.get("API", "") if isinstance(cfg, dict) else ""
    if "127.0.0.1:8080" in api:
        ok(f"мапа бере дані з {api}")
    else:
        if fix:
            run(COMPOSE + ["up", "-d", "--force-recreate", "map-client"], timeout=120)
            st, cfg = http("GET", f"{MAP}/config.json")
            api = cfg.get("API", "") if isinstance(cfg, dict) else ""
        if "127.0.0.1:8080" in api:
            ok(f"мапу перестворено, тепер вона бере дані з {api}")
        else:
            fail(f"мапа налаштована на {api or '?'}",
                 "docker compose -f docker/docker-compose.yml up -d --force-recreate map-client ; потім Ctrl+F5 у браузері")
    info("у браузері після запуску рою натисніть Ctrl+F5 — кеш старої сторінки часто ховає точки")


def check_ports(mock: bool) -> bool:
    section("5. Вільні порти для рою")
    if http("GET", f"{HIVE}/api/v1/ping", timeout=2)[0] == 200:
        warn("рій уже запущений (HiveMind відповідає на 5149). Для запису краще почати з нуля: "
             "Ctrl+C у терміналі з роєм")
        return False
    ports = SWARM_PORTS + ([8080] if mock else [])
    busy = [p for p in ports if not port_free(p)]
    if busy:
        fail(f"зайняті порти: {busy}",
             "закрийте старі вікна з роєм; якщо не допомогло — перезапустіть VS Code "
             "(або: netstat -ano | findstr :5149  → taskkill /PID <номер> /F)")
        return False
    ok("порти 5149, 5443, 9101–9108, 9201–9208 вільні")
    return True


class Swarm:
    def __init__(self, mock: bool):
        cmd = [sys.executable, str(ROOT / "scripts" / "run_swarm.py")] + (["--mock-cc"] if mock else [])
        kw: dict = {}
        if os.name == "nt":
            kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
        else:
            kw["start_new_session"] = True
        env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"}
        self.log_path = ROOT / "preflight_swarm.log"
        self.lines: list[str] = []
        self.proc = subprocess.Popen(cmd, cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     text=True, encoding="utf-8", errors="replace", **kw)
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self) -> None:
        assert self.proc.stdout is not None
        with open(self.log_path, "w", encoding="utf-8") as f:
            for line in self.proc.stdout:
                self.lines.append(line)
                f.write(line)
                f.flush()

    def has(self, text: str) -> bool:
        return any(text in l for l in self.lines)

    def stop(self) -> None:
        if self.proc.poll() is None:
            if os.name == "nt":
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(self.proc.pid)], capture_output=True)
            else:
                self.proc.send_signal(signal.SIGINT)
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()


def full_run(mock: bool) -> None:
    section("6. Пробний запуск рою (python scripts/run_swarm.py)")
    swarm = Swarm(mock)
    try:
        st = wait_for(lambda: (lambda r: r[1] if r[0] == 200 and r[1].get("connected") else None)(
            http("GET", f"{HIVE}/api/v1/status", timeout=2)), 40)
        if not st:
            if swarm.proc.poll() is not None:
                fail("рій завершився одразу після старту",
                     f"подивіться останні рядки у файлі {swarm.log_path.name}")
            elif swarm.has("connect attempt"):
                fail("HiveMind не може підключитися до CC", "перевірте розділи 2–3 вище; docker restart hm-com-control")
            else:
                fail("HiveMind не стартував за 40 с", f"подивіться файл {swarm.log_path.name}")
            return
        loc = st.get("location") or {}
        ok(f"HiveMind підключився до CC: старт ({loc.get('Latitude')}, {loc.get('Longitude')}), стан {st.get('state')}")

        drones = wait_for(lambda: (lambda r: r[1] if r[0] == 200 and isinstance(r[1], list) and len(r[1]) >= 8
                                   and all(d.get("links") for d in r[1]) else None)(
            http("GET", f"{HIVE}/api/v1/mesh/drones", timeout=2)), 40)
        if drones:
            n_links = sum(len(d["links"]) for d in drones) // 2
            ok(f"приєдналися всі 8 дронів, між ними ~{n_links} mesh-зв'язків (HTTPS-рукостискання працює)")
        else:
            _, cur = http("GET", f"{HIVE}/api/v1/mesh/drones")
            n = len(cur) if isinstance(cur, list) else 0
            fail(f"приєдналося лише {n} з 8 дронів (або без зв'язків)",
                 f"шукайте «join attempt» / «handshake» у файлі {swarm.log_path.name}")

        routes = wait_for(lambda: (lambda r: r[1] if r[0] == 200 and isinstance(r[1], dict) and len(r[1]) >= 8
                                   else None)(http("GET", f"{HIVE}/api/v1/mesh/routes", timeout=2)), 20)
        if routes:
            ok(f"маршрути HiveMind → кожен дрон побудовані ({len(routes)} шт.) — meshctl routes покаже їх")
        else:
            _, cur = http("GET", f"{HIVE}/api/v1/mesh/routes")
            warn(f"маршрут є лише до {len(cur) if isinstance(cur, dict) else 0} з 8 дронів — "
                 "перед показом meshctl routes зачекайте 10–15 с після старту рою")

        on_map = wait_for(lambda: (lambda r: [h for h in r[1] if str(h.get("HiveID", "")).startswith(HIVE_ID)]
                                   if r[0] == 200 and isinstance(r[1], list)
                                   and sum(str(h.get("HiveID", "")).startswith(HIVE_ID + ".") for h in r[1]) >= 8
                                   else None)(http("GET", f"{CC}/api/v1/client/hive")), 25)
        if on_map:
            ok(f"CC бачить {len(on_map)} точок (HIVE-01 + 8 дронів) — саме їх малює Hive Map")
        else:
            fail("на мапі будуть не всі дрони", f"шукайте «Hive Map» у файлі {swarm.log_path.name}")

        lat, lon = loc.get("Latitude"), loc.get("Longitude")
        if lat is not None:
            dest = {"Latitude": round(lat + 0.01, 6), "Longitude": round(lon + 0.01, 6)}
            http("PATCH", f"{CC}/api/v1/client/hive", {"Hives": [HIVE_ID], "Destination": dest})
            moved = wait_for(lambda: (lambda r: r[0] == 200 and r[1].get("state") == "Move")(
                http("GET", f"{HIVE}/api/v1/status", timeout=2)), 12)
            if moved:
                ok("команда Move дійшла з CC до HiveMind (кнопка Move Hives працюватиме)")
            else:
                fail("команда Move з CC не дійшла до HiveMind",
                     "дозвольте Python у брандмауері Windows (Панель керування → Брандмауер → Дозволити програму → "
                     "python.exe, галочка «Приватні»), потім повторіть preflight --full")
            http("POST", f"{CC}/api/v1/client/hive/stop", {"Hives": [HIVE_ID]})
            stopped = wait_for(lambda: (lambda r: r[0] == 200 and r[1].get("state") == "Stop")(
                http("GET", f"{HIVE}/api/v1/status", timeout=2)), 12)
            ok("команда Stop дійшла (кнопка Stop Hives працюватиме)") if stopped else \
                fail("команда Stop з CC не дійшла до HiveMind", "див. пораду про брандмауер вище")

        check_mesh_delivery()
        check_topology()
        check_degradation()

        _, st = http("GET", f"{HIVE}/api/v1/status")
        if isinstance(st, dict) and st.get("failedPings", 0) == 0:
            ok("перевірки зв'язку з CC без помилок")
        errors = [l.rstrip() for l in swarm.lines if "Traceback" in l or "| ERROR" in l]
        if errors:
            warn(f"у логах рою є {len(errors)} рядків з ERROR (повний лог: {swarm.log_path.name}):")
            for l in errors[:3]:
                info(l[:150])
        else:
            ok("у логах рою немає помилок")
    finally:
        info("зупиняю пробний рій...")
        swarm.stop()
        free = wait_for(lambda: all(port_free(p) for p in SWARM_PORTS), 15)
        if free:
            ok("пробний рій зупинено, порти знову вільні")
        else:
            fail("після зупинки деякі порти ще зайняті", "перезапустіть VS Code перед записом")
        if not mock:
            _, hives = http("GET", f"{CC}/api/v1/client/hive")
            for h in hives if isinstance(hives, list) else []:
                hid = str(h.get("HiveID", ""))
                if hid == HIVE_ID or hid.startswith(HIVE_ID + "."):
                    http("DELETE", f"{CC}/api/v1/client/hive/{hid}")


def check_mesh_delivery() -> None:
    section("6а. ЛР3: передача команд дронам через mesh")
    _, routes = http("GET", f"{HIVE}/api/v1/mesh/routes")
    if not isinstance(routes, dict) or not routes:
        fail("HiveMind не бачить маршрутів до дронів", "зачекайте 15 с після старту рою і повторіть")
        return
    far = max(routes, key=lambda d: routes[d]["hops"])
    st, rep = http("POST", f"{HIVE}/api/v1/mesh/drones/{far}/command", {"commandType": "GetTelemetry"}, timeout=15)
    if st == 200 and rep.get("delivered"):
        ok(f"GetTelemetry дійшла до {far} маршрутом {' -> '.join(rep['route'])} "
           f"({rep['hops']} хопи, {rep['totalMs']:.0f} мс) і відповідь повернулась")
    else:
        fail(f"команда до {far} не доставлена: {rep.get('reason') if isinstance(rep, dict) else st}",
             f"подивіться рядки «cmd» у файлі preflight_swarm.log")
        return

    target = "S4" if "S4" in routes else far
    _, drones = http("GET", f"{HIVE}/api/v1/mesh/drones")
    loc = next((d["location"] for d in drones if d["droneId"] == target), None) if isinstance(drones, list) else None
    if loc:
        dest = {"Latitude": loc["Lat"] + 0.004, "Longitude": loc["Long"] + 0.004}
        st, rep = http("POST", f"{HIVE}/api/v1/mesh/drones/{target}/command",
                       {"commandType": "Move", "Destination": dest}, timeout=15)
        mode = (rep.get("result") or {}).get("mode") if isinstance(rep, dict) else None
        if st == 200 and rep.get("delivered") and mode == "autonomous":
            ok(f"Move для {target} виконано через mesh: {target} вийшов зі строю (meshctl shift працюватиме)")
        else:
            fail(f"Move для {target} не виконано", "подивіться рядки «cmd» у файлі preflight_swarm.log")
        http("POST", f"{HIVE}/api/v1/mesh/drones/{target}/command", {"commandType": "FollowHive"}, timeout=15)


def check_topology() -> None:
    section("6б. ЛР4: перебудова топології за запитом")
    st, page = http("GET", f"{HIVE}/api/v1/mesh/view-data")
    if st == 200 and isinstance(page, dict) and page.get("nodes"):
        ok(f"Mesh View працює: відкрийте {HIVE}/mesh/view у браузері")
    else:
        fail("Mesh View не відповідає", "перевірте, що HiveMind запущено з кодом ЛР4")
        return
    for kind in ("tree", "star", "mesh"):
        st, r = http("POST", f"{HIVE}/api/v1/mesh/topology/rebuild", {"kind": kind}, timeout=60)
        if st == 200 and r.get("converged"):
            ok(f"{kind}: v{r['version']}, {r['before']['links']} -> {r['after']['links']} зв'язків, "
               f"покриття {r['after']['coverage'] * 100:.0f}%, {r['totalMs'] / 1000:.1f} с")
        else:
            fail(f"перебудова в {kind} не завершилась", "подивіться рядки «topology» у файлі preflight_swarm.log")
            return


def check_degradation() -> None:
    section("6в. ЛР5: деградація зв'язків")
    st, r = http("POST", f"{HIVE}/api/v1/mesh/degradation/links", {"a": "R1", "b": "S2", "qualityFactor": 0.2})
    if st != 200 or not r.get("applied"):
        fail("емуляція деградації не застосувалась", "перевірте, що дрони R1 і S2 запущені (рядки R1/S2 у логах)")
        return
    seen = None
    for _ in range(12):
        time.sleep(1)
        st, d = http("GET", f"{HIVE}/api/v1/mesh/degradation")
        row = next((x for x in d.get("links", []) if {x["a"], x["b"]} == {"R1", "S2"}), None) if st == 200 else None
        if row and row["state"] == "Degraded":
            seen = row
            break
    http("DELETE", f"{HIVE}/api/v1/mesh/degradation/links/R1/S2")
    if seen:
        ok(f"R1 - S2 погіршено до x0.2: HiveMind бачить Degraded, q={seen['quality']:.2f}; емуляцію знято")
    else:
        fail("HiveMind не побачив деградацію R1 - S2 за 12 с", "подивіться рядки «degraded» у preflight_swarm.log")
    st, z = http("POST", f"{HIVE}/api/v1/mesh/degradation/zones", {"eastKm": 5.4, "northKm": 2.4, "radiusKm": 1.5})
    if st == 201:
        time.sleep(4)
        st, d = http("GET", f"{HIVE}/api/v1/mesh/degradation")
        jammed = [x for x in d.get("links", []) if x["ewFactor"] < 0.98]
        http("DELETE", f"{HIVE}/api/v1/mesh/degradation/zones/{z['id']}")
        if jammed:
            ok(f"зона РЕБ біля S2: під дією {len(jammed)} зв'язк(и); зону прибрано")
        else:
            fail("зона РЕБ не вплинула на зв'язки", "перевірте координати HiveMind і дронів")
    else:
        fail("не вдалося додати пробну зону РЕБ", str(z))


def run_tests() -> None:
    section("7. Автотести (python -m pytest -q)")
    t0 = time.time()
    code, out = run([sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-o", "addopts="], timeout=600)
    summary = [l.strip("= ").strip() for l in out.splitlines() if " passed" in l or " failed" in l or " error" in l]
    result = summary[-1] if summary else out.strip().splitlines()[-1:] or "?"
    if code == 0:
        ok(f"{result}  ({time.time() - t0:.0f} с)")
    else:
        fail(f"тести не пройшли: {result}", "запустіть python -m pytest -v і подивіться, який саме тест падає")


def main() -> None:
    p = argparse.ArgumentParser(description="Перевірка перед записом захисту")
    p.add_argument("--full", action="store_true", help="пробний запуск рою і команд через CC")
    p.add_argument("--tests", action="store_true", help="запустити pytest")
    p.add_argument("--fix", action="store_true", help="підняти контейнери, прибрати старі точки, перестворити мапу")
    p.add_argument("--mock-cc", action="store_true", help="без Docker")
    a = p.parse_args()

    print(f"{BOLD}Перевірка перед записом захисту — HiveMind Mesh{RESET}  ({ROOT})")
    env_ok = check_environment()
    infra_ok = True
    if not a.mock_cc:
        infra_ok = check_docker(a.fix) and check_cc(a.fix, False)
        if infra_ok:
            check_map(a.fix)
    ports_ok = check_ports(a.mock_cc)

    if a.full:
        if env_ok and infra_ok and ports_ok:
            full_run(a.mock_cc)
        else:
            section("6. Пробний запуск рою")
            warn("пропущено — спочатку виправте проблеми вище")
    if a.tests:
        if env_ok and ports_ok:
            run_tests()
        else:
            section("7. Автотести")
            warn("пропущено — спочатку виправте проблеми вище")

    print()
    if problems:
        print(f"{RED}{BOLD}Є ПРОБЛЕМИ: {len(problems)}{RESET}")
        for i, (msg, hint) in enumerate(problems, 1):
            print(f"  {i}. {msg}\n     → {hint}")
        print("\nВиправте їх і запустіть перевірку ще раз.")
        sys.exit(1)
    if not a.full:
        print(f"{GREEN}{BOLD}Базова перевірка пройдена.{RESET} "
              "Для повної впевненості: python scripts/preflight.py --full")
    else:
        print(f"{GREEN}{BOLD}ГОТОВО ДО ЗАПИСУ.{RESET} Запускайте рій: python scripts/run_swarm.py")
    if warnings:
        print(f"{YELLOW}Зауваження: {len(warnings)} (див. [..] вище) — запис вони не блокують.{RESET}")


if __name__ == "__main__":
    main()
