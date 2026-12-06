import base64
import ssl
from pathlib import Path

from hivemind_mesh.config import DroneSettings, HiveSettings, apply_cloud_defaults, load_settings
from hivemind_mesh.drone.service import DroneService
from hivemind_mesh.mesh.registry import Endpoint
from hivemind_mesh.net import make_verify


def test_render_environment_switches_hive_to_public_https(monkeypatch, tmp_path):
    ca = b"-----BEGIN CERTIFICATE-----\nTEST\n-----END CERTIFICATE-----\n"
    monkeypatch.setenv("PORT", "10000")
    monkeypatch.setenv("RENDER_EXTERNAL_HOSTNAME", "hm-hive.onrender.com")
    monkeypatch.setenv("HIVE_TLS_CA_B64", base64.b64encode(ca).decode())
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    s = apply_cloud_defaults(load_settings(HiveSettings, "HIVE_"))
    assert s.port == 10000 and s.platform == "render"
    assert (s.advertise_schema, s.advertise_host, s.public_port) == ("https", "hm-hive.onrender.com", 443)
    assert s.public_url == "https://hm-hive.onrender.com"
    assert Path(s.tls_ca).read_bytes() == ca and not s.tls.enabled


def test_explicit_settings_win_over_platform(monkeypatch):
    monkeypatch.setenv("PORT", "10000")
    monkeypatch.setenv("HIVE_PORT", "5149")
    monkeypatch.setenv("RENDER_EXTERNAL_HOSTNAME", "hm-hive.onrender.com")
    monkeypatch.setenv("HIVE_ADVERTISE_HOST", "10.0.0.5")
    s = apply_cloud_defaults(load_settings(HiveSettings, "HIVE_"))
    assert s.port == 5149 and s.advertise_host == "10.0.0.5" and s.platform == "local"
    assert s.public_url == "http://10.0.0.5:5149"


def test_local_run_is_unchanged(monkeypatch):
    for var in ("PORT", "RENDER_EXTERNAL_HOSTNAME", "HIVE_PORT", "HIVE_ADVERTISE_HOST"):
        monkeypatch.delenv(var, raising=False)
    s = apply_cloud_defaults(load_settings(HiveSettings, "HIVE_"))
    assert s.port == 5149 and s.public_port == 5149 and s.advertise_host == "host.docker.internal"


def test_drones_of_one_segment_talk_directly():
    s = DroneSettings(drone_id="R1", advertise_host="hm-drones.polandcentral.azurecontainer.io",
                      local_peer_host="127.0.0.1")
    d = DroneService(s, None)
    same = Endpoint("hm-drones.polandcentral.azurecontainer.io", 9103, "https")
    other = Endpoint("drones.example.net", 9101, "https")
    assert d.peer_url(same) == "https://127.0.0.1:9103"
    assert d.peer_url(other) == "https://drones.example.net:9101"
    d.s.local_peer_host = None
    assert d.peer_url(same) == same.base_url


def test_client_trusts_public_and_own_ca(tmp_path):
    from scripts.gen_certs import generate
    generate(tmp_path, ["localhost"])
    assert make_verify(HiveSettings().tls) is True
    ctx = make_verify(HiveSettings(tls_ca=str(tmp_path / "ca.pem")).tls)
    assert isinstance(ctx, ssl.SSLContext) and ctx.verify_mode is ssl.CERT_REQUIRED and ctx.check_hostname
    subjects = {dict(x[0] for x in c["subject"]).get("commonName") for c in ctx.get_ca_certs()}
    assert "HiveMind Mesh Lab CA" in subjects
    cafile = ssl.get_default_verify_paths().cafile
    if cafile and Path(cafile).exists():
        assert len(subjects) > 1
