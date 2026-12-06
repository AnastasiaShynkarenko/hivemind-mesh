from __future__ import annotations

import argparse
import json
import math
import os
import ssl
import time
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASE = os.getenv("HM_HIVE", "http://127.0.0.1:5149")
COMMANDS = {"telemetry": "GetTelemetry", "stop": "Stop", "follow": "FollowHive", "move": "Move"}

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass


def call(method: str, url: str, body: dict | None = None, timeout: float = 20.0):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json"})
    ctx = None
    if url.startswith("https"):
        ctx = ssl.create_default_context()
        if (ROOT / "certs" / "ca.pem").exists():
            ctx.load_verify_locations(cafile=str(ROOT / "certs" / "ca.pem"))
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            return json.loads(resp.read() or b"null")
    except urllib.error.HTTPError as exc:
        detail = json.loads(exc.read() or b"{}").get("detail", exc.reason)
        sys.exit(f"HTTP {exc.code}: {detail}")
    except urllib.error.URLError as exc:
        sys.exit(f"немає з'єднання з {url}: {exc.reason}. Рій запущений? (python scripts/run_swarm.py)")


def hive(method: str, path: str, body: dict | None = None):
    return call(method, BASE + path, body)


def fmt_route(r: dict) -> str:
    return f"{' -> '.join(r['nodes']):<34} hops={r['hops']}  P={r['quality']:.3f}  ~{r['latencyMs']:.0f} ms"


def print_report(rep: dict) -> None:
    status = "ДОСТАВЛЕНО" if rep["delivered"] else "НЕ ДОСТАВЛЕНО"
    print(f"cmd {rep['commandId'][:8]}  {rep['commandType']} -> {rep['target']}   {status} "
          f"за {rep['totalMs']:.1f} ms, спроб: {len(rep['attempts'])}")
    for a in rep["attempts"]:
        outcome = "OK" if a["delivered"] else f"NACK: {' -> '.join(a['failedLink'] or [])} ({a['reason']})"
        print(f"  спроба {a['attempt']}: {' -> '.join(a['route']):<34} P={a['routeQuality']:.3f}  {outcome}")
    if rep["trace"]:
        print("  шлях команди і відповіді:")
        for h in rep["trace"]:
            nxt = f"-> {h['next']}" if h.get("next") else ""
            print(f"    {h['node']:<8} {h['action']:<10} {nxt:<10} {h['ms']:>8.1f} ms")
    res = rep.get("result") or {}
    if res:
        loc = res.get("location") or {}
        print(f"  відповідь {res.get('droneId')}: стан {res.get('state')}, режим {res.get('mode')}, "
              f"({loc.get('Latitude', 0):.5f}, {loc.get('Longitude', 0):.5f})")
    if rep.get("reason"):
        print(f"  причина: {rep['reason']}")


def print_metrics(title: str, m: dict) -> None:
    print(f"  {title:<12} зв'язків {m['links']:>2}  покриття {m['coverage'] * 100:>4.0f}%  "
          f"недосяжні {','.join(m['unreachable']) or '-':<8} мостів {m['bridges']:>2}  "
          f"хопів сер. {m['avgHops']:.2f} / макс {m['maxHops']}  P сер. {m['avgRouteQuality']:.3f}  "
          f"P мін {m['minRouteQuality']:.3f}")


def topology_body(args: list[str]) -> dict:
    body: dict = {"kind": args[0]}
    rest = args[1:]
    if body["kind"] == "custom":
        body["links"] = [pair.split(":", 1) for pair in rest]
    elif rest:
        body["hubs"] = [h.strip() for h in ",".join(rest).split(",") if h.strip()]
    return body


