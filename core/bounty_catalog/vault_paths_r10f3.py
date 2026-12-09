"""R10F.3 validated Arsenal research storage; fail closed if SSD is absent.

This component is deliberately NOT a general JARVIS_RUNTIME_ROOT override.
It only owns R10E1 cases, R10E2 research sessions, and new R10F2 evidence.
The WordPress Docker laboratory is NOT relocated by this release.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
from pathlib import Path

MOUNT = Path('/mnt/jarvis_arsenal')
VAULT = MOUNT / 'research' / 'bugbounty'
STATE = VAULT / 'state'
CASES = VAULT / 'cases'
MANIFEST = STATE / 'r10f3_preparation_manifest.json'
ACTIVATION = STATE / 'r10f3_activation.json'
DEVICE_LABEL = Path('/dev/disk/by-label/JARVIS_ARSENAL')
CASE_RE = re.compile(r'^CASE-[A-Z0-9]{10,32}$')
HANDLE_RE = re.compile(r'^[a-z0-9][a-z0-9_-]{0,80}$')


class VaultUnavailable(OSError):
    """Storage missing, unverified, not activated, or unsafe. Never fall back."""


def _deny(reason: str) -> None:
    raise VaultUnavailable('Arsenal research vault unavailable: ' + reason)


def _private_file(path: Path) -> None:
    if path.is_symlink() or not path.is_file():
        _deny('required file missing or symbolic: ' + path.name)
    metadata = path.stat()
    if metadata.st_uid != os.getuid() or stat.S_IMODE(metadata.st_mode) & 0o077:
        _deny('file ownership/permissions invalid: ' + path.name)


def _private_dir(path: Path) -> None:
    if path.is_symlink() or not path.is_dir():
        _deny('required directory missing or symbolic: ' + str(path))
    metadata = path.stat()
    if metadata.st_uid != os.getuid() or stat.S_IMODE(metadata.st_mode) & 0o077:
        _deny('directory ownership/permissions invalid: ' + str(path))


def verify_volume() -> Path:
    """Require the actual label-resolved ext4 device, not the autofs overlay."""
    if os.geteuid() == 0:
        _deny('run as regular user, not root')
    if not DEVICE_LABEL.is_symlink():
        _deny('expected device label not found')
    try:
        device = DEVICE_LABEL.resolve(strict=True)
        if not stat.S_ISBLK(device.stat().st_mode):
            _deny('label does not resolve to a block device')
        # Touching the directory triggers systemd's automount, if needed.
        _private_dir(VAULT)
        source = subprocess.run(
            ['findmnt', '-rn', '-S', str(device), '-o', 'TARGET,FSTYPE'],
            capture_output=True, text=True, timeout=10, check=True
        )
        mounted = [row.split() for row in source.stdout.splitlines()]
        if mounted != [[str(MOUNT), 'ext4']]:
            _deny('label does not identify a unique ext4 mount at the Arsenal path')
        if VAULT.stat().st_dev != device.stat().st_rdev:
            _deny('vault path is not on the labeled ext4 device')
    except (OSError, subprocess.SubprocessError) as exc:
        if isinstance(exc, VaultUnavailable):
            raise
        _deny('cannot verify the labeled Arsenal device')
    _private_dir(STATE)
    _private_dir(CASES)
    return VAULT


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as f:
        for block in iter(lambda: f.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def require_active() -> Path:
    """Activation is explicit; an unmounted SSD must never cause new directories."""
    verify_volume()
    _private_file(MANIFEST)
    _private_file(ACTIVATION)
    try:
        activation = json.loads(ACTIVATION.read_text(encoding='utf-8'))
        manifest = json.loads(MANIFEST.read_text(encoding='utf-8'))
    except (OSError, ValueError, UnicodeError) as exc:
        _deny('activation metadata unreadable')
    if not isinstance(activation, dict) or not isinstance(manifest, dict):
        _deny('invalid activation metadata')
    if (activation.get('schema') != 'jarvis.bounty.storage.r10f3_active'
        or activation.get('active') is not True
        or activation.get('manifest_sha256') != _sha256(MANIFEST)
        or manifest.get('schema') != 'jarvis.bounty.storage.r10f3_prepared'
        or manifest.get('target') != str(VAULT)):
        _deny('manifest or activation marker mismatch')
    for name in ('r10e_cases.sqlite3', 'r10e2_research.sqlite3'):
        _private_file(STATE / name)
    return VAULT


def cases_database() -> Path:
    require_active()
    return STATE / 'r10e_cases.sqlite3'


def research_database() -> Path:
    require_active()
    return STATE / 'r10e2_research.sqlite3'


def ensure_case_workspace(case_id: str, handle: str) -> Path:
    """Create only a new case workspace inside the already active Arsenal vault."""
    require_active()
    if not isinstance(case_id, str) or not CASE_RE.fullmatch(case_id):
        _deny('invalid case id')
    if not isinstance(handle, str) or not HANDLE_RE.fullmatch(handle):
        _deny('invalid program handle')
    case = CASES / f'{case_id}_{handle}'
    if not case.exists():
        case.mkdir(mode=0o700)
    _private_dir(case)
    for subfolder in ('evidence', 'research', 'scope', 'reports'):
        folder = case / subfolder
        if not folder.exists():
            folder.mkdir(mode=0o700)
        _private_dir(folder)
    return case


def case_evidence_dir(case_id: str, handle: str) -> Path:
    require_active()
    if not isinstance(case_id, str) or not CASE_RE.fullmatch(case_id):
        _deny('invalid case id')
    if not isinstance(handle, str) or not HANDLE_RE.fullmatch(handle):
        _deny('invalid program handle')
    case = CASES / f'{case_id}_{handle}'
    _private_dir(case)
    evidence = case / 'evidence'
    _private_dir(evidence)
    return evidence
