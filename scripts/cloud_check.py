from __future__ import annotations

import argparse
import os
import socket
import ssl
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

import httpx
from cryptography import x509

ROOT = Path(__file__).resolve().parents[1]
GREEN, RED, YELLOW, CYAN, GREY, BOLD, RESET = ("\033[92m", "\033[91m", "\033[93m", "\033[96m", "\033[90m",
                                                "\033[1m", "\033[0m")
problems: list[str] = []

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass
if os.name == "nt":
    os.system("")


def section(title: str) -> None:
    print(f"\n{BOLD}== {title} =={RESET}")


def ok(msg: str) -> None:
    print(f"  {GREEN}[OK]{RESET} {msg}")


def bad(msg: str, hint: str = "") -> None:
    problems.append(msg)
    print(f"  {RED}[!!]{RESET} {msg}")
    if hint:
        print(f"       {YELLOW}Що зробити:{RESET} {hint}")


def note(msg: str) -> None:
    print(f"  {GREY}{msg}{RESET}")


def read_env(path: Path) -> dict[str, str]:
    data: dict[str, str] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                data[k.strip()] = v.strip().strip('"')
    return data


def cert_info(host: str, port: int) -> dict | None:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    try:
        with socket.create_connection((host, port), timeout=8) as raw, ctx.wrap_socket(raw, server_hostname=host) as s:
            der = s.getpeercert(binary_form=True)
            version = s.version()
    except OSError:
        return None
    cert = x509.load_der_x509_certificate(der)
    try:
        sans = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        names = [str(n.value) for n in sans]
    except x509.ExtensionNotFound:
        names = []
    issuer = cert.issuer.get_attributes_for_oid(x509.NameOID.ORGANIZATION_NAME) or \
        cert.issuer.get_attributes_for_oid(x509.NameOID.COMMON_NAME)
    return {"issuer": issuer[0].value if issuer else "?", "sans": names, "tls": version,
            "until": cert.not_valid_after_utc.strftime("%d.%m.%Y")}


def timed(client: httpx.Client, method: str, url: str, **kw) -> tuple[httpx.Response | None, float, str]:
    t0 = time.perf_counter()
    try:
        r = client.request(method, url, **kw)
        return r, (time.perf_counter() - t0) * 1000, ""
    except httpx.HTTPError as exc:
        return None, (time.perf_counter() - t0) * 1000, f"{type(exc).__name__}: {exc}"


def check_ground(c: httpx.Client, ground: str) -> dict:
    section(f"1. Наземна станція — IaaS (Azure VM): {ground}")
    row = {"name": "CC + Redis + Hive Map", "model": "IaaS · Azure VM", "url": ground, "ms": None}
    r, ms, err = timed(c, "GET", f"{ground}/health")
    if r is None or r.status_code != 200:
        bad(f"шлюз ВМ не відповідає ({err or r.status_code})",
            "bash deploy/azure/hm.sh logs ground   (у Cloud Shell) — контейнери ще стартують або ВМ вимкнена")
        return row
    row["ms"] = ms
    ok(f"шлюз Caddy відповідає за {ms:.0f} мс")
    u = urlparse(ground)
    if u.scheme == "https":
        info = cert_info(u.hostname, u.port or 443)
        if info:
            ok(f"HTTPS-сертифікат від {info['issuer']} для {', '.join(info['sans'][:2])}, {info['tls']}, "
               f"дійсний до {info['until']}")
    r, ms, err = timed(c, "GET", f"{ground}/api/v1/client/area")
    if r is not None and r.status_code == 200:
        a = r.json()
        ok(f"Communication Control за шлюзом: робоча зона ({a.get('Latitude')}, {a.get('Longitude')}), {ms:.0f} мс")
    else:
        bad(f"CC не відповідає через шлюз ({err or r.status_code})", "docker compose ps на ВМ: hm-com-control має бути Up")
    r, _, err = timed(c, "GET", f"{ground}/")
    if r is not None and r.status_code == 200 and "<html" in r.text.lower():
        ok(f"Hive Map віддається: відкрийте {ground}/ у браузері")
    else:
        bad("Hive Map не віддається", "docker compose ps на ВМ: hm-map-client має бути Up")
    return row


