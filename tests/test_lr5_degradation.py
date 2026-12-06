import httpx
import pytest

from hivemind_mesh.domain import CommandType, Drone, DroneType, GeoPoint, LinkState
from hivemind_mesh.mesh.health import Impairment, JamZone, LinkHealth, combine, jam_factor, jam_loss
from hivemind_mesh.mesh.planner import TopologyPlanner

from .harness import run, wait_until
from .test_lr3_delivery import start_chain


def test_link_health_hysteresis():
    h = LinkHealth()
    assert h.classify(0.5) is LinkState.ACTIVE
    assert h.classify(0.29) is LinkState.DEGRADED
    assert h.classify(0.33) is LinkState.DEGRADED
    assert h.classify(0.36) is LinkState.ACTIVE
    assert h.classify(0.04) is LinkState.DOWN
    assert h.classify(0.07) is LinkState.DOWN
    assert h.classify(0.12) is LinkState.DEGRADED
    assert h.classify(0.9, forced_down=True) is LinkState.DOWN
    assert [t[1:3] for t in h.transitions][:2] == [("Active", "Degraded"), ("Degraded", "Active")]


def test_delivery_ewma_reacts_to_losses_and_recovers():
    h = LinkHealth()
    for _ in range(5):
        h.observe(False)
    assert h.delivery < 0.15
    for _ in range(8):
        h.observe(True, 20.0)
    assert h.delivery > 0.95 and h.rtt_ms == 20.0


def test_impairments_combine():
    c = combine([Impairment(0.5, 0.2, 10, "ew"), Impairment(0.4, 0.5, 30, "manual")])
    assert c.quality_factor == pytest.approx(0.2)
    assert c.loss == pytest.approx(0.6)
    assert c.latency_ms == 40 and c.source == "ew+manual"
    assert combine([]).quality_factor == 1.0


def test_jam_zone_attenuation():
    center = GeoPoint(48.7, 38.0)
    z = JamZone("z", center, 1500)
    assert z.factor_at(center) == pytest.approx(0.05)
    assert z.factor_at(center.offset(750, 0)) == pytest.approx(0.05 + 0.95 * 0.25, abs=0.01)
    assert z.factor_at(center.offset(1600, 0)) == 1.0
    assert jam_factor([z, z], center) == pytest.approx(0.0025)
    assert jam_loss(1.0) == 0.0 and jam_loss(0.05) == pytest.approx(0.475)


def test_planner_respects_avoided_and_jammed_links():
    hive = GeoPoint(48.7, 38.0)
    layout = {"R1": ("Relay", 3.0, 0.5), "S2": ("Scout", 5.4, 1.6), "K1": ("Striker", 5.4, -1.6),
              "S3": ("Scout", 8.0, 0.0)}
    drones = [Drone(d, DroneType(t), location=hive.offset(e * 1000, n * 1000)) for d, (t, e, n) in layout.items()]
    base = TopologyPlanner("HIVE-01", hive, drones, 4000, 6500).build("tree")
    assert frozenset(("S2", "S3")) in base.links
    avoided = TopologyPlanner("HIVE-01", hive, drones, 4000, 6500,
                              avoid={frozenset(("R1", "S2")), frozenset(("S2", "S3"))}).build("tree")
    assert frozenset(("K1", "S3")) in avoided.links and frozenset(("S2", "S3")) not in avoided.links
    jammed = TopologyPlanner("HIVE-01", hive, drones, 4000, 6500,
                             factor=lambda a, b: 0.1 if "S2" in (a, b) else 1.0).build("tree")
    assert frozenset(("K1", "S3")) in jammed.links


def pair_state(hive, a, b):
    return hive.degradation.link_state(a, b)


def test_emulated_degradation_is_detected_rerouted_and_restored():
    async def scenario(st):
        hive, drones = await start_chain(st)
        await hive.degradation.tick()
        r = await hive.degradation.emulate("R1", "S2", factor=0.2)
        assert r["applied"]
        assert drones["R1"].impairment("S2").quality_factor == 0.2
        assert drones["S2"].impairment("R1").quality_factor == 0.2
        assert await wait_until(lambda: pair_state(hive, "R1", "S2") is LinkState.DEGRADED, 4)
        assert await wait_until(lambda: hive.routes()["S3"]["nodes"] == ["HIVE-01", "R1", "K1", "S3"], 4)
        await hive.degradation.tick()
        assert any(e["kind"] == "degraded" for e in hive.degradation.events)
        await hive.degradation.restore("R1", "S2")
        assert await wait_until(lambda: pair_state(hive, "R1", "S2") is LinkState.ACTIVE, 6)
        assert not drones["R1"].impairments
    run(scenario)


def test_total_loss_brings_link_down_and_commands_go_around():
    async def scenario(st):
        hive, drones = await start_chain(st)
        await hive.degradation.emulate("S2", "S3", loss=1.0)
        assert await wait_until(lambda: pair_state(hive, "S2", "S3") is LinkState.DOWN, 6)
        assert "S3" in drones["S2"].peers
        rep = await hive.delivery.send("S3", CommandType.GET_TELEMETRY)
        assert rep.delivered and "S2" not in rep.route[1:-1]
    run(scenario)