def print_rebuild(r: dict) -> None:
    hubs = f", хаби {', '.join(r['hubs'])}" if r["hubs"] else ""
    print(f"топологія v{r['version']}: {r['kind']}{hubs} — {'план досягнуто' if r['converged'] else 'ще синхронізується'}"
          f" за {r['totalMs'] / 1000:.1f} с")
    for ph in r["phases"]:
        tail = f"; решта синхронізується зі звітів: {', '.join(ph['failed'])}" if ph["failed"] else ""
        print(f"  фаза {ph['phase']:<6} доставлено {len(ph['delivered'])}/{ph['targets']} за {ph['elapsedMs']:.0f} мс{tail}")
    print_metrics("було", r["before"])
    print_metrics("план", r["expected"])
    print_metrics("стало", r["after"])


def drone_list() -> dict[str, dict]:
    return {d["droneId"]: d for d in hive("GET", "/api/v1/mesh/drones")}


def main() -> None:
    global BASE
    p = argparse.ArgumentParser(description="HiveMind Mesh control")
    p.add_argument("action", choices=["status", "drones", "connectivity", "routes", "topology", "route", "send",
                                      "shift", "poll", "deliveries", "fault", "move", "stop",
                                      "rebuild", "preview", "compare", "plan", "history",
                                      "health", "degrade", "cut", "restore", "events", "jam", "unjam", "heal",
                                      "watch"])
    p.add_argument("args", nargs="*")
    p.add_argument("--hive", default=BASE)
    a = p.parse_args()
    BASE = a.hive.rstrip("/")
    act, args = a.action, a.args

    if act == "drones":
        for d in hive("GET", "/api/v1/mesh/drones"):
            links = ", ".join(f"{l['peerId']}:{l['quality']:.2f}({l['state'][0]})" for l in d["links"])
            print(f"{d['droneId']:<4} {d['droneType']:<8} {d['state']:<5} last report {d['secondsSinceReport']:>5}s"
                  f"  links: {links}")
    elif act == "routes":
        for target, r in sorted(hive("GET", "/api/v1/mesh/routes").items()):
            print(f"{target:<4} {fmt_route(r)}")
    elif act == "route":
        opt = hive("GET", f"/api/v1/mesh/routes/{args[0]}")
        if not opt["reachable"]:
            print(f"{args[0]}: маршруту немає ({opt['reason']})")
            return
        print(f"найкращий (макс. якість): {fmt_route(opt['best'])}")
        print(f"найменше хопів:           {fmt_route(opt['fewestHops'])}")
        print("альтернативи (Yen, k=3):")
        for i, r in enumerate(opt["alternatives"], 1):
            print(f"  {i}. {fmt_route(r)}")
        if opt["suspectLinks"]:
            print(f"тимчасово виключені зв'язки: {opt['suspectLinks']}")
    elif act == "send":
        target, kind = args[0], COMMANDS[args[1].lower()]
        body: dict = {"commandType": kind}
        if kind == "Move":
            body["Destination"] = {"Latitude": float(args[2]), "Longitude": float(args[3])}
        print_report(hive("POST", f"/api/v1/mesh/drones/{target}/command", body))
    elif act == "shift":
        target, east_km, north_km = args[0], float(args[1]), float(args[2])
        loc = drone_list()[target]["location"]
        lat = loc["Lat"] + north_km * 1000 / 111_200.0
        lon = loc["Long"] + east_km * 1000 / (111_320.0 * math.cos(math.radians(loc["Lat"])))
        print_report(hive("POST", f"/api/v1/mesh/drones/{target}/command",
                          {"commandType": "Move", "Destination": {"Latitude": lat, "Longitude": lon}}))
    elif act == "poll":
        for row in hive("POST", "/api/v1/mesh/poll"):
            ok = "OK " if row["delivered"] else "ERR"
            print(f"{ok} {row['droneId']:<4} {' -> '.join(row['route']):<34} hops={row['hops']} "
                  f"спроб={row['attempts']} {row['totalMs']:>7.1f} ms  {row['state'] or ''} {row['mode'] or ''}"
                  f"{'  ' + row['reason'] if row['reason'] else ''}")
    elif act == "deliveries":
        for rep in reversed(hive("GET", "/api/v1/mesh/deliveries?limit=10")):
            print(f"{rep['createdAt'][11:19]}  {rep['commandType']:<12} -> {rep['target']:<4} "
                  f"{'OK ' if rep['delivered'] else 'ERR'} {' -> '.join(rep['route']):<34} "
                  f"спроб={len(rep['attempts'])} {rep['totalMs']:>7.1f} ms  [{rep['origin']}]")
    elif act == "fault":
        drone, peer = args[0], args[1]
        enabled = (args[2].lower() if len(args) > 2 else "on") == "on"
        ep = drone_list()[drone]["endpoint"]
        url = f"{ep['scheme']}://127.0.0.1:{ep['port']}/api/v1/drone/faults"
        res = call("POST", url, {"peerId": peer, "enabled": enabled})
        print(f"{drone}: заблоковані зв'язки {res['blockedPeers'] or 'немає'}")
    elif act == "rebuild":
        print_rebuild(call("POST", BASE + "/api/v1/mesh/topology/rebuild", topology_body(args), timeout=60))
    elif act == "preview":
        r = hive("POST", "/api/v1/mesh/topology/preview", topology_body(args))
        print(f"план {r['kind']}{' (хаби ' + ', '.join(r['hubs']) + ')' if r['hubs'] else ''}: {r['linkCount']} зв'язків")
        for a_, b_, q in r["links"]:
            print(f"  {a_:<8} - {b_:<8} q={q:.2f}")
        print_metrics("очікуємо", r["expected"])
    elif act == "compare":
        for kind in ("mesh", "star", "double-star", "tree"):
            r = hive("POST", "/api/v1/mesh/topology/preview", {"kind": kind})
            print_metrics(kind, r["expected"])
    elif act == "plan":
        st = hive("GET", "/api/v1/mesh/topology/status")
        plan = st["plan"]
        print(f"версія {st['version']}, план {plan['kind']}, керована: {plan.get('managed')}, "
              f"рій {'відповідає плану' if st['converged'] else 'синхронізується'}")
        for a_, b_, q in plan.get("links", []):
            print(f"  {a_:<8} - {b_:<8} q={q:.2f}")
        print_metrics("зараз", st["live"])
    elif act == "history":
        for r in reversed(hive("GET", "/api/v1/mesh/topology/history")):
            print(f"{r['createdAt'][11:19]}  v{r['version']:<3} {r['kind']:<12} {r['before']['links']:>2} -> "
                  f"{r['after']['links']:>2} зв'язків, покриття {r['after']['coverage'] * 100:.0f}%, "
                  f"{r['totalMs'] / 1000:.1f} с, {'OK' if r['converged'] else 'не зійшлось'}")
    elif act == "health":
        d = hive("GET", "/api/v1/mesh/degradation")
        c = d["counts"]
        print(f"зв'язків: Active {c['Active']}, Degraded {c['Degraded']}, Down {c['Down']};  "
              f"недосяжні: {', '.join(d['unreachable']) or 'немає'};  самовідновлення: "
              f"{'увімк.' if d['autoHeal'] else 'вимк.'}, перебудов: {d['heals']}")
        for z in d["zones"]:
            print(f"  зона РЕБ {z['id'][:8]}: r={z['radiusKm']} км, центр {z.get('xy')} км від HiveMind")
        for r in d["links"]:
            extra = []
            if r["ewFactor"] < 0.98:
                extra.append(f"РЕБ x{r['ewFactor']:.2f}")
            if r["manual"]:
                m = r["manual"]
                extra.append(f"емуляція x{m['qualityFactor']:.2f}, втрати {m['lossRate'] * 100:.0f}%")
            if r["avoided"]:
                extra.append("обходиться")
            if not r["planned"]:
                extra.append("поза планом")
            print(f"  {r['a']:<8} - {r['b']:<8} {r['state'] or '?':<9} q={r['quality']:.3f}  {'; '.join(extra)}")
    elif act in ("degrade", "cut"):
        a_, b_ = args[0], args[1]
        body = {"a": a_, "b": b_}
        if act == "cut":
            body["lossRate"] = 1.0
        else:
            nums = [float(x) for x in args[2:]]
            body["qualityFactor"] = nums[0] if nums else 0.25
            if len(nums) > 1:
                body["lossRate"] = nums[1]
            if len(nums) > 2:
                body["latencyMs"] = nums[2]
            if len(nums) > 3:
                body["durationS"] = nums[3]
        r = hive("POST", "/api/v1/mesh/degradation/links", body)
        print(f"{a_} - {b_}: якість x{r['qualityFactor']:.2f}, втрати {r['lossRate'] * 100:.0f}%, "
              f"+{r['latencyMs']:.0f} мс — {'застосовано на обох дронах' if r['applied'] else 'НЕ застосовано'}")
    elif act == "restore":
        if args and args[0] == "all":
            print(f"відновлено емульованих зв'язків: {hive('DELETE', '/api/v1/mesh/degradation/links')['restored']}")
        else:
            hive("DELETE", f"/api/v1/mesh/degradation/links/{args[0]}/{args[1]}")
            print(f"{args[0]} - {args[1]}: емуляцію знято")
    elif act == "events":
        for e in reversed(hive("GET", "/api/v1/mesh/degradation/events?limit=" + (args[0] if args else "15"))):
            print(f"{e['time'][11:19]}  {e['kind']:<10} {e['text']}")
    elif act == "jam":
        east, north, radius = (float(x) for x in args[:3])
        r = call("POST", BASE + "/api/v1/mesh/degradation/zones",
                 {"eastKm": east, "northKm": north, "radiusKm": radius})
        print(f"локальна зона РЕБ {r['id']}: r={radius} км, ({east}, {north}) км від HiveMind")
    elif act == "unjam":
        zones = [z for z in hive("GET", "/api/v1/mesh/degradation")["zones"] if z["local"]]
        for z in zones:
            if not args or args[0] in ("all", z["id"]):
                hive("DELETE", f"/api/v1/mesh/degradation/zones/{z['id']}")
                print(f"зону {z['id']} прибрано")
    elif act == "heal":
        r = call("PUT", BASE + "/api/v1/mesh/degradation/policy", {"autoHeal": (args[0] if args else "on") == "on"})
        print(f"самовідновлення: {'увімкнено' if r['autoHeal'] else 'вимкнено'}, затримка {r['healDelayS']} с")
    elif act == "watch":
        a_, b_ = args[0], args[1]
        seconds = int(args[2]) if len(args) > 2 else 20
        t0 = time.time()
        for _ in range(seconds):
            row = next((r for r in hive("GET", "/api/v1/mesh/degradation")["links"]
                        if {r["a"], r["b"]} == {a_, b_}), None)
            state = f"{row['state']:<9} q={row['quality']:.3f}" if row else "немає зв'язку"
            print(f"  +{time.time() - t0:4.1f} с  {a_} - {b_}: {state}")
            time.sleep(1)
    elif act == "move":
        out = hive("POST", "/api/v1/command", {"commandType": "Move",
                                               "Destination": {"Latitude": float(args[0]),
                                                               "Longitude": float(args[1])}})
        print(json.dumps(out, indent=2, ensure_ascii=False))
    elif act == "stop":
        print(json.dumps(hive("POST", "/api/v1/command", {"commandType": "Stop"}), indent=2, ensure_ascii=False))
    else:
        path = {"status": "/api/v1/status", "connectivity": "/api/v1/mesh/connectivity",
                "topology": "/api/v1/mesh/topology"}[act]
        print(json.dumps(hive("GET", path), indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
