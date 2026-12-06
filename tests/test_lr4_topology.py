import httpx
import pytest

from hivemind_mesh.domain import Drone, DroneType, GeoPoint
from hivemind_mesh.mesh.planner import PlanError, TopologyPlanner, topology_metrics

from .harness import run, wait_until
from .test_lr3_delivery import start_chain

HIVE = GeoPoint(48.70, 38.00)
LAYOUT = {"R1": ("Relay", 3.0, 0.5), "S2": ("Scout", 5.4, 1.6), "K1": ("Striker", 5.4, -1.6),
          "S3": ("Scout", 8.0, 0.0)}


def planner() -> TopologyPlanner:
    drones = [Drone(d, DroneType(t), location=HIVE.offset(e * 1000, n * 1000)) for d, (t, e, n) in LAYOUT.items()]
    return TopologyPlanner("HIVE-01", HIVE, drones, 4_000.0, 6_500.0)


def pairs(plan) -> set[frozenset]:
    return set(plan.links)


def test_mesh_plan_contains_every_feasible_link():
    p = planner()
    plan = p.build("mesh")
    assert not plan.managed
    assert frozenset(("HIVE-01", "S3")) not in plan.links
    assert len(plan.links) == 8
    assert topology_metrics(p.as_topology(plan))["coverage"] == 1.0


def test_star_leaves_drones_beyond_hive_range_unreachable():
    p = planner()
    plan = p.build("star")
    assert plan.hubs == ["HIVE-01"]
    assert pairs(plan) == {frozenset(("HIVE-01", d)) for d in ("R1", "S2", "K1")}
    m = topology_metrics(p.as_topology(plan))
    assert m["unreachable"] == ["S3"] and m["coverage"] == 0.75 and m["maxHops"] == 1


def test_tree_is_shortest_path_tree_of_best_routes():
    p = planner()
    plan = p.build("tree")
    assert len(plan.links) == len(LAYOUT)
    mesh_routes = topology_metrics(p.as_topology(p.build("mesh")))
    tree_routes = topology_metrics(p.as_topology(plan))
    assert tree_routes["coverage"] == 1.0
    assert tree_routes["avgRouteQuality"] == mesh_routes["avgRouteQuality"]
    assert tree_routes["bridges"] == len(LAYOUT)


def test_double_star_attaches_leaves_to_nearest_hub():
    p = planner()
    plan = p.build("double-star", hubs=["R1", "S2"])
    assert {frozenset(("HIVE-01", "R1")), frozenset(("HIVE-01", "S2")), frozenset(("R1", "S2")),
            frozenset(("S2", "S3"))} <= pairs(plan)
    assert topology_metrics(p.as_topology(plan))["coverage"] == 1.0
    assert p.build("double-star").hubs == ["R1"]


def test_bad_plans_are_rejected():
    p = planner()
    with pytest.raises(PlanError):
        p.build("ring")
    with pytest.raises(PlanError):
        p.build("double-star", hubs=["X9"])
    with pytest.raises(PlanError, match="out of radio range"):
        p.build("custom", links=[["HIVE-01", "S3"]])
    plan = p.build("custom", links=[["HIVE-01", "R1"], ["R1", "S2"]])
    assert topology_metrics(p.as_topology(plan))["unreachable"] == ["K1", "S3"]


def live(hive) -> set[frozenset]:
    return hive.topology_manager._live_links()


def test_rebuild_to_tree_converges_and_drones_keep_only_planned_links():
    async def scenario(st):
        hive, drones = await start_chain(st)
        report = await hive.topology_manager.rebuild("tree")
        plan = hive.topology_manager.plan
        assert report.converged and [p.phase for p in report.phases] == ["add", "prune"]
        assert all(not p.failed for p in report.phases)
        assert live(hive) == set(plan.links)
        assert report.after["links"] == len(LAYOUT) and report.after["coverage"] == 1.0
        for d_id, drone in drones.items():
            assert set(drone.peers) == plan.drone_peers(d_id)
            assert drone.topology_version == report.version
        assert hive.routes()["S3"]["nodes"] == ["HIVE-01", "R1", "S2", "S3"]
    run(scenario)


