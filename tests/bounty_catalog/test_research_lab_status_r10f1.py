"""R10F1 snapshot correctness and fail-closed regression tests."""
from datetime import datetime, timedelta, timezone

from core.bounty_catalog.research_lab_status_r10f1 import (
    SCHEMA, CHECK_KEYS, _docker_bridge_identity, _firewall_matches, read_snapshot, save_snapshot,
)


def sample(now, all_good=True):
    checks = {name: all_good for name in CHECK_KEYS}
    return {
        "schema": SCHEMA,
        "captured_at": now.isoformat(),
        "checks": checks,
        "ready_at_capture": all_good,
        "external_target_testing_authorized": False,
        "lab_url_at_capture": "http://172.18.0.3",
    }


def test_missing_snapshot_fails_closed(tmp_path):
    response = read_snapshot(tmp_path / "absent.json")
    assert response["ready_for_local_research"] is False
    assert response["state"] == "not_captured"


def test_fresh_ready_snapshot_is_labeled_historical(tmp_path):
    now = datetime.now(timezone.utc)
    path = tmp_path / "status.json"
    save_snapshot(sample(now), path)
    response = read_snapshot(path, now=now + timedelta(seconds=2))
    assert response["state"] == "ready_snapshot"
    assert response["ready_for_local_research"] is True
    assert response["external_target_testing_authorized"] is False
    assert "Historical" in response["note"]


def test_stale_snapshot_fails_closed(tmp_path):
    now = datetime.now(timezone.utc)
    path = tmp_path / "status.json"
    save_snapshot(sample(now - timedelta(seconds=301)), path)
    response = read_snapshot(path, now=now)
    assert response["state"] == "stale"
    assert response["ready_for_local_research"] is False


def test_failed_check_fails_closed(tmp_path):
    now = datetime.now(timezone.utc)
    path = tmp_path / "status.json"
    value = sample(now)
    value["checks"]["firewall_drop_rule"] = False
    save_snapshot(value, path)
    assert read_snapshot(path, now=now)["ready_for_local_research"] is False


def test_tampered_authorization_fails_closed(tmp_path):
    now = datetime.now(timezone.utc)
    path = tmp_path / "status.json"
    value = sample(now)
    value["external_target_testing_authorized"] = True
    save_snapshot(value, path)
    assert read_snapshot(path, now=now)["state"] == "invalid_snapshot"


def test_firewall_needs_bridge_drop_rule():
    valid = '''table inet jarvis_wordfence_guard {
      chain laboratory_input {
        type filter hook input priority filter - 10; policy accept;
        iifname "br-8d37d43eb04f" ct state established accept
        iifname "br-8d37d43eb04f" counter packets 12 bytes 720 drop
      }
    }'''
    assert _firewall_matches(valid, "br-8d37d43eb04f")
    assert not _firewall_matches(valid.replace("drop", "accept"), "br-8d37d43eb04f")
    assert not _firewall_matches(valid, "br-000000000000")


def test_bridge_name_derived_from_network_id_when_no_explicit_option():
    network = {"Id": "8d37d43eb04f" + "0" * 52, "Options": {}}
    assert _docker_bridge_identity(network) == "br-8d37d43eb04f"


def test_bridge_name_derived_when_options_are_null():
    network = {"Id": "8d37d43eb04f" + "0" * 52, "Options": None}
    assert _docker_bridge_identity(network) == "br-8d37d43eb04f"


def test_explicit_bridge_name_still_supported():
    network = {
        "Id": "f" * 64,
        "Options": {"com.docker.network.bridge.name": "br-8d37d43eb04f"},
    }
    assert _docker_bridge_identity(network) == "br-8d37d43eb04f"


def test_invalid_bridge_metadata_fails_closed():
    import pytest

    for network in (
        {"Options": {}},
        {"Id": "not-a-real-id", "Options": {}},
        {"Id": "f" * 64, "Options": {"com.docker.network.bridge.name": "docker0"}},
        {"Id": "f" * 64, "Options": "unexpected"},
    ):
        with pytest.raises(RuntimeError):
            _docker_bridge_identity(network)
