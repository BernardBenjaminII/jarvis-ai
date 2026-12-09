"""JARVIS R10.0E1: local, metadata-only research case intake.

No network, scanning, submission or testing authorization. A business selection
never constitutes scope approval. Catalog database is always opened read-only.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import vault_paths_r10f3 as vault

SCHEMA = "jarvis.bounty.case_manager.r10e1"
VALID_DECISIONS = ("selected", "hold", "rejected")


def root_path() -> Path:
    return Path(os.environ.get("JARVIS_RUNTIME_ROOT", str(Path.home() / ".local/share/jarvis")))


def catalog_path() -> Path:
    return root_path() / "bounty_catalog/r4.sqlite"


def cases_path() -> Path:
    return vault.cases_database()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _read_only(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise ValueError(f"Catalog unavailable: {path}")
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    return db


def current_programs(path: Path | None = None, minimum_programs: int = 100) -> tuple[str, dict[str, dict[str, Any]]]:
    """Use latest substantial completed HackerOne API snapshot, not an import."""
    with _read_only(path or catalog_path()) as db:
        run = db.execute(
            """SELECT r.id, COUNT(*) AS n FROM runs r
            JOIN observations o ON o.run = r.id
            WHERE r.status = 'complete' AND r.source = 'hackerone-api'
            GROUP BY r.id HAVING COUNT(*) >= ?
            ORDER BY r.finished DESC LIMIT 1""",
            (minimum_programs,),
        ).fetchone()
        if run is None:
            raise ValueError("No substantial complete HackerOne snapshot")
        records = db.execute(
            "SELECT handle, record FROM observations WHERE run = ? ORDER BY observed, rowid",
            (run["id"],),
        ).fetchall()
    result: dict[str, dict[str, Any]] = {}
    for row in records:
        try:
            record = json.loads(row["record"])
        except (ValueError, TypeError):
            continue
        if not isinstance(record, dict):
            continue
        if isinstance(record.get("record"), dict):
            record = record["record"]
        handle = row["handle"]
        if not isinstance(handle, str) or not handle:
            continue
        reward = record.get("reward_status")
        if reward not in ("paid", "no_bounty", "unknown"):
            reward = "unknown"
        submission = str(record.get("submission_state") or "unknown").lower()
        policy = record.get("policy_text")
        policy_hash = hashlib.sha256(policy.encode("utf-8")).hexdigest() if isinstance(policy, str) else None
        result[handle] = {
            "handle": handle,
            "name": str(record.get("name") or handle),
            "program_url": str(record.get("program_url") or ""),
            "reward_status": reward,
            "submission_state": submission,
            "policy_sha256": policy_hash,
            "source_updated_at": record.get("source_updated_at"),
            "catalog_testing_authorized": record.get("testing_authorized") is True,
        }
    return str(run["id"]), result


def shortlisted(handles: list[str], path: Path | None = None) -> dict[str, Any]:
    run, programs = current_programs(path)
    rows = []
    for handle in handles:
        data = programs.get(handle)
        if data is None:
            rows.append({"handle": handle, "status": "not_in_latest_snapshot"})
            continue
        status = ("candidate" if data["reward_status"] == "paid" and data["submission_state"] == "open" else "requires_review")
        rows.append({**data, "status": status, "scope_verified": False, "testing_authorized": False})
    return {"schema": SCHEMA, "catalog_run_id": run, "programs": rows,
            "current_scope_verified": False, "testing_authorized": False}


def _open_cases(path: Path | None = None) -> sqlite3.Connection:
    target = path or cases_path()
    parent = target.parent
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if parent.stat().st_mode & 0o077:
        raise ValueError(f"Case directory has insecure permissions: {parent}")
    if target.exists() and target.stat().st_mode & 0o077:
        raise ValueError(f"Case database has insecure permissions: {target}")
    connection = sqlite3.connect(target, timeout=10)
    os.chmod(target, 0o600)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.executescript("""
        CREATE TABLE IF NOT EXISTS cases (
            id TEXT PRIMARY KEY,
            handle TEXT NOT NULL UNIQUE,
            program_name TEXT NOT NULL,
            program_url TEXT NOT NULL,
            catalog_run_id TEXT NOT NULL,
            policy_sha256 TEXT,
            reward_status TEXT NOT NULL CHECK (reward_status = 'paid'),
            submission_state TEXT NOT NULL CHECK (submission_state = 'open'),
            business_state TEXT NOT NULL DEFAULT 'intake'
                CHECK (business_state IN ('intake','selected','hold','rejected')),
            scope_verified INTEGER NOT NULL DEFAULT 0 CHECK (scope_verified = 0),
            testing_authorized INTEGER NOT NULL DEFAULT 0 CHECK (testing_authorized = 0),
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS case_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            case_id TEXT NOT NULL REFERENCES cases(id),
            action TEXT NOT NULL,
            comment TEXT NOT NULL,
            happened_at TEXT NOT NULL
        );
    """)
    return connection


def create_case(handle: str, *, catalog: Path | None = None, cases: Path | None = None) -> dict[str, Any]:
    run, programs = current_programs(catalog)
    program = programs.get(handle)
    if program is None:
        raise ValueError("Program absent from latest complete catalog snapshot")
    if program["reward_status"] != "paid" or program["submission_state"] != "open":
        raise ValueError("Only paid/open programs qualify for initial case intake")
    case_id = "CASE-" + secrets.token_hex(6).upper()
    now = _now()
    with _open_cases(cases) as db:
        existing = db.execute("SELECT id FROM cases WHERE handle = ?", (handle,)).fetchone()
        if existing:
            raise ValueError(f"Case already exists for {handle}: {existing['id']}")
        db.execute("""INSERT INTO cases
            (id,handle,program_name,program_url,catalog_run_id,policy_sha256,
             reward_status,submission_state,created_at,updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (case_id,handle,program["name"],program["program_url"],run,
             program["policy_sha256"],"paid","open",now,now))
        db.execute("INSERT INTO case_events(case_id, action, comment, happened_at) VALUES (?,?,?,?)",
                   (case_id,"created","Intake only; no scope approval or testing authorization",now))
        if cases is None:
            vault.ensure_case_workspace(case_id, handle)
    return {"schema": SCHEMA, "case_id": case_id, "handle": handle,
            "business_state": "intake", "scope_verified": False,
            "testing_authorized": False, "catalog_run_id": run,
            "program_url": program["program_url"], "policy_sha256": program["policy_sha256"]}


