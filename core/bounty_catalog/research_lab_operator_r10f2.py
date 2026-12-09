"""R10F.2 Zephyrus-only WordPress lab operator.

This is strictly a local, human-invoked CLI. Never import or register it as an
HTTP router. Only a pinned WP-AUTH-002 source can be executed inside the owned,
internal Docker lab; it does not provide external target execution.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import ipaddress
import json
import os
import re
import secrets
import stat
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from . import research_lab_status_r10f1 as status_api
from . import research_sessions_r100e2 as ledger
from . import vault_paths_r10f3 as vault

SCHEMA = "jarvis.bounty.research_lab_operator.r10f2"
WP = "jarvis-wordfence-r3-wordpress-1"
DB = "jarvis-wordfence-r3-database-1"
NETWORK = "jarvis-wordfence-r3_research"
PROJECT = "jarvis-wordfence-r3"
PORTS = (22, 24802, 8000)
EXPERIMENTS = {"wp-auth-002": "wp-auth-002.php"}
MAX_REPORT_BYTES = 64 * 1024


class OperatorError(RuntimeError):
    """Safe user-facing error."""


def timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def private_state() -> Path:
    return Path.home() / ".local/state/jarvis/bounty_research_lab"


def lab_dir() -> Path:
    # Deliberately keep the guarded Compose launcher unchanged in this phase.
    return Path.home() / "Research/Wordfence/lab"


def _case_evidence_dir(case_id: str) -> Path:
    return vault.case_evidence_dir(case_id, "wordpress")


def _private_dir(path: Path) -> None:
    if path.is_symlink():
        raise OperatorError("Private state directory is a symlink")
    path.mkdir(parents=True, mode=0o700, exist_ok=True)
    if not path.is_dir() or path.is_symlink() or path.stat().st_uid != os.getuid():
        raise OperatorError("Private state directory ownership is invalid")
    os.chmod(path, 0o700)


def _private_json_write(path: Path, payload: dict) -> None:
    _private_dir(path.parent)
    fd, temporary = tempfile.mkstemp(prefix=".r10f2-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            json.dump(payload, fp, indent=2, sort_keys=True)
            fp.write("\n")
            fp.flush()
            os.fsync(fp.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def event(action: str, outcome: str, **fields: Any) -> None:
    """Small append-only operator audit; never holds raw stdout or secrets."""
    path = private_state() / "r10f2_events.jsonl"
    _private_dir(path.parent)
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags, 0o600)
    try:
        if stat.S_IMODE(os.fstat(fd).st_mode) & 0o077:
            raise OperatorError("Audit log permissions must be private")
        record = {"timestamp": timestamp(), "action": action, "outcome": outcome, **fields}
        os.write(fd, (json.dumps(record, sort_keys=True) + "\n").encode())
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def operator_lock() -> Iterator[None]:
    path = private_state() / ".operator.lock"
    _private_dir(path.parent)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise OperatorError("Another lab operator command is active") from exc
        yield
    finally:
        os.close(fd)


def verify_operator() -> None:
    if os.geteuid() == 0:
        raise OperatorError("Run as normal user, not root")
    dmi = Path("/sys/class/dmi/id/product_name")
    if not dmi.is_file() or not dmi.read_text().strip().startswith("ROG Zephyrus G16"):
        raise OperatorError("Refusing non-Zephyrus host")


def authenticate_sudo() -> None:
    subprocess.run(["sudo", "-v"], check=True, timeout=90)


def _docker_inspect(name: str) -> dict:
    doc = status_api._read_json_command(["docker", "inspect", name])
    return status_api._only_container(doc, name)


def _docker_network() -> dict:
    doc = status_api._read_json_command(["docker", "network", "inspect", NETWORK])
    return status_api._only_network(doc, NETWORK)


def _validate_identity(container: dict, service: str) -> None:
    if container.get("Config", {}).get("Labels", {}).get("com.docker.compose.project") != PROJECT:
        raise OperatorError("Unexpected Docker Compose project identity")
    if container.get("Config", {}).get("Labels", {}).get("com.docker.compose.service") != service:
        raise OperatorError("Unexpected Docker service identity")
    if container.get("HostConfig", {}).get("NetworkMode") != NETWORK:
        raise OperatorError("Unexpected Docker network membership")


def _network_gateway(network: dict) -> str:
    configs = network.get("IPAM", {}).get("Config")
    if not isinstance(configs, list) or len(configs) != 1 or not isinstance(configs[0], dict):
        raise OperatorError("Unexpected lab gateway configuration")
    value = configs[0].get("Gateway")
    try:
        ip = ipaddress.ip_address(value)
    except (ValueError, TypeError) as exc:
        raise OperatorError("No valid lab gateway") from exc
    if ip.version != 4 or not ip.is_private or ip.is_loopback or ip.is_link_local:
        raise OperatorError("Lab gateway is not a private IPv4 address")
    return str(ip)


# The probe runs the host's Python inside the container's network namespace,
# never on the public network. A refused TCP connect is *not* counted as proof
# of a firewall DROP rule; we insist on a blocked/timed-out path.
PROBE = """import errno,json,socket,sys
addr=sys.argv[1]
port=int(sys.argv[2])
s=socket.socket(socket.AF_INET,socket.SOCK_STREAM)
s.settimeout(1.5)
try:
    s.connect((addr,port))
    outcome='CONNECTED'
