import pytest

from hivemind_mesh.cc.protocol import (
    CommandParseError,
    ConnectResult,
    parse_command,
    telemetry_request,
)
from hivemind_mesh.config import HiveSettings, load_settings
from hivemind_mesh.domain import GeoPoint, HiveState
from hivemind_mesh.hive.movement import step_towards


def test_parse_real_cc_move_command():
    cmd = parse_command({"commandType": "Move", "CommandType": 2, "Timestamp": "2026-11-01T10:00:00",
                         "Destination": {"Latitude": 48.7, "Longitude": 38.1}})
    assert cmd.kind == "Move"
    assert cmd.destination == GeoPoint(48.7, 38.1)


def test_parse_real_cc_stop_and_interference_commands():
    assert parse_command({"commandType": "Stop", "StopImmediately": True}).kind == "Stop"
    add = parse_command({"commandType": "SetInterference", "Interference": {
        "Id": "a1", "RadiusKM": 1.5, "Location": {"Latitude": 48.7, "Longitude": 38.0}}})
    assert add.interference.radius_km == 1.5 and add.interference.interference_id == "a1"
    delete = parse_command({"commandType": "DeleteInterference", "InterferenceId": "a1"})
    assert delete.interference_id == "a1"


def test_parse_methodology_command_format():
    cmd = parse_command({"commandType": "Move",
                         "commandPayload": {"Lat": 50.1, "Lon": 30.2, "Height": 150}})
    assert cmd.destination == GeoPoint(50.1, 30.2) and cmd.height == 150
    assert parse_command({"commandType": "GetTelemetry", "commandPayload": None}).kind == "GetTelemetry"


@pytest.mark.parametrize("body", [{}, {"commandType": "Fly"}, {"commandType": "Move"}])
def test_invalid_commands_are_rejected(body):
    with pytest.raises(CommandParseError):
        parse_command(body)


def test_telemetry_request_matches_real_cc_contract():
    body = telemetry_request("HIVE-01", GeoPoint(48.7, 38.1), 5.0, 1.0, HiveState.MOVE)
    assert body == {"HiveID": "HIVE-01", "Location": {"Latitude": 48.7, "Longitude": 38.1},
                    "Speed": 5.0, "Height": 1.0, "State": 2}


def test_connect_response_parsing_real_and_methodology():
    real = ConnectResult.from_cc({
        "ConnectResult": True, "Interferences": [],
        "OperationalArea": {"RadiusKM": 5, "InitialLocation": {"Latitude": 48.69, "Longitude": 38.06},
                            "InitialHeight": 1, "Speed": 5, "TelemetryIntervalMs": 30000, "PingIntervalMs": 15000}})
    assert real.ok and real.area.telemetry_interval_ms == 30000
    doc = ConnectResult.from_cc({"initLocation": {"Lat": 50.0, "Long": 30.0}, "initHeigh": 100,
                                 "speed": 10, "telemetryIntervalMs": 2000, "pingIntervalMs": 1000})
    assert doc.area.initial_location == GeoPoint(50.0, 30.0) and doc.area.ping_interval_ms == 1000


def test_geopoint_accepts_all_field_spellings_and_offsets():
    for d in ({"Latitude": 1, "Longitude": 2}, {"Lat": 1, "Long": 2}, {"Lat": 1, "Lon": 2}):
        assert GeoPoint.from_dict(d) == GeoPoint(1, 2)
    p = GeoPoint(48.7, 38.0)
    east, north = p.offset_to(p.offset(1200, -800))
    assert east == pytest.approx(1200, abs=1) and north == pytest.approx(-800, abs=1)


def test_step_towards_moves_with_speed_and_arrives():
    start, target = GeoPoint(48.7, 38.0), GeoPoint(48.7, 38.0).offset(1000, 0)
    step = step_towards(start, target, speed_mps=100, dt_s=2)
    assert step.remaining_m == pytest.approx(800, abs=2) and not step.arrived
    final = step_towards(step.location, target, speed_mps=100, dt_s=10)
    assert final.arrived and final.location == target


def test_settings_env_override(monkeypatch):
    monkeypatch.setenv("HIVE_CC_URL", "http://cc:8080")
    monkeypatch.setenv("HIVE_MAX_FAILED_PINGS", "4")
    s = load_settings(HiveSettings, "HIVE_", overrides={"hive_id": "X"})
    assert s.cc_url == "http://cc:8080" and s.max_failed_pings == 4 and s.hive_id == "X"
