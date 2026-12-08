"""R10F1: read-only, human-captured status of the owned WordPress lab.

The JARVIS HTTP process never runs Docker, nftables, sudo, or arbitrary shell
commands. This module's CLI capture command is run explicitly by the local
operator in a terminal; it reads fixed local resource names only.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import build_opener, ProxyHandler

SCHEMA = "jarvis.bounty.research_lab_status.r10f1"
WP_CONTAINER = "jarvis-wordfence-r3-wordpress-1"
DB_CONTAINER = "jarvis-wordfence-r3-database-1"
FIREWALL_TABLE = "jarvis_wordfence_guard"
FRESH_SECONDS = 300
CHECK_KEYS = (
    "zephyrus_host",
    "wordpress_running",
    "database_healthy",
    "network_internal",
    "network_bridge",
    "no_published_ports",
    "no_automatic_restart",
    "firewall_drop_rule",
    "wordpress_rest_http_200",
    "jarvis_health_http_200",
)


def snapshot_path() -> Path:
    return Path.home() / ".local/state/jarvis/bounty_research_lab/r10f1_status.json"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _read_json_command(args: list[str]) -> object:
    result = subprocess.run(
        ["sudo", "-n", *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=20,
    )
    return json.loads(result.stdout)


def _text_command(args: list[str]) -> str:
    result = subprocess.run(
        ["sudo", "-n", *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    )
    return result.stdout


def _get_200(url: str) -> bool:
    # Ignore all configured HTTP proxies: this is a local-only check.
    opener = build_opener(ProxyHandler({}))
    try:
        with opener.open(url, timeout=4) as response:
            return response.status == 200
    except (OSError, ValueError):
        return False


def _only_container(raw: object, expected: str) -> dict:
    if not isinstance(raw, list) or len(raw) != 1:
        raise ValueError(f"Docker did not return one {expected} object")
    entry = raw[0]
    if not isinstance(entry, dict) or entry.get("Name") != f"/{expected}":
        raise ValueError("Unexpected Docker container identity")
    return entry


def _only_network(raw: object, expected: str) -> dict:
    if not isinstance(raw, list) or len(raw) != 1:
        raise ValueError("Docker did not return one network object")
    entry = raw[0]
    if not isinstance(entry, dict) or entry.get("Name") != expected:
        raise ValueError("Unexpected Docker network identity")
    return entry


def _docker_bridge_identity(network: dict) -> str:
    """Resolve a dedicated Linux bridge via explicit option or Docker default.

    Docker's default user-defined bridge interface name is br-<network-id[:12]>.
    `com.docker.network.bridge.name` is optional and may be absent from inspect.
    Both paths still demand a conventional dedicated, 12-hex-digit bridge name.
    """
    options = network.get("Options") or {}
    if not isinstance(options, dict):
        raise RuntimeError("Unexpected Docker bridge options structure")
    configured = options.get("com.docker.network.bridge.name")
    if configured is not None:
        if not isinstance(configured, str) or not re.fullmatch(r"br-[a-f0-9]{12}", configured):
            raise RuntimeError("Invalid configured dedicated bridge identity")
        return configured
    network_id = network.get("Id")
    if not isinstance(network_id, str) or not re.fullmatch(r"[a-f0-9]{64}", network_id):
        raise RuntimeError("Cannot derive dedicated bridge identity from network ID")
    return "br-" + network_id[:12]


def _private_container_ip(container: dict, network: str) -> str | None:
    address = (
        container.get("NetworkSettings", {})
        .get("Networks", {})
        .get(network, {})
        .get("IPAddress")
    )
    if not isinstance(address, str):
        return None
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return None
    if not (ip.version == 4 and ip.is_private and not ip.is_loopback and not ip.is_link_local):
        return None
    return address


def _no_published_ports(container: dict) -> bool:
    return container.get("NetworkSettings", {}).get("Ports") == {}


def _restart_disabled(container: dict) -> bool:
    return container.get("HostConfig", {}).get("RestartPolicy", {}).get("Name") == "no"


def _firewall_matches(output: str, bridge: str) -> bool:
    # Verify both the input hook and a bridge-specific drop rule. Merely
    # finding an nft table would not establish any meaningful protection.
    return (
        bool(re.search(r"chain\s+laboratory_input\s*\{", output))
        and bool(re.search(r"hook\s+input\b", output))
        and any(
            f'iifname "{bridge}"' in line and re.search(r"\bdrop\b", line)
            for line in output.splitlines()
        )
    )


def capture() -> dict:
    """Capture structural readiness; never enables third-party target tests."""
    product_name = Path("/sys/class/dmi/id/product_name").read_text().strip()
    if not product_name.startswith("ROG Zephyrus G16"):
        raise RuntimeError("Refusing capture: this is not the expected Zephyrus G16 host")
    if os.geteuid() == 0:
        raise RuntimeError("Run as the normal user; sudo is used only for fixed inspections")

    # Authentication stays in the operator's terminal, not the web process.
    subprocess.run(["sudo", "-v"], check=True, timeout=60)

    wp = _only_container(
        _read_json_command(["docker", "inspect", WP_CONTAINER]), WP_CONTAINER
    )
    db = _only_container(
        _read_json_command(["docker", "inspect", DB_CONTAINER]), DB_CONTAINER
    )
    network_name = wp.get("HostConfig", {}).get("NetworkMode")
    if not isinstance(network_name, str) or network_name != "jarvis-wordfence-r3_research":
        raise RuntimeError("Unexpected WordPress network; no readiness claim made")
    network = _only_network(
        _read_json_command(["docker", "network", "inspect", network_name]),
        network_name,
    )
    bridge = _docker_bridge_identity(network)
    # Verify a real Linux bridge exists, not just a plausible Docker metadata name.
    if not (Path("/sys/class/net") / bridge / "bridge").is_dir():
        raise RuntimeError("Dedicated Docker bridge interface not present")

    firewall_output = ""
    try:
        firewall_output = _text_command(["nft", "list", "table", "inet", FIREWALL_TABLE])
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        pass

    ip = _private_container_ip(wp, network_name)
    checks = {
        "zephyrus_host": True,
        "wordpress_running": wp.get("State", {}).get("Running") is True,
        "database_healthy": (
            db.get("State", {}).get("Running") is True
            and db.get("State", {}).get("Health", {}).get("Status") == "healthy"
        ),
        "network_internal": network.get("Internal") is True,
        "network_bridge": network.get("Driver") == "bridge",
        "no_published_ports": _no_published_ports(wp) and _no_published_ports(db),
        "no_automatic_restart": _restart_disabled(wp) and _restart_disabled(db),
        "firewall_drop_rule": _firewall_matches(firewall_output, bridge),
        "wordpress_rest_http_200": (
            bool(ip) and _get_200(f"http://{ip}/wp-json/")
        ),
        "jarvis_health_http_200": _get_200("http://127.0.0.1:8000/health"),
    }
    assert tuple(checks.keys()) == CHECK_KEYS
    status = {
        "schema": SCHEMA,
        "captured_at": _now().isoformat(),
        "scope": "owned_isolated_local_lab_only",
        "checks": checks,
        "ready_at_capture": all(checks.values()),
        "lab_url_at_capture": f"http://{ip}" if ip else None,
        "external_target_testing_authorized": False,
        "capture_kind": "operator_initiated_read_only_snapshot",
        "limitations": "Not a live guarantee; does not repeat the launcher's six host-port probes",
    }
    return status


def save_snapshot(payload: dict, path: Path | None = None) -> Path:
    path = path or snapshot_path()
    parent = path.parent
    parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    os.chmod(parent, 0o700)
    fd, temporary = tempfile.mkstemp(prefix=".r10f1-", dir=str(parent))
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
    return path


def read_snapshot(path: Path | None = None, now: datetime | None = None) -> dict:
    """Status for the read-only API. Never reports stale state as ready."""
    path = path or snapshot_path()
    empty = {
        "schema": SCHEMA,
        "state": "not_captured",
        "ready_for_local_research": False,
        "captured_at": None,
        "age_seconds": None,
        "checks": {},
        "lab_url_at_capture": None,
        "external_target_testing_authorized": False,
        "note": "Run the operator CLI capture command on Zephyrus to inspect the lab",
    }
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        if doc.get("schema") != SCHEMA:
            raise ValueError("Unexpected schema")
        if doc.get("external_target_testing_authorized") is not False:
            raise ValueError("Invalid authorization field")
        checks = doc["checks"]
        if not isinstance(checks, dict) or set(checks) != set(CHECK_KEYS):
            raise ValueError("Incomplete readiness checks")
        if not all(type(v) is bool for v in checks.values()):
            raise ValueError("Non-boolean readiness check")
        capture_time = datetime.fromisoformat(doc["captured_at"])
        if capture_time.tzinfo is None:
            raise ValueError("Naive capture timestamp")
        current = now or _now()
        age = (current - capture_time).total_seconds()
        if age < -30:
            raise ValueError("Snapshot timestamp is in the future")
        fresh = age <= FRESH_SECONDS
        captured_ready = doc.get("ready_at_capture") is True and all(checks.values())
        state = "ready_snapshot" if fresh and captured_ready else (
            "not_ready_snapshot" if fresh else "stale"
        )
        return {
            "schema": SCHEMA,
            "state": state,
            "ready_for_local_research": bool(fresh and captured_ready),
            "captured_at": doc["captured_at"],
            "age_seconds": max(0, round(age)),
            "checks": checks,
            "lab_url_at_capture": doc.get("lab_url_at_capture"),
            "external_target_testing_authorized": False,
            "note": "Historical operator snapshot, not a live safety authorization",
        }
    except FileNotFoundError:
        return empty
    except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError):
        return {**empty, "state": "invalid_snapshot", "note": "Snapshot missing or invalid; recapture locally"}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Operator-captured WordPress lab status (R10F1)")
    parser.add_argument("action", choices=("capture", "show"))
    args = parser.parse_args(argv)
    if args.action == "show":
        print(json.dumps(read_snapshot(), indent=2))
        return 0
    try:
        result = capture()
        path = save_snapshot(result)
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        print(f"R10F1 capture failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(read_snapshot(path), indent=2))
    print(f"Snapshot: {path}")
    return 0 if result["ready_at_capture"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