def test_drone_degradation_endpoint_validates_and_expires():
    async def scenario(st):
        hive, drones = await start_chain(st)
        port = st.drones["R1"][1].port
        base = f"http://127.0.0.1:{port}/api/v1/drone"
        async with httpx.AsyncClient() as c:
            assert (await c.put(f"{base}/links/R1/degradation", json={})).status_code == 400
            assert (await c.put(f"{base}/links/S2/degradation", json={"qualityFactor": 2})).status_code == 422
            ok = await c.put(f"{base}/links/S2/degradation",
                             json={"qualityFactor": 0.5, "latencyMs": 30, "durationS": 0.5, "source": "test"})
            assert ok.status_code == 200 and ok.json()["impairment"]["qualityFactor"] == 0.5
            info = (await c.get(f"{base}/degradation")).json()
            assert any(l["peerId"] == "S2" and l["sources"] for l in info["links"])
        assert await wait_until(lambda: drones["R1"].impairment("S2").quality_factor == 1.0, 3)
        assert "S2" not in drones["R1"].impairments
    run(scenario)


def test_self_healing_rebuilds_tree_around_a_dead_planned_link():
    async def scenario(st):
        hive, drones = await start_chain(st)
        dm = hive.degradation
        dm.heal_delay_s, dm.min_heal_interval_s = 1.0, 1.0
        await hive.topology_manager.rebuild("tree")
        assert frozenset(("S2", "S3")) in hive.topology_manager.plan.links
        await dm.emulate("S2", "S3", loss=1.0)
        assert await wait_until(lambda: dm.heals >= 1, 15)
        plan = hive.topology_manager.plan
        assert frozenset(("S2", "S3")) not in plan.links and frozenset(("K1", "S3")) in plan.links
        assert hive.topology_manager.history[0].reason == "heal"
        assert any(e["kind"] == "healed" for e in dm.events)
        assert await wait_until(lambda: hive.routes()["S3"]["nodes"] == ["HIVE-01", "R1", "K1", "S3"], 6)
    run(scenario)


def test_self_healing_can_be_disabled():
    async def scenario(st):
        hive, drones = await start_chain(st)
        dm = hive.degradation
        dm.heal_delay_s, dm.auto_heal = 1.0, False
        await hive.topology_manager.rebuild("tree")
        await dm.emulate("S2", "S3", loss=1.0)
        assert await wait_until(lambda: pair_state(hive, "S2", "S3") is LinkState.DOWN, 6)
        for _ in range(3):
            await dm.tick()
        assert dm.heals == 0 and hive.topology_manager.plan.version == 1
    run(scenario)


def test_ew_zone_from_communication_control_degrades_links_and_replans():
    async def scenario(st):
        hive, drones = await start_chain(st)
        await hive.topology_manager.rebuild("tree")
        s2 = hive.topology.location_of("S2")
        async with httpx.AsyncClient() as c:
            r = await c.post(f"http://127.0.0.1:{st.cc_port}/api/v1/client/interference",
                             json={"RadiusKM": 1.5, "Location": s2.offset(0, 800).to_cc_dict()})
            zone_id = r.json()["InterferenceId"]
        assert await wait_until(lambda: zone_id in hive.state.interferences, 3)
        dm = hive.degradation
        assert dm.pair_factor("R1", "S2") < 0.5 and dm.pair_factor("R1", "K1") == 1.0
        assert await wait_until(lambda: drones["S2"].impairment("S3").source == "ew", 5)
        tm = hive.topology_manager
        assert await wait_until(lambda: tm.history[0].reason == "ew-zone" and not tm.busy, 15)
        assert frozenset(("K1", "S3")) in tm.plan.links
        async with httpx.AsyncClient() as c:
            await c.delete(f"http://127.0.0.1:{st.cc_port}/api/v1/client/interference/{zone_id}")
        assert await wait_until(lambda: not hive.state.interferences, 3)
        assert await wait_until(lambda: not dm.applied_ew and "ew" not in drones["S2"].impairments.get("S3", {}), 5)
        assert await wait_until(lambda: frozenset(("S2", "S3")) in tm.plan.links and not tm.busy, 15)
    run(scenario)


def test_degradation_api():
    async def scenario(st):
        hive, drones = await start_chain(st)
        base = f"http://127.0.0.1:{st.hive_port}/api/v1/mesh/degradation"
        async with httpx.AsyncClient(timeout=10) as c:
            assert (await c.post(base + "/links", json={"a": "R1", "b": "X9"})).status_code == 404
            r = await c.post(base + "/links", json={"a": "HIVE-01", "b": "R1", "qualityFactor": 0.3})
            assert r.status_code == 200
            assert hive.topology.get_link("HIVE-01", "R1").quality < 0.3
            z = await c.post(base + "/zones", json={"eastKm": 8.0, "northKm": 0.0, "radiusKm": 1.0})
            assert z.status_code == 201
            status = (await c.get(base)).json()
            assert status["zones"][0]["id"] == z.json()["id"] and status["autoHeal"] is True
            assert any(l["manual"] for l in status["links"])
            pol = (await c.put(base + "/policy", json={"autoHeal": False, "healDelayS": 2})).json()
            assert pol == {"autoHeal": False, "healDelayS": 2.0}
            assert (await c.delete(base + "/zones/nope")).status_code == 404
            assert (await c.delete(base + f"/zones/{z.json()['id']}")).status_code == 200
            assert (await c.delete(base + "/links")).json()["restored"] == 1
            events = (await c.get(base + "/events")).json()
            assert {"emulated", "zone", "restored", "policy"} <= {e["kind"] for e in events}
            view = (await c.get(f"http://127.0.0.1:{st.hive_port}/api/v1/mesh/view-data")).json()
            assert "zones" in view and "degradation" in view
    run(scenario)