except socket.timeout:
    outcome='BLOCKED'
except OSError as exc:
    outcome='BLOCKED' if exc.errno in (errno.EACCES,errno.EPERM,errno.EHOSTUNREACH,errno.ENETUNREACH,errno.ETIMEDOUT) else 'NOT_PROVEN'
finally:
    s.close()
print(json.dumps({'outcome':outcome}))
sys.exit(0 if outcome=='BLOCKED' else 1)
"""


def _probe(port: int, pid: int, gateway: str) -> bool:
    # Fixed literal commands and fixed host-management ports only.
    cmd = ["sudo", "-n", "nsenter", "-t", str(pid), "-n", "/usr/bin/python3", "-c", PROBE, gateway, str(port)]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=8)
    if result.returncode != 0:
        return False
    try:
        return json.loads(result.stdout) == {"outcome": "BLOCKED"}
    except (ValueError, TypeError):
        return False


def live_gate(*, save: bool = True) -> dict:
    """Fresh 10 structural checks plus six host-service isolation probes."""
    doc = status_api.capture()  # fresh; never use read_snapshot() as a gate
    wp = _docker_inspect(WP)
    db = _docker_inspect(DB)
    _validate_identity(wp, "wordpress")
    _validate_identity(db, "database")
    network = _docker_network()
    gateway = _network_gateway(network)
    pid_map = {}
    for service, container in (("wordpress", wp), ("database", db)):
        pid = container.get("State", {}).get("Pid")
        if not isinstance(pid, int) or pid <= 1:
            raise OperatorError("Laboratory container has no running process")
        pid_map[service] = pid
    port_checks = {
        f"{service}:{port}": _probe(port, pid, gateway)
        for service, pid in pid_map.items() for port in PORTS
    }
    # Revalidate structural conditions after probes to reduce state-race window.
    final = status_api.capture()
    ready = bool(doc.get("ready_at_capture") and final.get("ready_at_capture") and all(port_checks.values()))
    if save:
        if ready:
            status_api.save_snapshot(final)
        else:
            _invalidate_snapshot()  # UI must not advertise a ready lab if host probes fail
    return {
        "schema": SCHEMA,
        "captured_at": timestamp(),
        "ready_for_owned_lab_execution": ready,
        "structural_checks": final.get("checks", {}),
        "host_isolation_probes": port_checks,
        "external_target_testing_authorized": False,
        "note": "Operator-initiated live verification, not a future authorization",
    }


def _invalidate_snapshot() -> None:
    doc = {
        "schema": status_api.SCHEMA,
        "captured_at": timestamp(),
        "checks": {name: False for name in status_api.CHECK_KEYS},
        "ready_at_capture": False,
        "external_target_testing_authorized": False,
        "lab_url_at_capture": None,
    }
    status_api.save_snapshot(doc)


def start_lab() -> dict:
    launcher = lab_dir() / "start-guarded.sh"
    if launcher.is_symlink() or not launcher.is_file() or not os.access(launcher, os.X_OK):
        raise OperatorError("Guarded launcher missing, unsafe, or not executable")
    result = subprocess.run([str(launcher)], timeout=240, check=False)
    if result.returncode:
        event("start", "launcher_failed", exit_code=result.returncode)
        _invalidate_snapshot()
        raise OperatorError("Guarded launcher failed; lab not declared ready")
    gate = live_gate()
    if not gate["ready_for_owned_lab_execution"]:
        event("start", "not_ready")
        _invalidate_snapshot()
        raise OperatorError("Guarded startup completed but fresh safety gate failed")
    event("start", "ready")
    return gate


def stop_lab() -> dict:
    wp, db = _docker_inspect(WP), _docker_inspect(DB)
    _validate_identity(wp, "wordpress")
    _validate_identity(db, "database")
    # Stop only these two verified containers. Do not rely on Compose .env or
    # recreate/delete a network, containers, or persistent database volumes.
    cmd = ["sudo", "-n", "docker", "--host", "unix:///var/run/docker.sock", "stop", WP, DB]
    result = subprocess.run(cmd, timeout=120, check=False)
    if result.returncode:
        event("stop", "failed", exit_code=result.returncode)
        raise OperatorError("Docker Compose stop failed")
    # Confirm actual stopped state, not just compose exit status.
    for service in (WP, DB):
        if _docker_inspect(service).get("State", {}).get("Running") is not False:
            raise OperatorError("Container still running after stop")
    _invalidate_snapshot()
    event("stop", "stopped")
    return {"schema": SCHEMA, "status": "stopped", "firewall_rules_removed": False,
            "external_target_testing_authorized": False}


def _script_path(name: str) -> Path:
    if name not in EXPERIMENTS:
        raise OperatorError("Experiment not on fixed allowlist")
    path = lab_dir() / EXPERIMENTS[name]
    if path.is_symlink() or not path.is_file():
        raise OperatorError("Allowlisted script missing or symbolic link")
    info = path.stat()
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o022:
        raise OperatorError("Experiment script has unsafe ownership or write permissions")
    return path


def _source_bytes(name: str) -> tuple[bytes, str]:
    path = _script_path(name)
    source = path.read_bytes()
    if not 100 <= len(source) <= 64 * 1024:
        raise OperatorError("Experiment source size outside expected limits")
    if not all(token in source for token in (
        b"WP-AUTH-002", b"wp_set_current_user($author)", b"$fixture_post_id", b"wp_delete_post",
        b"fixture_cleanup", b"rest_do_request")):
        raise OperatorError("Experiment source lacks expected R10F2 markers")
    return source, hashlib.sha256(source).hexdigest()


def _pins_path() -> Path:
    return private_state() / "experiment_pins_r10f2.json"


def _load_pins() -> dict:
    path = _pins_path()
    if path.is_symlink():
        raise OperatorError("Pins file is symlink")
    if not path.exists():
        return {}
    if stat.S_IMODE(path.stat().st_mode) & 0o077:
        raise OperatorError("Pinned manifest must be private (mode 600)")
    doc = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(doc, dict):
        raise OperatorError("Invalid pins manifest")
    return doc


def pin_experiment(name: str) -> dict:
    source, sha = _source_bytes(name)
    # Syntax check only, no execution.
    result = subprocess.run(["sudo", "-n", "docker", "exec", "-i", WP, "php", "-l"],
                            input=source, capture_output=True, timeout=20)
    if result.returncode:
        raise OperatorError("PHP lint failed; experiment not pinned")
    pins = _load_pins()
    pins[name] = {"sha256": sha, "pinned_at": timestamp()}
    _private_json_write(_pins_path(), pins)
    event("pin", "pinned", experiment=name, sha256=sha)
    return {"schema": SCHEMA, "experiment": name, "pinned_sha256": sha,
            "note": "Review the pinned local PHP source before running"}


def _validated_source(name: str) -> tuple[bytes, str]:
    source, sha = _source_bytes(name)
    pins = _load_pins()
    if pins.get(name, {}).get("sha256") != sha:
        raise OperatorError("Experiment source hash not pinned or changed; review and pin explicitly")
    return source, sha


# A fixture audit is deliberately independent of the experiment's cleanup flag.
# Only matching test names and IDs are emitted; no credentials or user emails.
FIXTURE_AUDIT = r'''<?php
$_SERVER['HTTP_HOST']='localhost';
$_SERVER['SERVER_NAME']='localhost';
$_SERVER['SERVER_PORT']='80';
$_SERVER['REQUEST_URI']='/';
$_SERVER['REQUEST_METHOD']='GET';
require '/var/www/html/wp-load.php';
global $wpdb;
$users=$wpdb->get_results("SELECT ID,user_login FROM {$wpdb->users} WHERE user_login LIKE 'jarvis_%'");
$posts=$wpdb->get_results("SELECT ID,post_title FROM {$wpdb->posts} WHERE post_title LIKE 'JARVIS fixture %' OR post_title LIKE 'Authorized %' OR post_title LIKE 'Unauthorized %'");
$ids=[];
foreach ($users as $u) { if (preg_match('/^jarvis_[a-f0-9]{12}$/',(string)$u->user_login)) $ids[]='user:'.(int)$u->ID; }
foreach ($posts as $p) { if (preg_match('/^(JARVIS fixture |Authorized |Unauthorized )[a-f0-9]{12}$/',(string)$p->post_title)) $ids[]='post:'.(int)$p->ID; }
echo json_encode($ids),PHP_EOL;
'''


def _fixture_audit() -> list[str]:
    result = subprocess.run(["sudo", "-n", "docker", "exec", "-i", WP, "php"],
                            input=FIXTURE_AUDIT, capture_output=True, text=True, timeout=25)
    if result.returncode != 0:
        raise OperatorError("Independent fixture audit failed")
    try:
        ids = json.loads(result.stdout)
    except ValueError as exc:
        raise OperatorError("Independent fixture audit returned invalid JSON") from exc
    if not isinstance(ids, list) or not all(isinstance(item, str) and
            re.fullmatch(r"(?:user|post):[0-9]+", item) for item in ids):
        raise OperatorError("Independent fixture audit returned invalid IDs")
    return sorted(ids)


def _report_details(result: subprocess.CompletedProcess[bytes]) -> dict:
    raw_out = result.stdout or b""
    details: dict[str, Any] = {
        "php_return_code": result.returncode,
        "stdout_sha256": hashlib.sha256(raw_out).hexdigest(),
        "stderr_sha256": hashlib.sha256(result.stderr or b"").hexdigest(),
        "stderr_bytes": len(result.stderr or b""),
        "report_valid": False,
    }
    if not 0 < len(raw_out) <= MAX_REPORT_BYTES:
        return details
    try:
        report = json.loads(raw_out)
    except (UnicodeError, ValueError):
        return details
    if not isinstance(report, dict) or report.get("experiment") != "WP-AUTH-002":
        return details
    allowed = ("experiment", "passed", "own_edit_status", "own_edit_persisted",
               "ownership_change_status", "response_code", "ownership_unchanged",
               "content_unchanged_after_denial", "fixture_cleanup")
    safe = {key: report[key] for key in allowed if key in report and
            (isinstance(report[key], (str, bool, int)) or report[key] is None)}
    if isinstance(safe.get("response_code"), str):
        safe["response_code"] = safe["response_code"][:80]
    details["report_valid"] = True
    details["report"] = safe
    return details


def _expected_pass(details: dict, clean_before: bool, clean_after: bool) -> bool:
    r = details.get("report", {})
    return (details.get("report_valid") is True and details.get("php_return_code") == 0 and
            r.get("passed") is True and r.get("own_edit_status") == 200 and
            r.get("own_edit_persisted") is True and
            r.get("ownership_change_status") == 403 and
            r.get("response_code") == "rest_cannot_edit_others" and
            r.get("ownership_unchanged") is True and
            r.get("content_unchanged_after_denial") is True and
            r.get("fixture_cleanup") is True and clean_before and clean_after)


def execute_experiment(name: str, session_id: str) -> dict:
    if name not in EXPERIMENTS:
        raise OperatorError("Only allowlisted owned-lab experiments are supported")
    if not ledger.SESSION_ID_RE.fullmatch(session_id):
        raise OperatorError("Invalid research session ID")
    session_doc = ledger.show_session(session_id)
    if session_doc["session"]["status"] != "open" or session_doc["session"]["environment"] != "isolated_local_lab":
        raise OperatorError("An open local laboratory research session is required")
    # Validate that this is a WordPress experiment, not a session for another program.
    if session_doc["session"].get("program_handle") != "wordpress":
        raise OperatorError("Session is not assigned to WordPress research")
    source, source_hash = _validated_source(name)
    gate = live_gate(save=True)
    if not gate["ready_for_owned_lab_execution"]:
        event("run", "gate_failed", experiment=name, session_id=session_id)
        raise OperatorError("Fresh structural/host-service safety gate failed")
    case_id = session_doc["session"].get("case_id")
    if not isinstance(case_id, str) or not ledger.CASE_ID_RE.fullmatch(case_id):
        raise OperatorError("Invalid case ID in research session")
    evidence_dir = _case_evidence_dir(case_id)
    _private_dir(evidence_dir)
    if _fixture_audit():
        raise OperatorError("Previous local test fixtures remain; audit and clean before executing")

    run_id = "LAB-" + secrets.token_hex(6).upper()
    result: subprocess.CompletedProcess[bytes] | None = None
    failed_reason: str | None = None
    try:
        result = subprocess.run(["sudo", "-n", "docker", "exec", "-i", WP, "php"],
                                input=source, capture_output=True, timeout=70)
    except subprocess.TimeoutExpired:
        failed_reason = "PHP experiment timed out"

    audit_after: list[str] | None = None
    try:
        audit_after = _fixture_audit()
    except (OperatorError, subprocess.TimeoutExpired):
        failed_reason = "Post-experiment fixture audit unavailable"
    # On a failed audit the experiment is inconclusive, never a success.
    details = _report_details(result) if result is not None else {"report_valid": False}
    passed = _expected_pass(details, True, audit_after == []) and failed_reason is None
    record = {
        "schema": SCHEMA,
        "run_id": run_id,
        "experiment": name,
        "session_id": session_id,
        "timestamp": timestamp(),
        "environment": "owned_isolated_local_lab",
        "external_target_testing_authorized": False,
        "experiment_sha256": source_hash,
        "preflight_structural_checks": gate["structural_checks"],
        "preflight_host_isolation_probes": gate["host_isolation_probes"],
        "results": details,
        "independent_fixture_cleanup": audit_after == [],
        "remaining_fixture_ids": audit_after,
        "passed": passed,
        "classification": "expected_control_enforced" if passed else "inconclusive_review_required",
        "error": failed_reason,
        "note": "This result is not a bounty finding or authorization for third-party testing",
    }
    file = evidence_dir / f"r10f2-{name}-{run_id}.json"
    _private_json_write(file, record)
    evidence = ledger.attach_evidence(session_id, file,
        f"R10F2 {name} {'PASSED expected control' if passed else 'INCONCLUSIVE'}; audit {run_id}")
    event("run", "passed" if passed else "inconclusive", experiment=name, session_id=session_id,
          evidence_id=evidence["evidence_id"], run_id=run_id)
    if passed:
        ledger.add_observation(session_id, "test_result", f"R10F2 {name} PASSED; "
            f"independent cleanup verified; evidence {evidence['evidence_id']}; "
            "expected local WordPress ownership control enforced; no vulnerability established")
    return {"schema": SCHEMA, "run_id": run_id, "passed": passed,
            "classification": record["classification"],
            "evidence_id": evidence["evidence_id"], "evidence_path": str(file),
            "independent_fixture_cleanup": record["independent_fixture_cleanup"],
            "remaining_fixture_ids": audit_after, "test_result": details.get("report", {}),
            "external_target_testing_authorized": False}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="R10F2 Zephyrus local-only guarded WordPress research operator")
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("status", help="Fresh lab safety gate (10 structural and 6 host probes)")
    actions.add_parser("start", help="Invoke guarded launcher, then independently verify")
    actions.add_parser("stop", help="Stop only the two known Docker Compose services")
    pin = actions.add_parser("pin", help="Explicitly hash and approve a fixed local experiment")
    pin.add_argument("experiment", choices=sorted(EXPERIMENTS))
    run = actions.add_parser("run", help="Run a pinned local experiment and attach sanitized evidence")
    run.add_argument("experiment", choices=sorted(EXPERIMENTS))
    run.add_argument("--session", required=True)
    args = parser.parse_args(argv)
    try:
        verify_operator()
        with operator_lock():
            authenticate_sudo()
            if args.action == "status":
                output = live_gate()
            elif args.action == "start":
                output = start_lab()
            elif args.action == "stop":
                output = stop_lab()
            elif args.action == "pin":
                output = pin_experiment(args.experiment)
            else:
                output = execute_experiment(args.experiment, args.session)
        print(json.dumps(output, indent=2))
        if args.action in ("start", "status"):
            return 0 if output["ready_for_owned_lab_execution"] else 2
        if args.action == "run":
            return 0 if output["passed"] else 2
        return 0
    except (OperatorError, ledger.ResearchError, ValueError, OSError, subprocess.SubprocessError) as exc:
        # An operational failure cannot leave the UI displaying a fresh green
        # snapshot. Do not rewrite snapshot on a failed pin operation.
        if args.action in ("status", "start", "run"):
            try:
                _invalidate_snapshot()
            except OSError:
                pass
        # Do not echo raw command stdout/stderr (possible secrets).
        print(f"R10F2 STOP: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
