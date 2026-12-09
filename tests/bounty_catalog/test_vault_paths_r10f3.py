"""R10F.3 vault fail-closed tests (no Docker, network, or real SSD required)."""
import hashlib
import json
from pathlib import Path

import pytest
from core.bounty_catalog import vault_paths_r10f3 as m


def _fake_volume(tmp_path, monkeypatch):
    base = tmp_path / 'research' / 'bugbounty'
    (base / 'state').mkdir(parents=True, mode=0o700)
    (base / 'cases').mkdir(mode=0o700)
    monkeypatch.setattr(m, 'VAULT', base)
    monkeypatch.setattr(m, 'STATE', base / 'state')
    monkeypatch.setattr(m, 'CASES', base / 'cases')
    monkeypatch.setattr(m, 'MANIFEST', base / 'state' / 'r10f3_preparation_manifest.json')
    monkeypatch.setattr(m, 'ACTIVATION', base / 'state' / 'r10f3_activation.json')
    monkeypatch.setattr(m, 'verify_volume', lambda: base)
    return base


def _activate(base, monkeypatch):
    manifest = m.MANIFEST
    manifest.write_text(json.dumps({
        'schema': 'jarvis.bounty.storage.r10f3_prepared', 'target': str(base)
    }))
    manifest.chmod(0o600)
    for name in ('r10e_cases.sqlite3', 'r10e2_research.sqlite3'):
        p = m.STATE / name
        p.write_bytes(b'fake db for path tests')
        p.chmod(0o600)
    m.ACTIVATION.write_text(json.dumps({
        'schema': 'jarvis.bounty.storage.r10f3_active', 'active': True,
        'manifest_sha256': hashlib.sha256(manifest.read_bytes()).hexdigest()
    }))
    m.ACTIVATION.chmod(0o600)


def test_fails_without_activation(tmp_path, monkeypatch):
    _fake_volume(tmp_path, monkeypatch)
    with pytest.raises(m.VaultUnavailable, match='missing'):
        m.cases_database()


def test_active_paths_and_case_evidence(tmp_path, monkeypatch):
    base = _fake_volume(tmp_path, monkeypatch)
    _activate(base, monkeypatch)
    folder = base / 'cases' / 'CASE-8C5674F966D5_wordpress' / 'evidence'
    folder.mkdir(parents=True, mode=0o700)
    folder.parent.chmod(0o700)
    assert m.cases_database() == base / 'state' / 'r10e_cases.sqlite3'
    assert m.research_database() == base / 'state' / 'r10e2_research.sqlite3'
    assert m.case_evidence_dir('CASE-8C5674F966D5', 'wordpress') == folder


def test_modified_manifest_denied(tmp_path, monkeypatch):
    base = _fake_volume(tmp_path, monkeypatch)
    _activate(base, monkeypatch)
    m.MANIFEST.write_text(m.MANIFEST.read_text() + ' ')
    with pytest.raises(m.VaultUnavailable, match='mismatch'):
        m.research_database()


def test_invalid_case_directory_refused(tmp_path, monkeypatch):
    base = _fake_volume(tmp_path, monkeypatch)
    _activate(base, monkeypatch)
    with pytest.raises(m.VaultUnavailable, match='invalid case'):
        m.case_evidence_dir('../../etc', 'wordpress')
    with pytest.raises(m.VaultUnavailable, match='invalid program'):
        m.case_evidence_dir('CASE-8C5674F966D5', '../bad')
    assert not (base / 'cases' / 'CASE-8C5674F966D5_wordpress').exists()


def test_symlink_evidence_dir_denied(tmp_path, monkeypatch):
    base = _fake_volume(tmp_path, monkeypatch)
    _activate(base, monkeypatch)
    folder = base / 'cases' / 'CASE-8C5674F966D5_wordpress'
    folder.mkdir(mode=0o700)
    (folder / 'evidence').symlink_to(base / 'state', target_is_directory=True)
    with pytest.raises(m.VaultUnavailable, match='symbolic'):
        m.case_evidence_dir('CASE-8C5674F966D5', 'wordpress')


def test_create_workspace_does_not_duplicate(tmp_path, monkeypatch):
    base = _fake_volume(tmp_path, monkeypatch)
    _activate(base, monkeypatch)
    case = m.ensure_case_workspace('CASE-8C5674F966D5', 'wordpress')
    sentinel = case / 'research' / 'existing-note.txt'
    sentinel.write_text('leave intact')
    assert m.ensure_case_workspace('CASE-8C5674F966D5', 'wordpress') == case
    assert sentinel.read_text() == 'leave intact'
    assert (case / 'evidence').is_dir()
    assert (case / 'scope').is_dir()
    assert (case / 'reports').is_dir()