def decide(case_id: str, decision: str, reason: str, *, cases: Path | None = None) -> dict[str, Any]:
    if decision not in VALID_DECISIONS:
        raise ValueError("Unknown business qualification decision")
    reason = reason.strip()
    if not 8 <= len(reason) <= 1000:
        raise ValueError("Reason must contain 8–1000 characters")
    with _open_cases(cases) as db:
        row = db.execute("SELECT id,handle FROM cases WHERE id=?", (case_id,)).fetchone()
        if not row:
            raise ValueError("Unknown case ID")
        now = _now()
        db.execute("UPDATE cases SET business_state=?, updated_at=? WHERE id=?",
                   (decision,now,case_id))
        db.execute("INSERT INTO case_events(case_id,action,comment,happened_at) VALUES(?,?,?,?)",
                   (case_id, f"business_{decision}",reason,now))
        return {"schema": SCHEMA, "case_id":case_id,"handle":row["handle"],
                "business_state":decision,"scope_verified":False,"testing_authorized":False}


def list_cases(*, cases: Path | None = None) -> dict[str, Any]:
    target = cases or cases_path()
    if not target.is_file():
        return {"schema":SCHEMA,"cases":[]}
    with _open_cases(target) as db:
        rows = [dict(x) for x in db.execute(
            "SELECT * FROM cases ORDER BY created_at DESC, id DESC").fetchall()]
    return {"schema": SCHEMA, "cases": rows}


def show_case(case_id: str, *, cases: Path | None = None) -> dict[str, Any]:
    target = cases or cases_path()
    if not target.is_file():
        raise ValueError("No cases database exists")
    with _open_cases(target) as db:
        row = db.execute("SELECT * FROM cases WHERE id=?", (case_id,)).fetchone()
        if not row:
            raise ValueError("Unknown case ID")
        events = [dict(x) for x in db.execute(
            "SELECT action,comment,happened_at FROM case_events WHERE case_id=? ORDER BY id",
            (case_id,)).fetchall()]
    return {"schema": SCHEMA,"case":dict(row),"history":events}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="R10.0E1 local-only bounty business case intake")
    parser.add_argument("--catalog-db",type=Path,default=None)
    parser.add_argument("--cases-db",type=Path,default=None)
    sub = parser.add_subparsers(dest="action",required=True)
    sp = sub.add_parser("shortlist",help="Read-only candidate metadata")
    sp.add_argument("handles",nargs="+",help="Program handles, in priority order")
    create = sub.add_parser("create",help="Create a non-authorized business intake case")
    create.add_argument("handle")
    choose = sub.add_parser("decide",help="Record a business decision, not testing authorization")
    choose.add_argument("case_id")
    choose.add_argument("decision",choices=VALID_DECISIONS)
    choose.add_argument("--reason",required=True)
    sub.add_parser("list",help="List existing cases")
    show = sub.add_parser("show",help="Inspect case and decision history")
    show.add_argument("case_id")
    args = parser.parse_args(argv)
    try:
        if args.action == "shortlist":
            output = shortlisted(args.handles,args.catalog_db)
        elif args.action == "create":
            output = create_case(args.handle,catalog=args.catalog_db,cases=args.cases_db)
        elif args.action == "decide":
            output = decide(args.case_id,args.decision,args.reason,cases=args.cases_db)
        elif args.action == "list":
            output = list_cases(cases=args.cases_db)
        else:
            output = show_case(args.case_id,cases=args.cases_db)
    except (ValueError,sqlite3.Error,OSError) as exc:
        parser.exit(1,f"Case manager error: {exc}\n")
    print(json.dumps(output,indent=2,ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
