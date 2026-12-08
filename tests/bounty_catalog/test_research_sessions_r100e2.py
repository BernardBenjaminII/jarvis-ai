"""R10.0E2 offline research ledger tests; no Docker, network, or target execution."""

import hashlib
import os
import stat
from pathlib import Path

import pytest
from core.bounty_catalog import research_sessions_r100e2 as research

CASE = "CASE-8C5674F966D5"


@pytest.fixture
def context(tmp_path, monkeypatch):
    db_path = tmp_path / "private" / "research.sqlite3"
    def lookup(case_id):
        if case_id != CASE:
            raise research.ResearchError("Case unavailable")
        return {"id": CASE, "handle": "wordpress", "business_state": "selected",
                "scope_verified": 0, "testing_authorized": 0}
    monkeypatch.setattr(research, "_case_lookup", lookup)
    return db_path


def begin(db_path):
    return research.open_session(CASE, "Examine local WordPress access controls without external traffic", db_path=db_path)["session_id"]


def test_opens_only_local_lab_sessions(context):
    session = begin(context)
    result = research.show_session(session, db_path=context)
    assert result["session"]["environment"] == "isolated_local_lab"
    assert result["session"]["case_id"] == CASE
    assert result["testing_authorized"] is False
    assert result["target_execution_enabled"] is False


def test_database_and_directory_private(context):
    begin(context)
    assert stat.S_IMODE(context.stat().st_mode) == 0o600
    assert stat.S_IMODE(context.parent.stat().st_mode) == 0o700


def test_rejects_bad_objective(context):
    with pytest.raises(research.ResearchError):
        research.open_session(CASE, "short", db_path=context)
    assert not context.exists()


def test_rejects_case_not_selected(context, monkeypatch):
    monkeypatch.setattr(research, "_case_lookup", lambda _: {"id": CASE, "handle": "wordpress", "business_state": "draft"})
    with pytest.raises(research.ResearchError):
        research.open_session(CASE, "Examine local WordPress access controls", db_path=context)


def test_observations_preserve_types(context):
    session = begin(context)
    research.add_observation(session, "hypothesis", "Anonymous readers must not access restricted settings", db_path=context)
    research.add_observation(session, "test_result", "No unexpected access observed in lab", db_path=context)
    data = research.show_session(session, db_path=context)
    assert [row["kind"] for row in data["observations"]] == ["hypothesis", "test_result"]


def test_rejects_bad_kind(context):
    session = begin(context)
    with pytest.raises(research.ResearchError):
        research.add_observation(session, "exploit", "something", db_path=context)


def test_time_is_manual_and_summed(context):
    session = begin(context)
    research.log_time(session, 20, "Read offline WordPress source", db_path=context)
    research.log_time(session, 30, "Document local role expectations", db_path=context)
    assert research.show_session(session, db_path=context)["logged_minutes"] == 50
    with pytest.raises(research.ResearchError):
        research.log_time(session, 0, "Invalid", db_path=context)


def test_evidence_has_hash_without_copy(context, tmp_path):
    session = begin(context)
    file = tmp_path / "local-observation.txt"
    file.write_text("local lab result", encoding="utf-8")
    result = research.attach_evidence(session, file, "Offline local lab observation", db_path=context)
    assert result["sha256"] == hashlib.sha256(file.read_bytes()).hexdigest()
    assert result["content_uploaded"] is False
    evidence = research.show_session(session, db_path=context)["evidence"]
    assert len(evidence) == 1 and evidence[0]["size_bytes"] == file.stat().st_size


def test_duplicate_evidence_rejected(context, tmp_path):
    session = begin(context)
    file = tmp_path / "log.txt"
    file.write_text("safe evidence")
    research.attach_evidence(session, file, "First record", db_path=context)
    with pytest.raises(research.ResearchError):
        research.attach_evidence(session, file, "Duplicate record", db_path=context)


def test_symlink_evidence_rejected(context, tmp_path):
    session = begin(context)
    real = tmp_path / "real.txt"
    real.write_text("data")
    link = tmp_path / "link.txt"
    link.symlink_to(real)
    with pytest.raises(research.ResearchError):
        research.attach_evidence(session, link, "Symlink record", db_path=context)


def test_close_immutability(context):
    session = begin(context)
    research.close_session(session, "inconclusive", "No vulnerability established in this local session", db_path=context)
    assert research.show_session(session, db_path=context)["session"]["status"] == "closed"
    with pytest.raises(research.ResearchError):
        research.log_time(session, 5, "Late time", db_path=context)
    with pytest.raises(research.ResearchError):
        research.add_observation(session, "observation", "Late observation", db_path=context)
    with pytest.raises(research.ResearchError):
        research.close_session(session, "inconclusive", "Duplicate attempt to close session", db_path=context)


def test_list_sessions_only_case(context):
    first = begin(context)
    second = begin(context)
    listed = research.list_sessions(CASE, db_path=context)
    assert {row["id"] for row in listed["sessions"]} == {first, second}


def test_invalid_session_id(context):
    begin(context)
    with pytest.raises(research.ResearchError):
        research.show_session("../../bad", db_path=context)


def test_cli_safe_result(context, monkeypatch, capsys):
    monkeypatch.setenv("JARVIS_RUNTIME_ROOT", str(context.parent.parent))
    # CLI default path can be overridden by monkeypatching the function.
    monkeypatch.setattr(research, "default_database", lambda: context)
    assert research.main(["open", "--case", CASE, "--objective", "Inspect local WordPress permission boundaries only"]) == 0
    response = capsys.readouterr().out
    assert '"testing_authorized": false' in response
    assert '"target_execution_enabled": false' in response
