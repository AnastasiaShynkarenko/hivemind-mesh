import pytest

from hivemind_mesh.domain import (
    CommandType,
    Drone,
    DroneType,
    GeoPoint,
    LinkInfo,
    LinkState,
    MeshCommand,
)


def test_link_state_thresholds():
    assert LinkInfo("A", quality=0.9).state is LinkState.ACTIVE
    assert LinkInfo("A", quality=0.2).state is LinkState.DEGRADED
    assert LinkInfo("A", quality=0.01).state is LinkState.DOWN
    assert LinkInfo("A", quality=0.9, forced_down=True).state is LinkState.DOWN


def test_link_quality_validation():
    with pytest.raises(ValueError):
        LinkInfo("A", quality=1.5)


def test_drone_connect_and_serialize_roundtrip():
    d = Drone("S1", DroneType.SCOUT, location=GeoPoint(50.45, 30.5))
    d.connect("R1", quality=0.8)
    d.connect("S2", quality=0.1)
    assert d.neighbours() == ["R1", "S2"]

    restored = Drone.from_dict(d.to_dict())
    assert restored.drone_id == "S1"
    assert restored.drone_type is DroneType.SCOUT
    assert restored.links["R1"].quality == pytest.approx(0.8)
    assert restored.location == GeoPoint(50.45, 30.5)


def test_drone_cannot_connect_to_itself():
    with pytest.raises(ValueError):
        Drone("S1", DroneType.SCOUT).connect("S1")


def test_haversine_distance_one_km_north():
    a = GeoPoint(50.45, 30.5)
    b = GeoPoint(50.45 + 1 / 111.2, 30.5)
    assert a.distance_to(b) == pytest.approx(1000, rel=0.01)


def test_mesh_command_advance_and_roundtrip():
    cmd = MeshCommand("K2", CommandType.MOVE, {"Lat": 1, "Lon": 2}, route=["HIVE", "R1", "K2"])
    assert cmd.current_node == "HIVE" and cmd.next_node == "R1"
    cmd = cmd.advance().advance()
    assert cmd.at_destination and cmd.ttl == 14
    with pytest.raises(ValueError):
        cmd.advance()
    again = MeshCommand.from_dict(cmd.to_dict())
    assert again.command_id == cmd.command_id and again.hop_index == 2