def test_star_isolates_far_drone_and_mesh_brings_it_back_from_its_reports():
    async def scenario(st):
        hive, drones = await start_chain(st)
        star = await hive.topology_manager.rebuild("star")
        assert star.converged and star.after["unreachable"] == ["S3"]
        assert drones["S3"].peers == {}
        mesh = await hive.topology_manager.rebuild("mesh")
        assert "S3" in mesh.phases[0].failed
        assert await wait_until(lambda: drones["S3"].topology_version == mesh.version, 6)
        assert await wait_until(lambda: "S3" in hive.routes(), 6)
        assert drones["S3"].allowed_peers is None
    run(scenario)


def test_double_star_with_custom_hubs_routes_through_hubs():
    async def scenario(st):
        hive, drones = await start_chain(st)
        report = await hive.topology_manager.rebuild("double-star", hubs=["R1", "S2"])
        assert report.converged and report.after["coverage"] == 1.0
        assert hive.routes()["S3"]["nodes"][-2] == "S2"
        assert set(drones["S3"].peers) == {"S2"}
    run(scenario)


def test_rebuild_without_push_is_applied_from_report_responses():
    async def scenario(st):
        hive, drones = await start_chain(st)
        report = await hive.topology_manager.rebuild("tree", push=False)
        assert report.phases == []
        assert report.converged
        assert all(d.topology_version == report.version for d in drones.values())
    run(scenario)


def test_drone_refuses_link_outside_the_plan():
    async def scenario(st):
        hive, drones = await start_chain(st)
        await hive.topology_manager.rebuild("tree")
        plan = hive.topology_manager.plan
        assert "K1" not in plan.drone_peers("S2")
        k1 = drones["K1"]
        s2_port = st.drones["S2"][1].port
        async with httpx.AsyncClient() as c:
            r = await c.post(f"http://127.0.0.1:{s2_port}/api/v1/drone/links",
                             json={"peerId": "K1", "droneType": "Striker", "host": "127.0.0.1",
                                   "port": k1.s.port, "topologyVersion": k1.topology_version})
        assert r.status_code == 409
        assert "K1" not in drones["S2"].peers
    run(scenario)


def test_topology_api_preview_rebuild_status_and_view():
    async def scenario(st):
        await start_chain(st)
        base = f"http://127.0.0.1:{st.hive_port}"
        async with httpx.AsyncClient(timeout=30) as c:
            prev = (await c.post(base + "/api/v1/mesh/topology/preview", json={"kind": "star"})).json()
            assert prev["linkCount"] == 3 and prev["expected"]["unreachable"] == ["S3"]
            assert (await c.post(base + "/api/v1/mesh/topology/rebuild", json={"kind": "ring"})).status_code == 422
            bad = await c.post(base + "/api/v1/mesh/topology/rebuild", json={"kind": "custom",
                                                                            "links": [["HIVE-01", "S3"]]})
            assert bad.status_code == 400
            done = (await c.post(base + "/api/v1/mesh/topology/rebuild", json={"kind": "tree"})).json()
            assert done["converged"] and done["version"] == 1
            status = (await c.get(base + "/api/v1/mesh/topology/status")).json()
            assert status["plan"]["kind"] == "tree"
            history = (await c.get(base + "/api/v1/mesh/topology/history")).json()
            assert [h["version"] for h in history] == [1]

            async def view_matches_plan():
                view = (await c.get(base + "/api/v1/mesh/view-data")).json()
                return ({n["id"] for n in view["nodes"]} == {"HIVE-01", *LAYOUT}
                        and all(l["planned"] for l in view["links"] if l["state"] != "Down")
                        and view["topology"]["converged"])

            assert await wait_until(view_matches_plan, 6, 0.2)
            page = await c.get(base + "/mesh/view")
            assert page.status_code == 200 and "Mesh View" in page.text
    run(scenario)