def check_hive(c: httpx.Client, hive: str) -> tuple[dict, dict | None]:
    section(f"2. HiveMind — PaaS (Render): {hive}")
    row = {"name": "HiveMind", "model": "PaaS · Render", "url": hive, "ms": None}
    r, ms, err = timed(c, "GET", f"{hive}/api/v1/ping", timeout=90)
    if r is None or r.status_code != 200:
        bad(f"HiveMind не відповідає ({err or r.status_code})",
            "відкрийте Render → сервіс hm-hive → Logs; безкоштовний сервіс прокидається до хвилини")
        return row, None
    if ms > 5000:
        note(f"перший запит {ms / 1000:.0f} с — Render будив сервіс після сну")
    r, ms, _ = timed(c, "GET", f"{hive}/api/v1/ping")
    row["ms"] = ms
    ok(f"HiveMind відповідає за {ms:.0f} мс (сервер: {r.headers.get('server', '?')})")
    u = urlparse(hive)
    info = cert_info(u.hostname, u.port or 443) if u.scheme == "https" else None
    if info:
        ok(f"HTTPS платформи: сертифікат від {info['issuer']}, {info['tls']}")
    st = c.get(f"{hive}/api/v1/status").json()
    rt = st.get("runtime", {})
    ok(f"платформа: {rt.get('platform')}, публічна адреса для CC: {rt.get('publicUrl')}")
    if st.get("connected"):
        ok(f"підключений до CC {rt.get('ccUrl')}; телеметрій надіслано: {st.get('telemetrySent', '?')}, "
           f"затримка до CC {st.get('lastCcLatencyMs', '?')} мс")
    else:
        bad("HiveMind не підключений до Communication Control",
            "у Render перевірте HIVE_CC_URL (адреса наземної станції з https://)")
    if rt.get("droneCaFingerprint"):
        note(f"відбиток CA дронів у HiveMind: {rt['droneCaFingerprint']} (має збігатися з render-env у Cloud Shell)")
    if not rt.get("trustsDroneCa"):
        bad("HiveMind не має CA дронів — команди дронам по HTTPS не пройдуть",
            "додайте в Render змінну HIVE_TLS_CA_B64 (bash deploy/azure/hm.sh render-env)")
    return row, st


def check_drones(c: httpx.Client, hive: str, ca: Path | None) -> dict:
    section("3. Рій дронів — CaaS (Azure Container Instances)")
    row = {"name": "Рій дронів (8 шт.)", "model": "CaaS · Azure ACI", "url": "", "ms": None}
    r, _, err = timed(c, "GET", f"{hive}/api/v1/mesh/drones")
    drones = r.json() if r is not None and r.status_code == 200 else []
    if not drones:
        bad("до HiveMind не приєднався жоден дрон",
            "bash deploy/azure/hm.sh logs swarm — чи правильна HIVE_URL і чи дрони бачать HiveMind")
        return row
    groups: dict[str, list[tuple[str, int]]] = {}
    for d in drones:
        ep = d.get("endpoint") or {}
        if ep.get("host"):
            groups.setdefault(ep["host"], []).append((d["droneId"], ep.get("port", 9101)))
    ok(f"приєдналось дронів: {len(drones)} у {len(groups)} контейнерних групах")
    for host, members in sorted(groups.items()):
        note(f"{host}: {', '.join(f'{d}:{p}' for d, p in sorted(members))}")
    row["url"] = f"{len(groups)} групи: " + ", ".join(sorted(h.split('.')[0] for h in groups))
    first_host, first = sorted(groups.items())[0]
    info = cert_info(first_host, first[0][1])
    if info:
        ok(f"TLS {info['tls']}, сертифікат від «{info['issuer']}» (власний CA), SAN: {len(info['sans'])} імен, "
           f"зокрема {info['sans'][0]}")
    else:
        bad(f"порт {first[0][1]} дронів недоступний з інтернету", "перевірте, що контейнерні групи в стані Running")
    verify: bool | ssl.SSLContext = False
    if ca and ca.exists():
        verify = ssl.create_default_context(cafile=str(ca))
    times = []
    with httpx.Client(verify=verify, timeout=8) as dc:
        for host, members in sorted(groups.items()):
            r, ms, err = timed(dc, "GET", f"https://{host}:{members[0][1]}/api/v1/ping")
            if r is not None and r.status_code == 200:
                times.append(ms)
    if times:
        row["ms"] = min(times)
        how = "з перевіркою сертифіката через ca.pem" if verify else "без ca.pem (лише шифрування)"
        ok(f"усі {len(times)} групи відповідають по HTTPS {how}: {min(times):.0f}–{max(times):.0f} мс")
    links = sum(len(d.get("links", [])) for d in drones) // 2
    ok(f"mesh-зв'язків між дронами: ~{links} (і всередині груп, і між групами через інтернет)")
    return row


