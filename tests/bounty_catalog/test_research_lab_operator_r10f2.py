"""R10F2: immutable experiment bytes, authorization and fail-closed lab gates."""

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from core.bounty_catalog import research_lab_operator_r10f2 as m


def test_fixed_allowlist_cannot_run_arbitrary_commands():
    with pytest.raises(m.OperatorError):
        m._script_path("bash")
    with pytest.raises(m.OperatorError):
        m._script_path("../../etc/passwd")


def test_gateway_rejects_non_private_and_ambiguous_networks():
    assert m._network_gateway({"IPAM": {"Config": [{"Gateway": "172.18.0.1"}]}}) == "172.18.0.1"
    for value in ("1.1.1.1", "127.0.0.1", "fe80::1", "bad-ip"):
        with pytest.raises(m.OperatorError):
            m._network_gateway({"IPAM": {"Config": [{"Gateway": value}]}})
    with pytest.raises(m.OperatorError):
        m._network_gateway({"IPAM": {"Config": []}})


def test_docker_identity_must_match_expected_service_and_project():
    doc = {"Config": {"Labels": {
        "com.docker.compose.project": m.PROJECT,
        "com.docker.compose.service": "wordpress",
    }}, "HostConfig": {"NetworkMode": m.NETWORK}}
    m._validate_identity(doc, "wordpress")
    with pytest.raises(m.OperatorError):
        m._validate_identity(doc, "database")
    doc["Config"]["Labels"]["com.docker.compose.project"] = "foreign"
    with pytest.raises(m.OperatorError):
        m._validate_identity(doc, "wordpress")


def test_report_requires_protected_edit_denied_and_cleanup():
    values = {"passed": True, "own_edit_status": 200,
              "own_edit_persisted": True, "ownership_change_status": 403,
              "response_code": "rest_cannot_edit_others", "ownership_unchanged": True,
              "content_unchanged_after_denial": True, "fixture_cleanup": True}
    details = {"report_valid": True, "php_return_code": 0, "report": values}
    assert m._expected_pass(details, True, True)
    assert not m._expected_pass(details, True, False)
    assert not m._expected_pass(details, False, True)
    for change in ("ownership_unchanged", "fixture_cleanup", "passed"):
        wrong = dict(details, report=dict(values, **{change: False}))
        assert not m._expected_pass(wrong, True, True)
    assert not m._expected_pass(dict(details, php_return_code=1), True, True)


def test_php_report_is_whitelisted_and_raw_text_never_persisted():
    content = json.dumps({"experiment": "WP-AUTH-002", "passed": True,
                          "secret": "password must not be written to evidence"}).encode()
    r = SimpleNamespace(returncode=0, stdout=content, stderr=b"private php warning")
    details = m._report_details(r)
    assert details["report_valid"] is True
    assert "secret" not in details["report"]
    assert "password" not in json.dumps(details)
    assert "warning" not in json.dumps(details)
    assert details["stdout_sha256"] == hashlib.sha256(content).hexdigest()


def test_invalid_php_output_marked_inconclusive():
    r = SimpleNamespace(returncode=255, stdout=b"fatal error involving password", stderr=b"")
    details = m._report_details(r)
    assert not details["report_valid"]
    assert "fatal error" not in json.dumps(details)
    assert not m._expected_pass(details, True, True)


def test_hash_pin_detects_source_change(monkeypatch, tmp_path):
    script = tmp_path / "wp-auth-002.php"
    source = b"WP-AUTH-002 wp_set_current_user($author) $fixture_post_id wp_delete_post fixture_cleanup rest_do_request"
    script.write_bytes(source + b"?" * 50)
    script.chmod(0o600)
    monkeypatch.setattr(m, "lab_dir", lambda: tmp_path)
    original_hash = hashlib.sha256(script.read_bytes()).hexdigest()
    monkeypatch.setattr(m, "_load_pins", lambda: {"wp-auth-002": {"sha256": original_hash}})
    retrieved, digest = m._validated_source("wp-auth-002")
    assert retrieved == script.read_bytes()
    assert digest == hashlib.sha256(retrieved).hexdigest()
    script.write_bytes(script.read_bytes() + b"new")
    with pytest.raises(m.OperatorError):
        m._validated_source("wp-auth-002")


def test_symlink_and_world_write_rejected(monkeypatch, tmp_path):
    real = tmp_path / "original"
    real.write_text("x")
    link = tmp_path / "wp-auth-002.php"
    link.symlink_to(real)
    monkeypatch.setattr(m, "lab_dir", lambda: tmp_path)
    with pytest.raises(m.OperatorError):
        m._script_path("wp-auth-002")
    link.unlink()
    link.write_text("x")
    link.chmod(0o666)
    with pytest.raises(m.OperatorError):
        m._script_path("wp-auth-002")


def test_live_gate_checks_six_ports_and_fails_if_any_open(monkeypatch):
    ready = {"ready_at_capture": True, "checks": {"test": True}}
    monkeypatch.setattr(m.status_api, "capture", lambda: ready)
    monkeypatch.setattr(m, "_docker_inspect", lambda name: {"State": {"Pid": 100}})
    monkeypatch.setattr(m, "_validate_identity", lambda *a: None)
    monkeypatch.setattr(m, "_docker_network", lambda: {"IPAM": {"Config": [{"Gateway": "172.18.0.1"}]}})
    monkeypatch.setattr(m, "_probe", lambda port, pid, gw: port != 8000)
    gate = m.live_gate(save=False)
    assert not gate["ready_for_owned_lab_execution"]
    assert len(gate["host_isolation_probes"]) == 6
    assert gate["host_isolation_probes"]["wordpress:8000"] is False


