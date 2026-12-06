import math
from pathlib import Path

import pytest

from hivemind_mesh.domain import CommandType, Drone, DroneType, LinkState, TopologyKind
from hivemind_mesh.mesh import (
    ConnectivityAnalyzer,
    InMemoryForwarder,
    MeshTopology,
    NoRouteError,
    RoutePlanner,
    TopologyError,
    link_cost,
    load_swarm,
)

CONFIG = Path(__file__).resolve().parents[1] / "config" / "swarm_demo.json"


@pytest.fixture
def diamond() -> MeshTopology:
    t = MeshTopology("H")
    for i in ("A", "B", "C", "D"):
        t.add_drone(Drone(i, DroneType.SCOUT))
    t.connect("H", "A", 0.9)
    t.connect("A", "C", 0.9)
    t.connect("H", "B", 0.99)
    t.connect("B", "C", 0.5)
    t.connect("C", "D", 0.8)
    return t


def test_unknown_node_and_self_loop(diamond):
    with pytest.raises(TopologyError):
        diamond.connect("H", "X")
    with pytest.raises(TopologyError):
        diamond.connect("A", "A")


def test_remove_drone_removes_incident_links(diamond):
    diamond.remove_drone("C")
    assert diamond.get_link("A", "C") is None
    assert "C" not in diamond.neighbours("A")


def test_set_link_quality_changes_state(diamond):
    diamond.set_link_quality("A", "C", 0.1)
    assert diamond.get_link("A", "C").state is LinkState.DEGRADED
    assert diamond.get_link("C", "A").state is LinkState.DEGRADED


def test_link_cost_monotonic():
    assert link_cost(1.0, 0) == 0
    assert link_cost(0.5) > link_cost(0.9)
    assert math.isinf(link_cost(0.0))


def test_route_prefers_best_product_of_qualities(diamond):
    r = RoutePlanner(diamond).route("C")
    assert r.nodes == ("H", "A", "C")
    assert r.quality == pytest.approx(0.81)


def test_reroute_after_degradation(diamond):
    diamond.set_link_quality("A", "C", 0.2)
    assert RoutePlanner(diamond).route("C").nodes == ("H", "B", "C")


def test_down_link_is_not_used(diamond):
    diamond.set_link_down("H", "A")
    diamond.set_link_down("H", "B")
    with pytest.raises(NoRouteError):
        RoutePlanner(diamond).route("D")


def test_hop_penalty_breaks_ties():
    t = MeshTopology("H")
    for i in ("A", "B"):
        t.add_drone(Drone(i, DroneType.RELAY))
    t.connect("H", "B", 1.0)
    t.connect("H", "A", 1.0)
    t.connect("A", "B", 1.0)
    assert RoutePlanner(t).route("B").hops == 1


def test_routes_from_covers_all_reachable(diamond):
    routes = RoutePlanner(diamond).routes_from()
    assert set(routes) == {"A", "B", "C", "D"}


def test_bridges_and_articulation_points(diamond):
    rep = ConnectivityAnalyzer(diamond).analyze()
    assert rep.fully_connected
    assert rep.bridges == [("C", "D")]
    assert rep.articulation_points == {"C"}


def test_isolated_drone_detected(diamond):
    diamond.set_link_down("C", "D")
    rep = ConnectivityAnalyzer(diamond).analyze()
    assert rep.unreachable == {"D"}
    assert rep.coverage == pytest.approx(0.75)
    assert len(rep.components) == 2


def test_forwarder_reroutes_after_nack(diamond):
    diamond.get_link("A", "C").forced_down = True
    diamond.get_link("C", "A").forced_down = True
    res = InMemoryForwarder(RoutePlanner(diamond)).send("C", CommandType.STOP)
    assert res.delivered
    assert res.final_route == ["H", "B", "C"]


@pytest.mark.parametrize("kind", list(TopologyKind))
def test_builders_produce_valid_graph(kind):
    topo, builder, _ = load_swarm(CONFIG, build=False)
    created = builder.build(kind)
    assert created > 0
    for a, b, link in topo.undirected_edges():
        assert 0 < link.quality <= 1
        assert topo.has_node(a) and topo.has_node(b)


def test_double_star_has_two_hubs():
    topo, builder, _ = load_swarm(CONFIG, build=False)
    builder.double_star(second_hub="R1")
    s1 = set(topo.neighbours("S1"))
    assert {"HIVE-01", "R1"} <= s1


def test_demo_swarm_proximity_is_fully_connected():
    topo, _, _ = load_swarm(CONFIG)
    assert ConnectivityAnalyzer(topo).analyze().fully_connected
    assert RoutePlanner(topo).route("K2").hops >= 3