def check_cc_view(c: httpx.Client, ground: str) -> None:
    section("4. Що бачить Communication Control (точки на Hive Map)")
    r, _, err = timed(c, "GET", f"{ground}/api/v1/client/hive")
    hives = r.json() if r is not None and r.status_code == 200 else []
    main = [h for h in hives if h.get("HiveID") == "HIVE-01"]
    subs = [h for h in hives if str(h.get("HiveID", "")).startswith("HIVE-01.")]
    if main:
        h = main[0]
        ok(f"HIVE-01 → {h.get('HiveSchema')}://{h.get('HiveIP')}:{h.get('HivePort')} (сюди CC шле команди)")
    else:
        bad("CC не знає HIVE-01", "дивіться логи HiveMind у Render: рядок «connected to CC»")
    if subs:
        hosts = sorted({str(h.get('HiveIP')).split('.')[0] for h in subs})
        ok(f"дронів на мапі: {len(subs)}, CC шле їм команди по HTTP на {', '.join(hosts)} (порти від 9201)")
    else:
        bad("дронів на мапі немає", "дрони реєструються на мапі через ~10 с після приєднання до HiveMind")
    stale = [h["HiveID"] for h in hives if h not in main and h not in subs]
    if stale:
        note(f"інші точки в CC: {', '.join(stale)}")


def check_command(c: httpx.Client, hive: str, target: str) -> None:
    section(f"5. Наскрізна команда: ноутбук → Render → Azure ACI → {target}")
    r, ms, err = timed(c, "POST", f"{hive}/api/v1/mesh/drones/{target}/command",
                       json={"commandType": "GetTelemetry"}, timeout=30)
    if r is None or r.status_code != 200:
        bad(f"команда не пройшла ({err or r.status_code})", "python scripts/meshctl.py routes — чи є маршрут до дрона")
        return
    rep = r.json()
    route = " -> ".join(rep["attempts"][-1]["route"]) if rep.get("attempts") else "?"
    if rep.get("delivered"):
        ok(f"GetTelemetry доставлено маршрутом {route} за {rep['totalMs']:.0f} мс усередині mesh "
           f"(повний цикл з ноутбука {ms:.0f} мс)")
    else:
        bad(f"команду не доставлено: {rep.get('attempts', [{}])[-1].get('reason')}")


def summary(rows: list[dict]) -> None:
    section("Підсумок: де що працює")
    print(f"  {'Компонент':<24} {'Модель · хмара':<20} {'RTT з ноутбука':>14}   Адреса")
    for r in rows:
        rtt = f"{r['ms']:.0f} мс" if r["ms"] is not None else "—"
        print(f"  {r['name']:<24} {r['model']:<20} {rtt:>14}   {r['url']}")


def main() -> None:
    env = read_env(ROOT / "deploy" / "azure" / "hm.env")
    region, suffix = env.get("REGION", "polandcentral"), env.get("SUFFIX", "")
    scheme = env.get("GROUND_SCHEME", "https")
    p = argparse.ArgumentParser(description="Перевірка розгортання HiveMind Mesh у хмарах")
    p.add_argument("--ground", default=os.getenv("HM_GROUND") or
                   (f"{scheme}://hm-ground-{suffix}.{region}.cloudapp.azure.com" if suffix else None))
    p.add_argument("--hive", default=os.getenv("HM_HIVE") or env.get("HIVE_URL"))
    p.add_argument("--ca", default=str(ROOT / "deploy" / "out" / "certs" / "ca.pem"))
    p.add_argument("--target", default="K2")
    a = p.parse_args()
    if not (a.ground and a.hive):
        sys.exit("вкажіть --ground і --hive або заповніть deploy/azure/hm.env")
    ground, hive = a.ground.rstrip("/"), a.hive.rstrip("/")

    print(f"{BOLD}Перевірка хмарного розгортання HiveMind Mesh (РГР){RESET}")
    rows = []
    with httpx.Client(timeout=15, follow_redirects=False) as c:
        rows.append(check_ground(c, ground))
        hive_row, status = check_hive(c, hive)
        rows.append(hive_row)
        if status:
            rows.append(check_drones(c, hive, Path(a.ca)))
        check_cc_view(c, ground)
        if status:
            check_command(c, hive, a.target)
    summary(rows)
    print()
    if problems:
        print(f"{RED}{BOLD}Є ПРОБЛЕМИ: {len(problems)}{RESET}")
        for i, pr in enumerate(problems, 1):
            print(f"  {i}. {pr}")
        sys.exit(1)
    print(f"{GREEN}{BOLD}УСЕ ПРАЦЮЄ.{RESET} Hive Map: {ground}/   Mesh View: {hive}/mesh/view")


if __name__ == "__main__":
    main()