def test_live_gate_checks_success_with_all_ports_blocked(monkeypatch):
    ready = {"ready_at_capture": True, "checks": {"test": True}}
    monkeypatch.setattr(m.status_api, "capture", lambda: ready)
    monkeypatch.setattr(m, "_docker_inspect", lambda name: {"State": {"Pid": 100}})
    monkeypatch.setattr(m, "_validate_identity", lambda *a: None)
    monkeypatch.setattr(m, "_docker_network", lambda: {"IPAM": {"Config": [{"Gateway": "172.18.0.1"}]}})
    monkeypatch.setattr(m, "_probe", lambda *args: True)
    gate = m.live_gate(save=False)
    assert gate["ready_for_owned_lab_execution"]
    assert len(gate["host_isolation_probes"]) == 6


def test_session_gate_requires_local_wordpress(monkeypatch):
    monkeypatch.setattr(m.ledger, "show_session", lambda s: {"session": {
        "status": "open", "environment": "isolated_local_lab", "program_handle": "another"}})
    with pytest.raises(m.OperatorError, match="WordPress"):
        m.execute_experiment("wp-auth-002", "RS-012345ABCDEF")


def test_run_does_not_execute_if_stale_gate(monkeypatch):
    monkeypatch.setattr(m.ledger, "show_session", lambda s: {"session": {
        "status": "open", "environment": "isolated_local_lab", "program_handle": "wordpress"}})
    monkeypatch.setattr(m, "_validated_source", lambda name: (b"safe", "aa"))
    monkeypatch.setattr(m, "live_gate", lambda save=True: {"ready_for_owned_lab_execution": False})
    monkeypatch.setattr(m, "event", lambda *a, **k: None)
    monkeypatch.setattr(m.subprocess, "run", lambda *a, **k: pytest.fail("No test execution permitted"))
    with pytest.raises(m.OperatorError, match="safety gate"):
        m.execute_experiment("wp-auth-002", "RS-012345ABCDEF")


def _mock_execution(monkeypatch, tmp_path, *, leftover=False):
    monkeypatch.setattr(m.Path, "home", classmethod(lambda cls: tmp_path))
    vault_evidence = tmp_path / "vault-evidence"
    vault_evidence.mkdir(mode=0o700)
    monkeypatch.setattr(m, "_case_evidence_dir", lambda case_id: vault_evidence)
    monkeypatch.setattr(m.ledger, "show_session", lambda s: {"session": {
        "status": "open", "environment": "isolated_local_lab", "program_handle": "wordpress",
        "case_id": "CASE-1234567890"}})
    monkeypatch.setattr(m, "_validated_source", lambda name: (b"pinned", "f" * 64))
    monkeypatch.setattr(m, "live_gate", lambda save=True: {
        "ready_for_owned_lab_execution": True,
        "structural_checks": {"firewall_drop_rule": True},
        "host_isolation_probes": {"wordpress:8000": True}})
    calls = []
    monkeypatch.setattr(m, "_fixture_audit", lambda: calls.append(1) or (
        ["post:9"] if leftover and len(calls) == 2 else []))
    safe = {"experiment": "WP-AUTH-002", "passed": True,
            "own_edit_status": 200, "own_edit_persisted": True,
            "ownership_change_status": 403, "response_code": "rest_cannot_edit_others",
            "ownership_unchanged": True, "content_unchanged_after_denial": True,
            "fixture_cleanup": True, "unexpected_password": "raw-secret"}
    monkeypatch.setattr(m.subprocess, "run", lambda *a, **k: SimpleNamespace(
        returncode=0, stdout=json.dumps(safe).encode(), stderr=b"private warning"))
    notes = []
    monkeypatch.setattr(m.ledger, "attach_evidence", lambda sid, file, note: {
        "evidence_id": "EV-AAAABBBBCCCC"})
    monkeypatch.setattr(m.ledger, "add_observation", lambda *args: notes.append(args))
    monkeypatch.setattr(m, "event", lambda *a, **k: None)
    return notes


def test_success_path_attaches_private_evidence_and_observation(monkeypatch, tmp_path):
    notes = _mock_execution(monkeypatch, tmp_path)
    result = m.execute_experiment("wp-auth-002", "RS-012345ABCDEF")
    assert result["passed"]
    assert result["evidence_id"] == "EV-AAAABBBBCCCC"
    doc = json.loads(Path(result["evidence_path"]).read_text())
    assert doc["passed"]
    assert doc["independent_fixture_cleanup"]
    assert "raw-secret" not in json.dumps(doc)
    assert "private warning" not in json.dumps(doc)
    assert len(notes) == 1
    assert Path(result["evidence_path"]).stat().st_mode & 0o077 == 0


def test_leftover_fixture_blocks_success_and_preserves_inconclusive(monkeypatch, tmp_path):
    notes = _mock_execution(monkeypatch, tmp_path, leftover=True)
    result = m.execute_experiment("wp-auth-002", "RS-012345ABCDEF")
    assert not result["passed"]
    assert result["independent_fixture_cleanup"] is False
    assert result["remaining_fixture_ids"] == ["post:9"]
    assert result["classification"] == "inconclusive_review_required"
    assert not notes
    doc = json.loads(Path(result["evidence_path"]).read_text())
    assert not doc["passed"]
