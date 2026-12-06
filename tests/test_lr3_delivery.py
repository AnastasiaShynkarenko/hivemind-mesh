import httpx

from hivemind_mesh.domain import CommandType, Drone, DroneType, MeshCommand
from hivemind_mesh.mesh import MeshTopology, RoutePlanner

from .harness import run, wait_until

FAST = dict(movement_tick_s=0.05, speed_mps=2000.0)


async def start_chain(st):
    await st.start_cc()
    hive = await st.start_hive()
    assert await wait_until(lambda: hive.state.connected, 3)
    drones = {
        "R1": await st.start_drone("R1", "Relay", 3.0, 0.5, **FAST),
        "S2": await st.start_drone("S2", "Scout", 5.4, 1.6, **FAST),
        "K1": await st.start_drone("K1", "Striker", 5.4, -1.6, **FAST),
        "S3": await st.start_drone("S3", "Scout", 8.0, 0.0, **FAST),
    }
    assert await wait_until(lambda: hive.routes().get("S3", {}).get("nodes") == ["HIVE-01", "R1", "S2", "S3"], 6)
    links = [("R1", "K1"), ("K1", "S3"), ("S2", "S3"), ("R1", "S2")]
    assert await wait_until(lambda: all(hive.topology.get_link(a, b) for a, b in links), 6)
    return hive, drones


def test_k_shortest_paths_and_fewest_hops():
    t = MeshTopology("H")
    for i in "ABCD":
        t.add_drone(Drone(i, DroneType.SCOUT))
    t.connect("H", "A", 0.9)
    t.connect("A", "C", 0.9)
    t.connect("H", "B", 0.99)
    t.connect("B", "C", 0.5)
    t.connect("C", "D", 0.8)
    t.connect("H", "D", 0.2)
    planner = RoutePlanner(t)
    routes = planner.k_shortest("D", 5)
    assert [r.nodes for r in routes] == [("H", "A", "C", "D"), ("H", "B", "C", "D"), ("H", "D")]
    assert [round(r.quality, 3) for r in routes] == [0.648, 0.396, 0.2]
    assert planner.fewest_hops("D").nodes == ("H", "D")


def test_envelope_advances_and_keeps_metadata():
    cmd = MeshCommand("C", CommandType.MOVE, {"Latitude": 1, "Longitude": 2}, ["H", "A", "C"], hop_index=1,
                      origin="map", hop_timeout_s=1.5)
    copy = MeshCommand.from_dict(cmd.to_dict())
    nxt = copy.advance()
    assert nxt.current_node == "C" and nxt.at_destination and nxt.ttl == cmd.ttl - 1
    assert nxt.command_id == cmd.command_id and nxt.origin == "map" and nxt.hop_timeout_s == 1.5
    assert cmd.remaining_hops == 1


def test_command_reaches_far_drone_over_best_multi_hop_route():
    async def scenario(st):
        hive, _ = await start_chain(st)
        options = hive.route_options("S3")
        assert options["best"]["nodes"] == ["HIVE-01", "R1", "S2", "S3"]
        assert options["fewestHops"]["nodes"] == ["HIVE-01", "S2", "S3"]
        assert options["best"]["quality"] > options["fewestHops"]["quality"]

        async with httpx.AsyncClient() as c:
            r = await c.post(f"http://127.0.0.1:{st.hive_port}/api/v1/mesh/drones/S3/command",
                             json={"commandType": "GetTelemetry"})
        rep = r.json()
        assert rep["delivered"] and rep["route"] == ["HIVE-01", "R1", "S2", "S3"]
        assert [h["node"] for h in rep["trace"]] == rep["route"]
        assert [h["action"] for h in rep["trace"]] == ["sent", "forwarded", "forwarded", "executed"]
        assert rep["result"]["droneId"] == "S3" and len(rep["attempts"]) == 1
    run(scenario)


def test_move_over_mesh_moves_only_the_target_and_follow_returns_it():
    async def scenario(st):
        hive, drones = await start_chain(st)
        s3, s2 = drones["S3"], drones["S2"]
        dest = s3.location.offset(600, 300)
        rep = await hive.delivery.send("S3", CommandType.MOVE, dest.to_cc_dict())
        assert rep.delivered and s3.mode == "autonomous"
        assert await wait_until(lambda: s3.state.value == "Stop" and s3.location.distance_to(dest) < 1, 3)
        assert s2.mode == "formation"

        rep = await hive.delivery.send("S3", CommandType.FOLLOW_HIVE)
        assert rep.delivered
        assert await wait_until(lambda: s3.mode == "formation", 3)
        east, north = hive.state.location.offset_to(s3.location)
        assert abs(east - 8000) < 5 and abs(north) < 5
    run(scenario)


