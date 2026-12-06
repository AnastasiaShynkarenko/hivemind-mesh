import asyncio

import httpx

from hivemind_mesh.cc import HiveCommand
from hivemind_mesh.domain import HiveState, LinkState

from .harness import run, wait_until


def test_hm1_hm2_connect_with_retry_and_initial_state():
    async def scenario(st):
        hive = await st.start_hive()
        assert await wait_until(lambda: hive.state.connect_attempts >= 3, 3)
        assert not hive.state.connected
        await st.start_cc()
        assert await wait_until(lambda: hive.state.connected, 3)
        assert hive.state.area.speed == 5
        assert hive.state.location is not None and hive.state.state is HiveState.STOP
    run(scenario)


def test_hm3_telemetry_reaches_cc_in_real_format():
    async def scenario(st):
        cc = await st.start_cc()
        await st.start_hive()
        hives = cc.app.state.hives
        assert await wait_until(lambda: (hives.get("HIVE-01") or {}).get("Telemetry"), 3)
        tel = hives["HIVE-01"]["Telemetry"]
        assert set(tel) >= {"HiveID", "Location", "Speed", "Height", "State"}
        assert tel["State"] == 1 and "Latitude" in tel["Location"]
    run(scenario)


def test_hm4_hm5_hm6_move_from_cc_then_arrive_and_stop():
    async def scenario(st):
        cc = await st.start_cc()
        hive = await st.start_hive()
        assert await wait_until(lambda: hive.state.connected, 3)
        dest = hive.state.location.offset(800, 300)
        async with httpx.AsyncClient() as c:
            r = await c.patch(f"http://127.0.0.1:{st.cc_port}/api/v1/client/hive",
                              json={"Hives": ["HIVE-01"], "Destination": dest.to_cc_dict()})
            assert r.status_code == 200
        assert await wait_until(lambda: hive.state.state is HiveState.MOVE, 3)
        assert await wait_until(lambda: hive.state.state is HiveState.STOP, 5)
        assert hive.state.location.distance_to(dest) < 1.0
    run(scenario)


def test_hm6_hm7_stop_and_get_telemetry_commands():
    async def scenario(st):
        await st.start_cc()
        hive = await st.start_hive(speed_factor=1)
        assert await wait_until(lambda: hive.state.connected, 3)
        base = f"http://127.0.0.1:{st.hive_port}/api/v1/command"
        async with httpx.AsyncClient() as c:
            dest = hive.state.location.offset(5000, 0)
            await c.post(base, json={"commandType": "Move", "Destination": dest.to_cc_dict()})
            assert hive.state.state is HiveState.MOVE
            r = await c.post(base, json={"commandType": "Stop", "StopImmediately": True})
            assert r.json()["state"] == "Stop" and hive.state.destination is None
            sent = hive.state.telemetry_sent
            r = await c.post(base, json={"commandType": "GetTelemetry"})
            assert r.status_code == 200 and r.json()["hiveID"] == "HIVE-01"
            assert hive.state.telemetry_sent == sent + 1
            r = await c.post(base, json={"commandType": "Teleport"})
            assert r.status_code == 400
    run(scenario)


def test_ew_zone_commands_update_state():
    async def scenario(st):
        await st.start_cc()
        hive = await st.start_hive()
        assert await wait_until(lambda: hive.state.connected, 3)
        loc = hive.state.location
        async with httpx.AsyncClient() as c:
            r = await c.post(f"http://127.0.0.1:{st.cc_port}/api/v1/client/interference",
                             json={"RadiusKM": 1.0, "Location": loc.to_cc_dict()})
            zone_id = r.json()["InterferenceId"]
            assert await wait_until(lambda: zone_id in hive.state.interferences, 3)
            assert hive.state.in_interference() == [zone_id]
            await c.delete(f"http://127.0.0.1:{st.cc_port}/api/v1/client/interference/{zone_id}")
            assert await wait_until(lambda: not hive.state.interferences, 3)
    run(scenario)


def test_hm8_ping_endpoint():
    async def scenario(st):
        await st.start_hive()
        async with httpx.AsyncClient() as c:
            r = await c.get(f"http://127.0.0.1:{st.hive_port}/api/v1/ping")
            assert r.json()["status"] == "OK" and r.json()["ID"] == "HIVE-01"
    run(scenario)


