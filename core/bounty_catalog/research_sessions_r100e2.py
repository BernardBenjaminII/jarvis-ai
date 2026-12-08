"""JARVIS R10.0E2: offline-only research session and evidence ledger.

This module records work. It does NOT run tools, scan targets, change case
permissions, authorize live testing, or submit reports.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import sqlite3
import stat
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

SCHEMA = "jarvis.bounty.research_sessions.r10e2"
ENVIRONMENT = "isolated_local_lab"
CASE_ID_RE = re.compile(r"^CASE-[A-Z0-9]{10,32}$")
SESSION_ID_RE = re.compile(r"^RS-[A-F0-9]{12}$")
OBSERVATION_KINDS = {"hypothesis", "observation", "test_result", "decision"}
OUTCOMES = {"inconclusive", "not_reproducible", "needs_validation", "validated_in_local_lab"}
MAX_EVIDENCE_BYTES = 64 * 1024 * 1024


class ResearchError(ValueError):
    """Safe user-facing error, never including secrets or evidence bodies."""


def default_database() -> Path:
    runtime = Path(os.environ.get("JARVIS_RUNTIME_ROOT", str(Path.home() / ".local/share/jarvis")))
    return runtime / "bounty_operations/r10e2_research.sqlite3"


def _timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _text(value: str, label: str, *, minimum: int = 1, maximum: int = 2000) -> str:
    if not isinstance(value, str):
        raise ResearchError(f"{label} must be a string")
    result = value.strip()
    if "\x00" in result or len(result) < minimum or len(result) > maximum:
        raise ResearchError(f"{label} must contain {minimum}-{maximum} printable characters")
    return result


def _case_lookup(case_id: str) -> dict[str, Any]:
    """Use the existing R10.0E1 case manager as the authority for case existence."""
    if not isinstance(case_id, str) or not CASE_ID_RE.fullmatch(case_id):
        raise ResearchError("Invalid case ID")
    from .case_manager_r100e1 import show_case
    try:
        response = show_case(case_id)
    except (ValueError, KeyError, sqlite3.Error) as exc:
        raise ResearchError("Case not found in R10.0E1") from exc
    case = response.get("case") if isinstance(response, dict) else None
    if not isinstance(case, dict) or case.get("id") != case_id:
        raise ResearchError("Case not found in R10.0E1")
    if not isinstance(case.get("handle"), str) or not case["handle"]:
        raise ResearchError("Case program handle is missing")
    if case.get("business_state") not in ("selected", "active", "investigating"):
        raise ResearchError("Case must be selected for research first")
    return case


def _prepare_private_path(path: Path) -> None:
    if path.is_symlink():
        raise ResearchError("Research database must not be a symbolic link")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    parent_mode = stat.S_IMODE(path.parent.stat().st_mode)
    if parent_mode & 0o077:
        raise ResearchError("Research database directory must be private (mode 700)")
    if not path.exists():
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        try:
            descriptor = os.open(path, flags, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(descriptor)
    if not path.is_file() or path.is_symlink():
        raise ResearchError("Research database path must be a regular file")
    if stat.S_IMODE(path.stat().st_mode) & 0o077:
        raise ResearchError("Research database file must be private (mode 600)")


@contextmanager
def _database(path: Path | None = None, *, writable: bool = True) -> Iterator[sqlite3.Connection]:
    location = path or default_database()
    if writable:
        _prepare_private_path(location)
        connection = sqlite3.connect(location, timeout=15)
    else:
        if not location.is_file() or location.is_symlink():
            raise ResearchError("Research database does not exist yet")
        connection = sqlite3.connect(location.resolve().as_uri() + "?mode=ro", uri=True, timeout=15)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys=ON")
    try:
        if writable:
            connection.executescript("""
            CREATE TABLE IF NOT EXISTS sessions (
                id TEXT PRIMARY KEY,
                case_id TEXT NOT NULL,
                program_handle TEXT NOT NULL,
                environment TEXT NOT NULL CHECK(environment = 'isolated_local_lab'),
                objective TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('open','closed')),
                opened_at TEXT NOT NULL,
                closed_at TEXT,
                outcome TEXT,
                summary TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_sessions_case ON sessions(case_id, opened_at);
            CREATE TABLE IF NOT EXISTS observations (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL REFERENCES sessions(id),
                kind TEXT NOT NULL,
                note TEXT NOT NULL,
                recorded_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS evidence (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL REFERENCES sessions(id),
                local_path TEXT NOT NULL,
                sha256 TEXT NOT NULL,
                size_bytes INTEGER NOT NULL,
                note TEXT NOT NULL,
                recorded_at TEXT NOT NULL,
                UNIQUE(session_id, local_path, sha256)
            );
            CREATE TABLE IF NOT EXISTS time_entries (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL REFERENCES sessions(id),
                minutes INTEGER NOT NULL CHECK(minutes BETWEEN 1 AND 720),
                description TEXT NOT NULL,
                recorded_at TEXT NOT NULL
            );
            """)
        yield connection
        if writable:
            connection.commit()
    except Exception:
        if writable:
            connection.rollback()
        raise
    finally:
        connection.close()


def _row(row: sqlite3.Row) -> dict[str, Any]:
    return dict(row)


def _validate_session(session_id: str, db: sqlite3.Connection, *, must_be_open: bool = False) -> dict[str, Any]:
    if not isinstance(session_id, str) or not SESSION_ID_RE.fullmatch(session_id):
        raise ResearchError("Invalid research session ID")
    row = db.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
    if row is None:
        raise ResearchError("Research session not found")
    session = _row(row)
    if must_be_open and session["status"] != "open":
        raise ResearchError("Research session is closed; records are immutable")
    return session


def open_session(case_id: str, objective: str, *, db_path: Path | None = None) -> dict[str, Any]:
    case = _case_lookup(case_id)
    if case.get("id") != case_id or not isinstance(case.get("handle"), str) or not case["handle"]:
        raise ResearchError("Case metadata is invalid")
    if case.get("business_state") not in ("selected", "active", "investigating"):
        raise ResearchError("Case must be selected for research first")
    objective = _text(objective, "Research objective", minimum=12, maximum=1000)
    now = _timestamp()
    for _ in range(3):
        session_id = "RS-" + secrets.token_hex(6).upper()
        try:
            with _database(db_path) as db:
                db.execute("""
                    INSERT INTO sessions
                      (id, case_id, program_handle, environment, objective, status, opened_at)
                    VALUES (?, ?, ?, ?, ?, 'open', ?)
                """, (session_id, case_id, case["handle"], ENVIRONMENT, objective, now))
            return {"schema": SCHEMA, "session_id": session_id, "case_id": case_id,
                    "status": "open", "environment": ENVIRONMENT,
                    "testing_authorized": False, "target_execution_enabled": False}
        except sqlite3.IntegrityError:
            continue
    raise ResearchError("Could not allocate a unique research session ID")


def add_observation(session_id: str, kind: str, note: str, *, db_path: Path | None = None) -> dict[str, Any]:
    if kind not in OBSERVATION_KINDS:
        raise ResearchError("Observation kind must be: " + ", ".join(sorted(OBSERVATION_KINDS)))
    note = _text(note, "Observation", maximum=4000)
    item_id = "OB-" + secrets.token_hex(6).upper()
    with _database(db_path) as db:
        _validate_session(session_id, db, must_be_open=True)
        db.execute("INSERT INTO observations VALUES (?, ?, ?, ?, ?)",
                   (item_id, session_id, kind, note, _timestamp()))
    return {"schema": SCHEMA, "observation_id": item_id, "session_id": session_id,
            "kind": kind, "testing_authorized": False}


def log_time(session_id: str, minutes: int, description: str, *, db_path: Path | None = None) -> dict[str, Any]:
    if isinstance(minutes, bool) or not isinstance(minutes, int) or not (1 <= minutes <= 720):
        raise ResearchError("Minutes must be an integer from 1 to 720")
    description = _text(description, "Time-entry description", maximum=1000)
    item_id = "TM-" + secrets.token_hex(6).upper()
    with _database(db_path) as db:
        _validate_session(session_id, db, must_be_open=True)
        db.execute("INSERT INTO time_entries VALUES (?, ?, ?, ?, ?)",
                   (item_id, session_id, minutes, description, _timestamp()))
    return {"schema": SCHEMA, "time_entry_id": item_id, "session_id": session_id, "minutes": minutes}


def attach_evidence(session_id: str, file_path: Path | str, note: str, *, db_path: Path | None = None) -> dict[str, Any]:
    note = _text(note, "Evidence description", maximum=1000)
    supplied = Path(file_path).expanduser()
    if supplied.is_symlink() or not supplied.is_file():
        raise ResearchError("Evidence must be an existing regular local file, not a symlink")
    file = supplied.resolve(strict=True)
    before = file.stat()
    if not stat.S_ISREG(before.st_mode) or before.st_size > MAX_EVIDENCE_BYTES:
        raise ResearchError("Evidence file must be regular and at most 64 MiB")
    digest = hashlib.sha256()
    with file.open("rb") as stream:
        while True:
            block = stream.read(1024 * 1024)
            if not block:
                break
            digest.update(block)
    after = file.stat()
    if before.st_size != after.st_size or before.st_mtime_ns != after.st_mtime_ns:
        raise ResearchError("Evidence changed while being hashed; retry")
    item_id = "EV-" + secrets.token_hex(6).upper()
    with _database(db_path) as db:
        _validate_session(session_id, db, must_be_open=True)
        if db.execute("""SELECT id FROM evidence
                         WHERE session_id=? AND local_path=? AND sha256=?""",
                      (session_id, str(file), digest.hexdigest())).fetchone():
            raise ResearchError("This evidence file and hash are already attached")
        db.execute("INSERT INTO evidence VALUES (?, ?, ?, ?, ?, ?, ?)",
                   (item_id, session_id, str(file), digest.hexdigest(), before.st_size,
                    note, _timestamp()))
    return {"schema": SCHEMA, "evidence_id": item_id, "session_id": session_id,
            "sha256": digest.hexdigest(), "size_bytes": before.st_size,
            "content_uploaded": False, "testing_authorized": False}


def close_session(session_id: str, outcome: str, summary: str, *, db_path: Path | None = None) -> dict[str, Any]:
    if outcome not in OUTCOMES:
        raise ResearchError("Outcome must be: " + ", ".join(sorted(OUTCOMES)))
    summary = _text(summary, "Session summary", minimum=12, maximum=4000)
    with _database(db_path) as db:
        _validate_session(session_id, db, must_be_open=True)
        db.execute("""UPDATE sessions
                      SET status='closed', closed_at=?, outcome=?, summary=?
                      WHERE id=? AND status='open'""",
                   (_timestamp(), outcome, summary, session_id))
    return {"schema": SCHEMA, "session_id": session_id, "status": "closed",
            "outcome": outcome, "testing_authorized": False}


def show_session(session_id: str, *, db_path: Path | None = None) -> dict[str, Any]:
    with _database(db_path, writable=False) as db:
        session = _validate_session(session_id, db)
        obs = [_row(x) for x in db.execute(
            "SELECT * FROM observations WHERE session_id=? ORDER BY recorded_at, rowid", (session_id,))]
        evidence = [_row(x) for x in db.execute(
            "SELECT * FROM evidence WHERE session_id=? ORDER BY recorded_at, rowid", (session_id,))]
        times = [_row(x) for x in db.execute(
            "SELECT * FROM time_entries WHERE session_id=? ORDER BY recorded_at, rowid", (session_id,))]
    return {"schema": SCHEMA, "session": session, "observations": obs,
            "evidence": evidence, "time_entries": times,
            "logged_minutes": sum(entry["minutes"] for entry in times),
            "testing_authorized": False, "target_execution_enabled": False,
            "report_submitted": False}


def list_sessions(case_id: str, *, db_path: Path | None = None) -> dict[str, Any]:
    if not isinstance(case_id, str) or not CASE_ID_RE.fullmatch(case_id):
        raise ResearchError("Invalid case ID")
    with _database(db_path, writable=False) as db:
        sessions = [_row(x) for x in db.execute(
            "SELECT * FROM sessions WHERE case_id=? ORDER BY opened_at DESC, rowid DESC", (case_id,))]
    return {"schema": SCHEMA, "case_id": case_id,
            "sessions": sessions, "testing_authorized": False}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="JARVIS offline local-lab research session ledger (no target execution)")
    command = parser.add_subparsers(dest="action", required=True)
    start = command.add_parser("open", help="Create an offline local-lab session")
    start.add_argument("--case", required=True)
    start.add_argument("--objective", required=True)
    note = command.add_parser("note", help="Record a hypothesis, observation, result, or decision")
    note.add_argument("--session", required=True)
    note.add_argument("--kind", required=True, choices=sorted(OBSERVATION_KINDS))
    note.add_argument("--text", required=True)
    clock = command.add_parser("time", help="Manually log minutes actually spent")
    clock.add_argument("--session", required=True)
    clock.add_argument("--minutes", required=True, type=int)
    clock.add_argument("--description", required=True)
    attach = command.add_parser("evidence", help="Hash and index one local evidence file; does not upload content")
    attach.add_argument("--session", required=True)
    attach.add_argument("--file", required=True)
    attach.add_argument("--note", required=True)
    close = command.add_parser("close", help="Close a session with an explicit outcome")
    close.add_argument("--session", required=True)
    close.add_argument("--outcome", required=True, choices=sorted(OUTCOMES))
    close.add_argument("--summary", required=True)
    show = command.add_parser("show")
    show.add_argument("--session", required=True)
    listing = command.add_parser("list")
    listing.add_argument("--case", required=True)
    args = parser.parse_args(argv)
    try:
        if args.action == "open":
            result = open_session(args.case, args.objective)
        elif args.action == "note":
            result = add_observation(args.session, args.kind, args.text)
        elif args.action == "time":
            result = log_time(args.session, args.minutes, args.description)
        elif args.action == "evidence":
            result = attach_evidence(args.session, args.file, args.note)
        elif args.action == "close":
            result = close_session(args.session, args.outcome, args.summary)
        elif args.action == "show":
            result = show_session(args.session)
        else:
            result = list_sessions(args.case)
    except (ResearchError, OSError, sqlite3.Error) as exc:
        parser.exit(1, "JARVIS research error: " + str(exc) + "\n")
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