def test_nack_from_relay_triggers_reroute_around_failed_link():
    async def scenario(st):
        hive, drones = await start_chain(st)
        drones["S2"].set_fault("S3", True)
        rep = await hive.delivery.send("S3", CommandType.GET_TELEMETRY)
        assert rep.delivered and len(rep.attempts) == 2
        assert rep.attempts[0].failed_link == ("S2", "S3")
        assert rep.route == ["HIVE-01", "R1", "K1", "S3"]
        assert ("S2", "S3") in hive.delivery.suspect_links()
        assert drones["S2"].nacks == 1
    run(scenario)


def test_unreachable_drone_is_reported_without_delivery():
    async def scenario(st):
        await st.start_cc()
        hive = await st.start_hive()
        await st.start_drone("S9", "Scout", 20.0, 0.0)
        assert await wait_until(lambda: "S9" in hive.topology.drones, 3)
        rep = await hive.delivery.send("S9", CommandType.STOP)
        assert not rep.delivered and "no route" in rep.reason and rep.attempts == []
    run(scenario)


def test_duplicate_envelope_is_executed_once_and_misroute_is_rejected():
    async def scenario(st):
        await st.start_cc()
        await st.start_hive()
        d = await st.start_drone("R1", "Relay", 3.0, 0.5)
        assert await wait_until(lambda: d.joined, 3)
        url = f"http://127.0.0.1:{st.drones['R1'][1].port}/api/v1/mesh/relay"
        env = MeshCommand("R1", CommandType.STOP, route=["HIVE-01", "R1"], hop_index=1).to_dict()
        async with httpx.AsyncClient() as c:
            first = (await c.post(url, json=env)).json()
            second = (await c.post(url, json=env)).json()
            wrong = await c.post(url, json={**env, "route": ["HIVE-01", "S1"]})
            bad = await c.post(url, json={**env, "commandType": "SetInterference"})
        assert first["trace"][0]["action"] == "executed" and second["trace"][0]["action"] == "duplicate"
        assert len(d.executed) == 1
        assert wrong.status_code == 409
        assert bad.status_code == 422
    run(scenario)


def test_map_broadcast_moves_hive_but_drones_keep_formation():
    async def scenario(st):
        hive, drones = await start_chain(st)
        s2 = drones["S2"]
        dest = hive.state.location.offset(700, 0)
        async with httpx.AsyncClient() as c:
            for point in ("HIVE-01", "S2"):
                port = st.hive_port if point == "HIVE-01" else st.drones["S2"][1].port
                await c.post(f"http://127.0.0.1:{port}/api/v1/command",
                             json={"commandType": "Move", "Destination": dest.to_cc_dict()})
        assert await wait_until(lambda: hive.state.state.value == "Stop" and
                                hive.state.location.distance_to(dest) < 1, 5)
        assert s2.mode == "formation"
        east, _ = hive.state.location.offset_to(s2.location)
        assert await wait_until(lambda: abs(hive.state.location.offset_to(s2.location)[0] - 5400) < 5, 3)
        assert not [r for r in hive.delivery.recent(50) if r["target"] == "S2"]
    run(scenario)


def test_cc_command_with_target_drone_id_is_delivered_over_mesh():
    async def scenario(st):
        hive, drones = await start_chain(st)
        async with httpx.AsyncClient() as c:
            r = await c.post(f"http://127.0.0.1:{st.hive_port}/api/v1/command",
                             json={"commandType": "Stop", "targetDroneId": "K1"})
            unknown = await c.post(f"http://127.0.0.1:{st.hive_port}/api/v1/mesh/drones/X9/command",
                                   json={"commandType": "Stop"})
            unsupported = await c.post(f"http://127.0.0.1:{st.hive_port}/api/v1/mesh/drones/K1/command",
                                       json={"commandType": "SetInterference",
                                             "Interference": {"Id": "z", "RadiusKM": 1,
                                                              "Location": {"Latitude": 1, "Longitude": 1}}})
            polled = (await c.post(f"http://127.0.0.1:{st.hive_port}/api/v1/mesh/poll")).json()
        assert r.json()["delivered"] and r.json()["origin"] == "cc"
        assert drones["K1"].mode == "autonomous"
        assert unknown.status_code == 404 and unsupported.status_code == 400
        assert {row["droneId"] for row in polled} == {"R1", "S2", "K1", "S3"}
        assert all(row["delivered"] for row in polled)
    run(scenario)


def test_drone_that_lost_all_links_returns_to_formation():
    async def scenario(st):
        await st.start_cc()
        hive = await st.start_hive()
        assert await wait_until(lambda: hive.state.connected, 3)
        d = await st.start_drone("S2", "Scout", 2.0, 0.0, link_loss_failsafe_s=0.3, **FAST)
        assert await wait_until(lambda: d.joined and d.hive_link is not None, 3)
        rep = await hive.delivery.send("S2", CommandType.MOVE, d.location.offset(9000, 0).to_cc_dict())
        assert rep.delivered
        assert await wait_until(lambda: d.mode == "returning", 5)
        assert await wait_until(lambda: d.mode == "formation", 5)
        east, _ = hive.state.location.offset_to(d.location)
        assert abs(east - 2000) < 5
    run(scenario)