def test_hm9_cc_loss_error_state_and_reconnect():
    async def scenario(st):
        cc = await st.start_cc()
        hive = await st.start_hive()
        assert await wait_until(lambda: hive.state.connected, 3)
        await cc.stop()
        assert await wait_until(lambda: hive.state.state is HiveState.ERROR, 5)
        assert not hive.state.connected
        await st.start_cc()
        assert await wait_until(lambda: hive.state.connected, 5)
        assert hive.state.state is HiveState.STOP
    run(scenario)


def test_hive_reregisters_when_cc_forgets_it():
    async def scenario(st):
        cc = await st.start_cc()
        hive = await st.start_hive()
        assert await wait_until(lambda: hive.state.connected, 3)
        attempts = hive.state.connect_attempts
        cc.app.state.hives.clear()
        assert await wait_until(lambda: hive.state.connect_attempts > attempts and
                                "HIVE-01" in cc.app.state.hives, 3)
    run(scenario)


def test_drone_join_peer_handshake_and_report():
    async def scenario(st):
        await st.start_cc()
        hive = await st.start_hive()
        assert await wait_until(lambda: hive.state.connected, 3)
        r1 = await st.start_drone("R1", "Relay", 3.0, 0.5)
        s2 = await st.start_drone("S2", "Scout", 5.4, 1.6)
        assert await wait_until(lambda: r1.joined and s2.joined, 3)
        assert await wait_until(lambda: "R1" in s2.peers and "S2" in r1.peers, 3)
        assert await wait_until(lambda: hive.topology.get_link("R1", "S2") is not None and
                                hive.topology.get_link("S2", "R1") is not None, 3)
        assert hive.topology.get_link("HIVE-01", "R1").state is LinkState.ACTIVE
        route = hive.routes()["S2"]
        assert route["nodes"] == ["HIVE-01", "R1", "S2"]
    run(scenario)


def test_drone_follows_hive_in_formation():
    async def scenario(st):
        await st.start_cc()
        hive = await st.start_hive()
        assert await wait_until(lambda: hive.state.connected, 3)
        d = await st.start_drone("S1", "Scout", 1.2, -1.6)
        assert await wait_until(lambda: d.joined and d.location is not None, 3)
        before = d.location
        await hive.handle_command(HiveCommand(kind="Move", destination=hive.state.location.offset(600, 0)))
        assert await wait_until(lambda: hive.state.state is HiveState.STOP, 5)

        def in_formation() -> bool:
            east, north = hive.state.location.offset_to(d.location)
            return abs(east - 1200) < 5 and abs(north + 1600) < 5
        assert await wait_until(in_formation, 5)
        assert d.location.distance_to(before) > 590
    run(scenario)


def test_lost_drone_link_down_and_removed_by_watchdog():
    async def scenario(st):
        await st.start_cc()
        hive = await st.start_hive()
        r1 = await st.start_drone("R1", "Relay", 3.0, 0.5)
        await st.start_drone("S1", "Scout", 1.2, -1.6)
        assert await wait_until(lambda: "S1" in r1.peers, 3)
        await st.stop_drone("S1")
        assert await wait_until(lambda: "S1" not in r1.peers or
                                r1.peers["S1"].link.state is LinkState.DOWN, 8)
        assert await wait_until(lambda: "S1" not in hive.topology.drones, 8)
        assert hive.connectivity()["totalDrones"] == 1
    run(scenario)


def test_drone_rejoins_after_hive_restart():
    async def scenario(st):
        await st.start_cc()
        await st.start_hive()
        d = await st.start_drone("K1", "Striker", 5.2, -1.2)
        assert await wait_until(lambda: d.joined, 3)
        attempts = d.join_attempts
        await st.stop_hive()
        hive2 = await st.start_hive()
        assert await wait_until(lambda: "K1" in hive2.topology.drones and d.join_attempts > attempts, 5)
    run(scenario)


def test_drone_ignores_cc_commands_and_rejects_self_link():
    async def scenario(st):
        await st.start_hive()
        d = await st.start_drone("S3", "Scout", 0, 0)
        port = st.drones["S3"][1].port
        async with httpx.AsyncClient() as c:
            r = await c.post(f"http://127.0.0.1:{port}/api/v1/command", json={"commandType": "Move"})
            assert r.json()["ignored"] is True
            r = await c.post(f"http://127.0.0.1:{port}/api/v1/drone/links",
                             json={"peerId": "S3", "host": "127.0.0.1", "port": port})
            assert r.status_code == 400
        assert d.peers == {} and d.mode == "formation"
    run(scenario)
