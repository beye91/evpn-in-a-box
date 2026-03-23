#!/usr/bin/env python3
"""
EVPN Lab Lifecycle Orchestrator

Manages the complete startup and shutdown lifecycle of the EVPN fabric lab
running on Proxmox.  Handles resource-aware sequential VM boot, graceful
reverse-order shutdown, optional PBS backup, and scheduled self-updates.

Architecture
------------
  VM 102 (automation host) runs this script.  It SSHs to the Proxmox host
  to manage VMs 100 (Nexus Dashboard) and 101 (CML), then uses the CML API
  to manage lab nodes.

  STARTUP:  Proxmox SSH -> start ND -> gate HTTPS -> start CML -> gate HTTPS
            -> start nodes one-by-one with resource checks between each

  SHUTDOWN: CML API -> stop nodes (reverse) -> stop lab -> qm shutdown VMs
            -> optional vzdump backup to PBS

Subcommands
-----------
  startup   Resource-aware sequential boot of all VMs and CML nodes
  shutdown  Graceful reverse-order stop of nodes, lab, VMs
  update    Backup VM 102, apt upgrade, reboot if needed
  status    Display current orchestrator status

Usage
-----
  python orchestrator.py startup  [--dry-run] [--force] [--config PATH] [-v]
  python orchestrator.py shutdown [--backup] [--dry-run] [--config PATH] [-v]
  python orchestrator.py update   [--dry-run] [--config PATH] [-v]
  python orchestrator.py status   [--config PATH]
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from typing import Any, Optional

# ---------------------------------------------------------------------------
# Project root (where orchestrator.py lives)
# ---------------------------------------------------------------------------
PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))

# ---------------------------------------------------------------------------
# Logging setup
# ---------------------------------------------------------------------------
LOG_FORMAT = "%(asctime)s [%(levelname)-7s] %(name)s: %(message)s"
LOG_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

log = logging.getLogger("orchestrator")


def setup_logging(verbose: bool = False, log_dir: Optional[str] = None) -> None:
    """Configure logging to stdout and optionally to a rotating file."""
    level = logging.DEBUG if verbose else logging.INFO
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]

    if log_dir:
        try:
            os.makedirs(log_dir, exist_ok=True)
            log_file = os.path.join(log_dir, "orchestrator.log")
            from logging.handlers import RotatingFileHandler
            file_handler = RotatingFileHandler(
                log_file, maxBytes=10 * 1024 * 1024, backupCount=5,
            )
            file_handler.setFormatter(logging.Formatter(LOG_FORMAT, LOG_DATE_FORMAT))
            handlers.append(file_handler)
        except PermissionError:
            pass  # log dir not writable yet, journal only

    logging.basicConfig(
        level=level,
        format=LOG_FORMAT,
        datefmt=LOG_DATE_FORMAT,
        handlers=handlers,
    )
    logging.getLogger("paramiko").setLevel(logging.WARNING)
    logging.getLogger("urllib3").setLevel(logging.WARNING)


# ---------------------------------------------------------------------------
# Status tracking
# ---------------------------------------------------------------------------

class StatusTracker:
    """Write and read orchestrator status to a JSON file."""

    def __init__(self, status_file: str):
        self.status_file = status_file
        self._data: dict[str, Any] = {
            "phase": "idle",
            "action": None,
            "started_at": None,
            "completed_at": None,
            "components": {},
            "proxmox_resources": {},
            "error": None,
        }

    def update(self, **kwargs: Any) -> None:
        self._data.update(kwargs)
        self._write()

    def set_component(self, name: str, status: str, detail: str = "") -> None:
        self._data["components"][name] = {
            "status": status,
            "detail": detail,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        self._write()

    def _write(self) -> None:
        status_dir = os.path.dirname(self.status_file)
        if status_dir:
            try:
                os.makedirs(status_dir, exist_ok=True)
            except PermissionError:
                pass  # dir not writable, skip status write
        try:
            with open(self.status_file, "w") as f:
                json.dump(self._data, f, indent=2, default=str)
        except OSError as exc:
            log.debug("Could not write status file %s: %s", self.status_file, exc)

    def read(self) -> dict[str, Any]:
        if not os.path.exists(self.status_file):
            return {"error": f"Status file not found: {self.status_file}"}
        with open(self.status_file) as f:
            return json.load(f)


# ---------------------------------------------------------------------------
# Helper: elapsed time label
# ---------------------------------------------------------------------------

def _elapsed(start: float) -> str:
    seconds = int(time.monotonic() - start)
    if seconds < 60:
        return f"{seconds}s"
    return f"{seconds // 60}m {seconds % 60:02d}s"


# ---------------------------------------------------------------------------
# Node categorization
# ---------------------------------------------------------------------------

def _categorize_nodes(config: dict[str, Any], lab: Any) -> dict[str, list]:
    """Categorize CML lab nodes into infrastructure, spine, leaf, host groups.

    Returns a dict with keys: infrastructure, spines, leaves, hosts.
    Each value is a list of CML node objects.
    """
    switch_names = {sw["name"]: sw["role"] for sw in config["switches"]["nodes"]}
    host_names = {h["name"] for h in config.get("hosts", [])}

    categories: dict[str, list] = {
        "infrastructure": [],
        "spines": [],
        "leaves": [],
        "hosts": [],
    }

    for node in lab.nodes():
        node_def = getattr(node, "node_definition", "")
        label = node.label

        if node_def in ("external_connector", "unmanaged_switch"):
            categories["infrastructure"].append(node)
        elif label in switch_names:
            role = switch_names[label].lower()
            if role == "spine":
                categories["spines"].append(node)
            else:
                categories["leaves"].append(node)
        elif label in host_names or node_def == "alpine":
            categories["hosts"].append(node)
        else:
            # Unknown node type, treat as infrastructure
            categories["infrastructure"].append(node)

    for cat, nodes in categories.items():
        log.debug(
            "Category '%s': %s",
            cat,
            [n.label for n in nodes],
        )

    return categories


# ---------------------------------------------------------------------------
# ND readiness check (application-level, not just HTTPS)
# ---------------------------------------------------------------------------

def _wait_for_nd_ready(
    nd_host: str,
    username: str,
    password: str,
    timeout: int = 600,
    interval: int = 15,
) -> None:
    """Wait until Nexus Dashboard login API actually accepts credentials.

    The ND web server (nginx) comes up well before the application backend
    is ready.  This function polls the ND login endpoint until we get a
    successful authentication response, confirming the UI is truly usable.
    """
    import json as _json
    import ssl
    import urllib.request
    import urllib.error

    url = f"https://{nd_host}/login"
    deadline = time.monotonic() + timeout
    start = time.monotonic()
    attempt = 0

    ssl_ctx = ssl.create_default_context()
    ssl_ctx.check_hostname = False
    ssl_ctx.verify_mode = ssl.CERT_NONE

    payload = _json.dumps({
        "userName": username,
        "userPasswd": password,
        "domain": "local",
    }).encode("utf-8")

    log.info(
        "GATE: Waiting for ND login API at %s (timeout=%ds)...",
        nd_host, timeout,
    )

    while time.monotonic() < deadline:
        attempt += 1
        try:
            req = urllib.request.Request(
                url,
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(
                req, timeout=min(interval, 15), context=ssl_ctx,
            ) as resp:
                if resp.status == 200:
                    elapsed = _elapsed(start)
                    log.info(
                        "ND login API ready (HTTP 200) after %s (%d attempt(s))",
                        elapsed, attempt,
                    )
                    return

        except urllib.error.HTTPError as http_err:
            # 401 means the app is up but creds wrong (unlikely with real creds)
            # 502/503 means backend not ready yet
            if http_err.code in (401, 403):
                elapsed = _elapsed(start)
                log.info(
                    "ND login API responded (HTTP %d) after %s - app is ready",
                    http_err.code, elapsed,
                )
                return

        except Exception as exc:
            remaining = int(deadline - time.monotonic())
            log.debug(
                "ND login API not ready (attempt %d, %s: %s). "
                "Retrying in %ds (%ds remaining).",
                attempt, type(exc).__name__, exc, interval, max(remaining, 0),
            )

        sleep_secs = min(interval, max(0, int(deadline - time.monotonic())))
        if sleep_secs > 0:
            time.sleep(sleep_secs)

    raise TimeoutError(
        f"ND login API at {nd_host} did not become ready within {timeout}s "
        f"({attempt} attempt(s))"
    )


# ---------------------------------------------------------------------------
# STARTUP
# ---------------------------------------------------------------------------

def run_startup(
    config: dict[str, Any],
    dry_run: bool = False,
    force: bool = False,
) -> None:
    """Resource-aware sequential startup of VMs and CML nodes.

    Sequence:
      1. Wait for Proxmox SSH
      2. Start ND (VM 100), gate on HTTPS
      3. Start CML (VM 101), gate on HTTPS
      4. Resource check, start CML nodes one-by-one
      5. Restart MCP platform containers (CML MCP, ND MCP, LibreChat)
      6. Write status.json
    """
    orch_cfg = config.get("orchestrator", {})
    timeouts = orch_cfg.get("timeouts", {})
    thresholds = orch_cfg.get("resource_thresholds", {})
    status_file = orch_cfg.get("status_file", "/var/run/evpn-orchestrator/status.json")

    tracker = StatusTracker(status_file)
    tracker.update(
        phase="startup",
        action="startup",
        started_at=datetime.now(timezone.utc).isoformat(),
    )

    start_time = time.monotonic()

    nd_vm_id = config["nexus_dashboard"]["vm_id"]
    cml_vm_id = config["cml"]["vm_id"]
    nd_host = config["nexus_dashboard"]["management_ip"]
    cml_host = config["cml"]["host"]

    proxmox_ssh_timeout = timeouts.get("proxmox_ssh_timeout", 120)
    nd_boot_timeout = timeouts.get("nd_boot_timeout", 600)
    cml_boot_timeout = timeouts.get("cml_boot_timeout", 300)
    node_boot_timeout = timeouts.get("node_boot_timeout", 600)
    resource_wait_timeout = timeouts.get("resource_wait_timeout", 300)
    node_settle_seconds = thresholds.get("node_settle_seconds", 30)
    resource_check_interval = thresholds.get("resource_check_interval", 10)

    log.info("=" * 60)
    log.info("STARTUP: EVPN Lab Lifecycle Orchestrator")
    log.info("=" * 60)

    # ------------------------------------------------------------------
    # Step 1: Wait for Proxmox SSH
    # ------------------------------------------------------------------
    log.info("Step 1/5: Waiting for Proxmox SSH...")
    tracker.set_component("proxmox_ssh", "waiting")

    if dry_run:
        log.info("[DRY-RUN] Would wait for SSH to %s", config["proxmox"]["host"])
    else:
        from lib.wait_utils import wait_for_ssh
        wait_for_ssh(
            config["proxmox"]["host"],
            port=int(config["proxmox"].get("ssh_port", 22)),
            timeout=proxmox_ssh_timeout,
        )
    tracker.set_component("proxmox_ssh", "ready")

    # Open SSH for VM management
    ssh = None
    if not dry_run:
        from lib.proxmox_monitor import open_ssh
        ssh = open_ssh(config)

    try:
        # ------------------------------------------------------------------
        # Step 2: Start ND (VM 100) + GATE
        # ------------------------------------------------------------------
        log.info("Step 2/5: Starting Nexus Dashboard (VM %d)...", nd_vm_id)
        tracker.set_component(f"vm_{nd_vm_id}", "starting")

        if dry_run:
            log.info("[DRY-RUN] Would start VM %d and wait for login API at %s", nd_vm_id, nd_host)
        else:
            from lib.proxmox_monitor import start_vm
            start_vm(ssh, nd_vm_id)

            # Two-phase gate: first wait for HTTPS (nginx), then for login API (app)
            from lib.wait_utils import wait_for_https
            try:
                wait_for_https(nd_host, timeout=nd_boot_timeout)
            except TimeoutError as exc:
                tracker.set_component(f"vm_{nd_vm_id}", "timeout", str(exc))
                raise RuntimeError(
                    f"Nexus Dashboard at {nd_host} did not become reachable "
                    f"within {nd_boot_timeout}s"
                ) from exc

            # Now wait for the ND application to be fully ready (login API)
            nd_cfg = config["nexus_dashboard"]
            try:
                _wait_for_nd_ready(
                    nd_host,
                    username=nd_cfg["username"],
                    password=nd_cfg["password"],
                    timeout=nd_boot_timeout,
                )
            except TimeoutError as exc:
                tracker.set_component(f"vm_{nd_vm_id}", "timeout", str(exc))
                raise RuntimeError(
                    f"Nexus Dashboard login API at {nd_host} did not become ready "
                    f"within {nd_boot_timeout}s"
                ) from exc

        tracker.set_component(f"vm_{nd_vm_id}", "running")
        log.info("ND (VM %d) is up and login API validated", nd_vm_id)

        # ------------------------------------------------------------------
        # Step 3: Start CML (VM 101) + GATE
        # ------------------------------------------------------------------
        log.info("Step 3/5: Starting CML (VM %d)...", cml_vm_id)
        tracker.set_component(f"vm_{cml_vm_id}", "starting")

        if dry_run:
            log.info("[DRY-RUN] Would start VM %d and wait for HTTPS at %s", cml_vm_id, cml_host)
        else:
            from lib.proxmox_monitor import start_vm as start_vm_fn
            start_vm_fn(ssh, cml_vm_id)

            log.info(
                "GATE: Waiting for CML HTTPS at %s (timeout=%ds)...",
                cml_host, cml_boot_timeout,
            )
            try:
                wait_for_https(cml_host, timeout=cml_boot_timeout)
            except TimeoutError as exc:
                tracker.set_component(f"vm_{cml_vm_id}", "timeout", str(exc))
                raise RuntimeError(
                    f"CML at {cml_host} did not become reachable "
                    f"within {cml_boot_timeout}s"
                ) from exc

        tracker.set_component(f"vm_{cml_vm_id}", "running")
        log.info("CML (VM %d) is up and HTTPS validated", cml_vm_id)

        # ------------------------------------------------------------------
        # Step 4: Resource check
        # ------------------------------------------------------------------
        log.info("Step 4/5: Checking Proxmox resources...")

        if dry_run:
            log.info("[DRY-RUN] Would check resources on Proxmox")
        elif not force:
            from lib.proxmox_monitor import check_resources_ok, wait_for_resources
            ok, reason = check_resources_ok(ssh, thresholds)
            if not ok:
                log.info("Resources not yet available, waiting...")
                wait_for_resources(
                    ssh, thresholds,
                    timeout=resource_wait_timeout,
                    interval=resource_check_interval,
                )
            # Capture resource snapshot for status
            from lib.proxmox_monitor import get_proxmox_resources
            tracker.update(proxmox_resources=get_proxmox_resources(ssh))
        else:
            log.info("Resource checks skipped (--force)")

        # ------------------------------------------------------------------
        # Step 5: Start CML lab nodes
        # ------------------------------------------------------------------
        log.info("Step 5/5: Starting CML lab nodes...")
        tracker.set_component("cml_nodes", "starting")

        if dry_run:
            _startup_nodes_dry_run(config)
        else:
            _startup_nodes(
                config, ssh, tracker,
                node_boot_timeout=node_boot_timeout,
                node_settle_seconds=node_settle_seconds,
                thresholds=thresholds,
                force=force,
                resource_check_interval=resource_check_interval,
                resource_wait_timeout=resource_wait_timeout,
            )

        tracker.set_component("cml_nodes", "running")

        # ------------------------------------------------------------------
        # Step 6: Restart MCP platform containers
        # ------------------------------------------------------------------
        # LibreChat, CML MCP, and ND MCP only connect to their backends at
        # container startup.  If ND/CML were down when the containers started
        # (e.g. after a VM reboot), the MCP servers fail to initialize and
        # LibreChat shows 0 tools.  Restarting them now that ND and CML are
        # confirmed up ensures a clean connection.
        _restart_mcp_platform(config, tracker, dry_run)

    finally:
        if ssh:
            try:
                ssh.close()
            except Exception:
                pass

    elapsed = _elapsed(start_time)
    log.info("=" * 60)
    log.info("STARTUP COMPLETE in %s", elapsed)
    log.info("=" * 60)

    tracker.update(
        phase="running",
        completed_at=datetime.now(timezone.utc).isoformat(),
    )


def _restart_mcp_platform(
    config: dict[str, Any],
    tracker: StatusTracker,
    dry_run: bool = False,
) -> None:
    """Restart MCP platform containers so they reconnect to ND and CML.

    LibreChat and the MCP servers (CML MCP, ND MCP web API) only establish
    backend connections at container startup.  After an orchestrator startup
    the VMs are freshly booted, so these containers need a restart to pick
    up the now-available backends.

    Restart order: MCP servers first (so they connect to ND/CML), then
    LibreChat (so it discovers the MCP tools on init).
    """
    mcp_cfg = config.get("mcp_platform", {})
    containers = mcp_cfg.get("restart_containers", [
        "nexus-mcp-web-api",
        "cml-mcp",
        "librechat",
    ])

    log.info("Step 6/6: Restarting MCP platform containers...")

    if dry_run:
        log.info("[DRY-RUN] Would restart containers: %s", containers)
        return

    # Restart MCP backend servers first, then LibreChat last
    mcp_servers = [c for c in containers if c != "librechat"]
    librechat = [c for c in containers if c == "librechat"]

    for container in mcp_servers + librechat:
        try:
            log.info("Restarting container '%s'...", container)
            tracker.set_component(f"mcp_{container}", "restarting")
            result = subprocess.run(
                ["docker", "restart", container],
                capture_output=True, text=True, timeout=60,
            )
            if result.returncode == 0:
                log.info("Container '%s' restarted", container)
                tracker.set_component(f"mcp_{container}", "running")
            else:
                log.warning(
                    "Failed to restart '%s': %s",
                    container, result.stderr.strip(),
                )
                tracker.set_component(
                    f"mcp_{container}", "error", result.stderr.strip(),
                )
        except subprocess.TimeoutExpired:
            log.warning("Timeout restarting '%s'", container)
            tracker.set_component(f"mcp_{container}", "timeout")
        except Exception as exc:
            log.warning("Error restarting '%s': %s", container, exc)
            tracker.set_component(f"mcp_{container}", "error", str(exc))

    # Give LibreChat a moment to initialize and connect to MCP servers
    if librechat:
        log.info("Waiting 15s for LibreChat to initialize MCP connections...")
        time.sleep(15)

    log.info("MCP platform containers restarted")


def _startup_nodes_dry_run(config: dict[str, Any]) -> None:
    """Print what nodes would be started in dry-run mode."""
    start_order = ["infrastructure", "spines", "leaves", "hosts"]

    # Build the node lists from config
    switch_names = {sw["name"]: sw["role"] for sw in config["switches"]["nodes"]}
    host_names = [h["name"] for h in config.get("hosts", [])]

    log.info("[DRY-RUN] Node start order:")
    log.info("  Infrastructure: ext-conn, mgmt-sw")

    spines = [n for n, r in switch_names.items() if r.lower() == "spine"]
    leaves = [n for n, r in switch_names.items() if r.lower() == "leaf"]

    log.info("  Spines: %s", spines)
    log.info("  Leaves: %s", leaves)
    log.info("  Hosts: %s", host_names)
    log.info("[DRY-RUN] Resource check between each N9Kv node start")


def _startup_nodes(
    config: dict[str, Any],
    ssh: Any,
    tracker: StatusTracker,
    node_boot_timeout: int,
    node_settle_seconds: int,
    thresholds: dict[str, Any],
    force: bool,
    resource_check_interval: int,
    resource_wait_timeout: int,
) -> None:
    """Start CML lab nodes in order: infra -> spines -> leaves -> hosts."""
    from lib.cml_manager import get_cml_client

    lab_name = config["cml"]["lab_name"]

    # CML's nginx may return 502 while the API backend is still starting.
    # Retry the client connection until the API is actually ready.
    cml_api_timeout = config.get("orchestrator", {}).get(
        "timeouts", {}
    ).get("cml_api_timeout", 300)
    deadline = time.monotonic() + cml_api_timeout
    retry_interval = 15
    client = None

    while True:
        try:
            client = get_cml_client(config)
            break
        except Exception as exc:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError(
                    f"CML API not ready after {cml_api_timeout}s: {exc}"
                ) from exc
            log.warning(
                "CML API not ready (%s), retrying in %ds (%.0fs remaining)...",
                exc, retry_interval, remaining,
            )
            time.sleep(retry_interval)

    # Find the lab
    lab = None
    for l in client.all_labs():
        if l.title == lab_name:
            lab = l
            break

    if lab is None:
        log.warning("Lab '%s' not found in CML. Skipping node startup.", lab_name)
        tracker.set_component("cml_nodes", "skipped", "Lab not found")
        return

    # Ensure lab topology is synced before reading node states
    lab.sync(exclude_configurations=True)

    # Check lab state: if STOPPED or DEFINED_ON_CORE, we need to start the
    # lab first.  CML does not allow individual node.start() calls when the
    # lab is fully stopped.  Starting the lab brings all nodes up at once,
    # so we then wait for them to reach BOOTED sequentially with resource
    # checks in between.
    lab_state = lab.state()
    log.info("CML lab '%s' state: %s", lab_name, lab_state)

    if lab_state in ("STOPPED", "DEFINED_ON_CORE"):
        log.info("Lab is %s, starting lab (all nodes)...", lab_state)
        tracker.set_component("cml_lab", "starting")
        lab.start(wait=False)
        # Give CML a moment to begin node transitions
        time.sleep(10)
        lab.sync_states()
        tracker.set_component("cml_lab", "started")
        log.info("Lab start initiated, nodes are transitioning...")

    categories = _categorize_nodes(config, lab)
    start_order = ["infrastructure", "spines", "leaves", "hosts"]

    total_started = 0
    total_skipped = 0
    total_failed = 0

    for category in start_order:
        nodes = categories.get(category, [])
        if not nodes:
            continue

        log.info(
            "Starting %s nodes (%d): %s",
            category,
            len(nodes),
            [n.label for n in nodes],
        )

        for node in nodes:
            node_label = node.label

            try:
                state = node.state
                if state == "BOOTED":
                    log.info("Node '%s' already BOOTED, skipping", node_label)
                    total_skipped += 1
                    tracker.set_component(f"node_{node_label}", "running")
                    continue
            except Exception as exc:
                state = None
                log.warning("Could not read state of '%s': %s", node_label, exc)

            # Resource check before N9Kv nodes (not for infra/hosts)
            if category in ("spines", "leaves") and not force:
                try:
                    from lib.proxmox_monitor import wait_for_resources
                    wait_for_resources(
                        ssh, thresholds,
                        timeout=resource_wait_timeout,
                        interval=resource_check_interval,
                    )
                except TimeoutError:
                    log.warning(
                        "Resource threshold not met for '%s', starting anyway",
                        node_label,
                    )

            try:
                # If the node is already transitioning (STARTED) from
                # lab.start(), skip the individual start call and just
                # wait for BOOTED.
                if state not in ("STARTED", "BOOTED"):
                    log.info("Starting node '%s' (%s)...", node_label, category)
                    tracker.set_component(f"node_{node_label}", "starting")
                    node.start()
                else:
                    log.info(
                        "Node '%s' already in state '%s', waiting for BOOTED...",
                        node_label, state,
                    )
                    tracker.set_component(f"node_{node_label}", "starting")

                # Wait for BOOTED state (mainly for N9Kv nodes)
                if category in ("spines", "leaves"):
                    boot_deadline = time.monotonic() + node_boot_timeout
                    while time.monotonic() < boot_deadline:
                        try:
                            if node.state == "BOOTED":
                                break
                        except Exception:
                            pass
                        time.sleep(30)
                    else:
                        log.warning(
                            "Node '%s' did not reach BOOTED within %ds",
                            node_label, node_boot_timeout,
                        )
                        tracker.set_component(f"node_{node_label}", "timeout")
                        total_failed += 1
                        continue

                    # Settle time between N9Kv nodes
                    log.info(
                        "Node '%s' is BOOTED. Settling %ds before next...",
                        node_label, node_settle_seconds,
                    )
                    time.sleep(node_settle_seconds)

                tracker.set_component(f"node_{node_label}", "running")
                total_started += 1

            except Exception as exc:
                log.error("Failed to start node '%s': %s", node_label, exc)
                tracker.set_component(f"node_{node_label}", "error", str(exc))
                total_failed += 1

    log.info(
        "Node startup summary: %d started, %d skipped (already up), %d failed",
        total_started, total_skipped, total_failed,
    )


# ---------------------------------------------------------------------------
# SHUTDOWN
# ---------------------------------------------------------------------------

def run_shutdown(
    config: dict[str, Any],
    backup: bool = False,
    host: bool = False,
    dry_run: bool = False,
) -> None:
    """Graceful reverse-order shutdown of CML nodes, lab, VMs, and optionally the Proxmox host.

    Sequence:
      1. Connect to Proxmox SSH and CML API
      2. Stop CML nodes in reverse order (hosts -> leaves -> spines -> infra)
      3. Stop CML lab
      4. Stop VM 101 (CML)
      5. Stop VM 100 (ND)
      6. Optional: vzdump backup of VMs 100, 101, and self-backup of 102
      7. Optional (--host): shut down the Proxmox host (powers off everything)
    """
    orch_cfg = config.get("orchestrator", {})
    timeouts = orch_cfg.get("timeouts", {})
    backup_cfg = orch_cfg.get("backup", {})
    status_file = orch_cfg.get("status_file", "/var/run/evpn-orchestrator/status.json")

    tracker = StatusTracker(status_file)
    tracker.update(
        phase="shutdown",
        action="shutdown" if not backup else "shutdown+backup",
        started_at=datetime.now(timezone.utc).isoformat(),
    )

    start_time = time.monotonic()

    nd_vm_id = config["nexus_dashboard"]["vm_id"]
    cml_vm_id = config["cml"]["vm_id"]
    auto_vm_id = config["automation_host"]["vm_id"]
    vm_shutdown_timeout = timeouts.get("vm_shutdown_timeout", 120)

    log.info("=" * 60)
    log.info("SHUTDOWN: EVPN Lab Lifecycle Orchestrator")
    if backup:
        log.info("  Backup to PBS enabled after shutdown")
    if host:
        log.info("  Proxmox host shutdown enabled (full power off)")
    log.info("=" * 60)

    ssh = None
    if not dry_run:
        from lib.proxmox_monitor import open_ssh
        ssh = open_ssh(config)

    try:
        # ------------------------------------------------------------------
        # Step 1-2: Stop CML nodes in reverse order
        # ------------------------------------------------------------------
        log.info("Step 1/5: Stopping CML lab nodes (reverse order)...")
        tracker.set_component("cml_nodes", "stopping")

        if dry_run:
            _shutdown_nodes_dry_run(config)
        else:
            _shutdown_nodes(config, tracker)

        tracker.set_component("cml_nodes", "stopped")

        # ------------------------------------------------------------------
        # Step 3: Stop CML VM
        # ------------------------------------------------------------------
        log.info("Step 2/5: Stopping CML (VM %d)...", cml_vm_id)
        tracker.set_component(f"vm_{cml_vm_id}", "stopping")

        if dry_run:
            log.info("[DRY-RUN] Would qm shutdown %d", cml_vm_id)
        else:
            from lib.proxmox_monitor import stop_vm
            stop_vm(ssh, cml_vm_id, timeout=vm_shutdown_timeout)

        tracker.set_component(f"vm_{cml_vm_id}", "stopped")

        # ------------------------------------------------------------------
        # Step 4: Stop ND VM
        # ------------------------------------------------------------------
        log.info("Step 3/5: Stopping Nexus Dashboard (VM %d)...", nd_vm_id)
        tracker.set_component(f"vm_{nd_vm_id}", "stopping")

        if dry_run:
            log.info("[DRY-RUN] Would qm shutdown %d", nd_vm_id)
        else:
            from lib.proxmox_monitor import stop_vm as stop_vm_fn
            stop_vm_fn(ssh, nd_vm_id, timeout=vm_shutdown_timeout)

        tracker.set_component(f"vm_{nd_vm_id}", "stopped")

        # ------------------------------------------------------------------
        # Step 5: Optional backup
        # ------------------------------------------------------------------
        if backup:
            log.info("Step 4/5: Running PBS backup...")
            tracker.set_component("backup", "running")

            storage = backup_cfg.get("storage", "qnap-pbs")
            compress = backup_cfg.get("compress", "zstd")
            backup_timeout = timeouts.get("backup_timeout", 3600)
            backup_vms = backup_cfg.get("vms", [nd_vm_id, cml_vm_id, auto_vm_id])

            if dry_run:
                for vm_id in backup_vms:
                    log.info(
                        "[DRY-RUN] Would vzdump %d --storage %s --mode stop --compress %s",
                        vm_id, storage, compress,
                    )
                if auto_vm_id in backup_vms:
                    log.info("[DRY-RUN] VM %d self-backup + shutdown (detached)", auto_vm_id)
            else:
                from lib.proxmox_monitor import backup_vm, schedule_self_backup_and_shutdown

                # Backup VMs that are already stopped (sequential, no I/O contention)
                for vm_id in backup_vms:
                    if vm_id == auto_vm_id:
                        continue  # self-backup handled last
                    try:
                        log.info("Backing up VM %d to %s...", vm_id, storage)
                        tracker.set_component(f"backup_vm_{vm_id}", "running")
                        backup_vm(
                            ssh, vm_id,
                            storage=storage,
                            mode="stop",
                            compress=compress,
                            timeout=backup_timeout,
                        )
                        tracker.set_component(f"backup_vm_{vm_id}", "completed")
                    except Exception as exc:
                        log.error("Backup of VM %d failed: %s", vm_id, exc)
                        tracker.set_component(f"backup_vm_{vm_id}", "error", str(exc))

                # Self-backup: schedule detached on Proxmox
                if auto_vm_id in backup_vms:
                    try:
                        tracker.set_component(f"backup_vm_{auto_vm_id}", "scheduled")
                        schedule_self_backup_and_shutdown(
                            ssh, auto_vm_id,
                            storage=storage,
                            compress=compress,
                        )
                    except Exception as exc:
                        log.error("Self-backup scheduling failed: %s", exc)
                        tracker.set_component(f"backup_vm_{auto_vm_id}", "error", str(exc))

            tracker.set_component("backup", "completed")
        else:
            log.info("Step 4/5: No backup requested, skipping")

        # ------------------------------------------------------------------
        # Step 6: Optional Proxmox host shutdown
        # ------------------------------------------------------------------
        if host:
            log.info("Step 5/5: Shutting down Proxmox host...")
            tracker.set_component("proxmox_host", "shutting_down")

            if dry_run:
                log.info("[DRY-RUN] Would run 'shutdown -h +1' on Proxmox host")
                log.info("[DRY-RUN] This powers off the hypervisor and all VMs")
            else:
                from lib.proxmox_monitor import shutdown_host

                elapsed = _elapsed(start_time)
                tracker.update(
                    phase="host_shutdown",
                    completed_at=datetime.now(timezone.utc).isoformat(),
                )

                log.info("=" * 60)
                log.info("SHUTDOWN COMPLETE in %s", elapsed)
                log.info("Proxmox host will power off in ~1 minute.")
                log.info("VM 102 will go down with it.")
                log.info("=" * 60)

                shutdown_host(ssh, delay=1)
                # Script will lose connectivity shortly
                return
        else:
            log.info("Step 5/5: Proxmox host stays running (use --host to power off)")

    finally:
        if ssh:
            try:
                ssh.close()
            except Exception:
                pass

    elapsed = _elapsed(start_time)
    log.info("=" * 60)
    log.info("SHUTDOWN COMPLETE in %s", elapsed)
    log.info("=" * 60)

    tracker.update(
        phase="shutdown_complete",
        completed_at=datetime.now(timezone.utc).isoformat(),
    )


def _shutdown_nodes_dry_run(config: dict[str, Any]) -> None:
    """Print what nodes would be stopped in dry-run mode."""
    switch_names = {sw["name"]: sw["role"] for sw in config["switches"]["nodes"]}
    host_names = [h["name"] for h in config.get("hosts", [])]

    log.info("[DRY-RUN] Node stop order (reverse):")
    log.info("  Hosts: %s", host_names)

    leaves = [n for n, r in switch_names.items() if r.lower() == "leaf"]
    spines = [n for n, r in switch_names.items() if r.lower() == "spine"]

    log.info("  Leaves: %s", leaves)
    log.info("  Spines: %s", spines)
    log.info("  Infrastructure: ext-conn, mgmt-sw")
    log.info("[DRY-RUN] Then stop CML lab")


def _shutdown_nodes(config: dict[str, Any], tracker: StatusTracker) -> None:
    """Stop CML lab nodes in reverse order, then stop the lab."""
    from lib.cml_manager import get_cml_client

    lab_name = config["cml"]["lab_name"]

    try:
        client = get_cml_client(config)
    except Exception as exc:
        log.error("CML API connection failed: %s. Skipping node shutdown.", exc)
        tracker.set_component("cml_nodes", "error", f"CML auth failed: {exc}")
        return

    lab = None
    for l in client.all_labs():
        if l.title == lab_name:
            lab = l
            break

    if lab is None:
        log.warning("Lab '%s' not found. Skipping node shutdown.", lab_name)
        tracker.set_component("cml_nodes", "skipped", "Lab not found")
        return

    categories = _categorize_nodes(config, lab)

    # Reverse order: hosts -> leaves -> spines -> infrastructure
    stop_order = ["hosts", "leaves", "spines", "infrastructure"]

    for category in stop_order:
        nodes = categories.get(category, [])
        if not nodes:
            continue

        log.info(
            "Stopping %s nodes (%d): %s",
            category, len(nodes), [n.label for n in nodes],
        )

        for node in nodes:
            node_label = node.label
            try:
                state = node.state
                if state in ("STOPPED", "DEFINED_ON_CORE"):
                    log.info("Node '%s' already stopped, skipping", node_label)
                    continue
            except Exception:
                pass

            try:
                log.info("Stopping node '%s'...", node_label)
                tracker.set_component(f"node_{node_label}", "stopping")
                node.stop()

                # Wait for node to leave BOOTED state
                stop_deadline = time.monotonic() + 120
                while time.monotonic() < stop_deadline:
                    try:
                        if node.state != "BOOTED":
                            break
                    except Exception:
                        break
                    time.sleep(5)

                tracker.set_component(f"node_{node_label}", "stopped")
                log.info("Node '%s' stopped", node_label)

            except Exception as exc:
                log.error("Failed to stop node '%s': %s", node_label, exc)
                tracker.set_component(f"node_{node_label}", "error", str(exc))

    # Stop the lab itself
    try:
        lab_state = lab.state()
        if lab_state not in ("DEFINED_ON_CORE", "STOPPED"):
            log.info("Stopping CML lab '%s'...", lab_name)
            lab.stop()
            log.info("CML lab '%s' stopped", lab_name)
        else:
            log.info("CML lab '%s' already in state '%s'", lab_name, lab_state)
    except Exception as exc:
        log.error("Failed to stop CML lab: %s", exc)


# ---------------------------------------------------------------------------
# UPDATE
# ---------------------------------------------------------------------------

def run_update(
    config: dict[str, Any],
    dry_run: bool = False,
) -> None:
    """Backup VM 102, then apt update/upgrade, reboot if needed.

    Only updates the automation host (VM 102). ND and CML are Cisco
    appliances and should not be apt-upgraded.

    Sequence:
      1. Backup VM 102 via vzdump (snapshot mode, VM stays running)
      2. apt update + apt upgrade -y + apt autoremove -y
      3. If reboot required: reboot
    """
    orch_cfg = config.get("orchestrator", {})
    timeouts = orch_cfg.get("timeouts", {})
    backup_cfg = orch_cfg.get("backup", {})
    update_cfg = orch_cfg.get("update", {})
    status_file = orch_cfg.get("status_file", "/var/run/evpn-orchestrator/status.json")

    tracker = StatusTracker(status_file)
    tracker.update(
        phase="update",
        action="update",
        started_at=datetime.now(timezone.utc).isoformat(),
    )

    start_time = time.monotonic()
    auto_vm_id = config["automation_host"]["vm_id"]
    storage = backup_cfg.get("storage", "qnap-pbs")
    compress = backup_cfg.get("compress", "zstd")
    backup_timeout = timeouts.get("backup_timeout", 3600)
    backup_before = update_cfg.get("backup_before_update", True)
    auto_reboot = update_cfg.get("auto_reboot", True)

    log.info("=" * 60)
    log.info("UPDATE: Automation Host Self-Update")
    log.info("=" * 60)

    # ------------------------------------------------------------------
    # Step 1: Pre-update backup (snapshot mode, VM stays running)
    # ------------------------------------------------------------------
    if backup_before:
        log.info("Step 1/3: Backing up VM %d (snapshot mode)...", auto_vm_id)
        tracker.set_component("pre_update_backup", "running")

        if dry_run:
            log.info(
                "[DRY-RUN] Would vzdump %d --storage %s --mode snapshot --compress %s",
                auto_vm_id, storage, compress,
            )
        else:
            ssh = None
            try:
                from lib.proxmox_monitor import open_ssh, backup_vm
                ssh = open_ssh(config)
                backup_vm(
                    ssh, auto_vm_id,
                    storage=storage,
                    mode="snapshot",
                    compress=compress,
                    timeout=backup_timeout,
                )
                tracker.set_component("pre_update_backup", "completed")
            except Exception as exc:
                log.error("Pre-update backup failed: %s. Continuing with update.", exc)
                tracker.set_component("pre_update_backup", "error", str(exc))
            finally:
                if ssh:
                    try:
                        ssh.close()
                    except Exception:
                        pass
    else:
        log.info("Step 1/3: Pre-update backup skipped (disabled in config)")

    # ------------------------------------------------------------------
    # Step 2: apt update + upgrade
    # ------------------------------------------------------------------
    log.info("Step 2/3: Running apt update + upgrade...")
    tracker.set_component("apt_update", "running")

    apt_commands = [
        ("sudo apt update", "Updating package lists"),
        ("sudo apt upgrade -y", "Upgrading packages"),
        ("sudo apt autoremove -y", "Removing unused packages"),
    ]

    if dry_run:
        for cmd, desc in apt_commands:
            log.info("[DRY-RUN] Would run: %s (%s)", cmd, desc)
    else:
        for cmd, desc in apt_commands:
            log.info("%s: %s", desc, cmd)
            result = subprocess.run(
                cmd.split(),
                capture_output=True,
                text=True,
                timeout=1800,
            )
            if result.returncode != 0:
                log.error("%s failed (exit %d): %s", desc, result.returncode, result.stderr[:500])
                tracker.set_component("apt_update", "error", f"{desc} failed")
                tracker.update(
                    phase="update_failed",
                    completed_at=datetime.now(timezone.utc).isoformat(),
                    error=f"{desc} failed with exit code {result.returncode}",
                )
                return
            log.info("%s completed", desc)

    tracker.set_component("apt_update", "completed")

    # ------------------------------------------------------------------
    # Step 3: Reboot if needed
    # ------------------------------------------------------------------
    log.info("Step 3/3: Checking if reboot is required...")

    reboot_required = os.path.exists("/var/run/reboot-required")

    if reboot_required and auto_reboot:
        log.warning("Reboot required. Initiating reboot...")
        tracker.update(
            phase="rebooting",
            completed_at=datetime.now(timezone.utc).isoformat(),
        )
        tracker.set_component("reboot", "initiated")

        if dry_run:
            log.info("[DRY-RUN] Would run: sudo reboot")
        else:
            subprocess.run(["sudo", "reboot"])
    elif reboot_required:
        log.warning("Reboot required but auto_reboot is disabled. Please reboot manually.")
        tracker.set_component("reboot", "pending", "Manual reboot required")
    else:
        log.info("No reboot required")
        tracker.set_component("reboot", "not_needed")

    elapsed = _elapsed(start_time)
    log.info("=" * 60)
    log.info("UPDATE COMPLETE in %s", elapsed)
    log.info("=" * 60)

    tracker.update(
        phase="update_complete",
        completed_at=datetime.now(timezone.utc).isoformat(),
    )


# ---------------------------------------------------------------------------
# STATUS
# ---------------------------------------------------------------------------

def run_status(config: dict[str, Any]) -> None:
    """Read and display the current orchestrator status."""
    orch_cfg = config.get("orchestrator", {})
    status_file = orch_cfg.get("status_file", "/var/run/evpn-orchestrator/status.json")

    tracker = StatusTracker(status_file)
    data = tracker.read()

    if "error" in data and data.get("phase") is None:
        log.error(data["error"])
        return

    print(json.dumps(data, indent=2))

    # Summary
    phase = data.get("phase", "unknown")
    action = data.get("action", "unknown")
    started = data.get("started_at", "N/A")
    completed = data.get("completed_at", "N/A")

    print(f"\nPhase: {phase}")
    print(f"Action: {action}")
    print(f"Started: {started}")
    print(f"Completed: {completed}")

    components = data.get("components", {})
    if components:
        print(f"\nComponents ({len(components)}):")
        for name, info in sorted(components.items()):
            status = info.get("status", "unknown") if isinstance(info, dict) else info
            detail = info.get("detail", "") if isinstance(info, dict) else ""
            suffix = f" ({detail})" if detail else ""
            print(f"  {name}: {status}{suffix}")

    resources = data.get("proxmox_resources", {})
    if resources:
        print(f"\nProxmox Resources:")
        print(f"  Memory: {resources.get('available_memory_gb', '?')} GB available / {resources.get('total_memory_gb', '?')} GB total")
        print(f"  CPU: {resources.get('cpu_load_ratio', '?')} load ratio ({resources.get('cpu_cores', '?')} cores)")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="orchestrator.py",
        description="EVPN Lab Lifecycle Orchestrator",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
examples:
  %(prog)s startup                   Boot VMs and CML nodes in order
  %(prog)s startup --dry-run         Show what would happen
  %(prog)s startup --force           Skip resource checks
  %(prog)s shutdown                  Graceful shutdown (no backup)
  %(prog)s shutdown --backup         Shutdown + vzdump to PBS
  %(prog)s shutdown --host           Shutdown everything + power off Proxmox
  %(prog)s shutdown --backup --host  Backup, then power off entire lab
  %(prog)s shutdown --backup --dry-run  Show backup plan
  %(prog)s update                    Backup + apt upgrade + reboot if needed
  %(prog)s update --dry-run          Show update plan
  %(prog)s status                    Show current status
        """,
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    # startup
    sp = subparsers.add_parser("startup", help="Resource-aware sequential boot")
    sp.add_argument("--dry-run", action="store_true", help="Show plan without executing")
    sp.add_argument("--force", action="store_true", help="Skip resource threshold checks")
    sp.add_argument("--config", type=str, default=None, help="Path to config.yaml")
    sp.add_argument("-v", "--verbose", action="store_true", help="Debug logging")

    # shutdown
    sp = subparsers.add_parser("shutdown", help="Graceful reverse-order shutdown")
    sp.add_argument("--backup", action="store_true", help="Run vzdump after shutdown")
    sp.add_argument("--host", action="store_true", help="Also shut down the Proxmox host (full power off)")
    sp.add_argument("--dry-run", action="store_true", help="Show plan without executing")
    sp.add_argument("--config", type=str, default=None, help="Path to config.yaml")
    sp.add_argument("-v", "--verbose", action="store_true", help="Debug logging")

    # update
    sp = subparsers.add_parser("update", help="Self-update (backup + apt upgrade)")
    sp.add_argument("--dry-run", action="store_true", help="Show plan without executing")
    sp.add_argument("--config", type=str, default=None, help="Path to config.yaml")
    sp.add_argument("-v", "--verbose", action="store_true", help="Debug logging")

    # status
    sp = subparsers.add_parser("status", help="Display current status")
    sp.add_argument("--config", type=str, default=None, help="Path to config.yaml")
    sp.add_argument("-v", "--verbose", action="store_true", help="Debug logging")

    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()

    # Load config (need it before logging setup for log_dir)
    from lib.config_loader import ConfigError, get_config, reset_config_cache

    config_path = getattr(args, "config", None) or os.path.join(PROJECT_ROOT, "config.yaml")
    verbose = getattr(args, "verbose", False)

    try:
        reset_config_cache()
        config = get_config(config_path)
    except ConfigError as e:
        print(f"Configuration error: {e}", file=sys.stderr)
        sys.exit(1)

    orch_cfg = config.get("orchestrator", {})
    log_dir = orch_cfg.get("log_dir")
    setup_logging(verbose=verbose, log_dir=log_dir)

    log.info("EVPN Lab Lifecycle Orchestrator")
    log.info("Command: %s", args.command)

    try:
        if args.command == "startup":
            run_startup(config, dry_run=args.dry_run, force=args.force)
        elif args.command == "shutdown":
            run_shutdown(config, backup=args.backup, host=args.host, dry_run=args.dry_run)
        elif args.command == "update":
            run_update(config, dry_run=args.dry_run)
        elif args.command == "status":
            run_status(config)
    except KeyboardInterrupt:
        log.warning("Interrupted by user")
        sys.exit(130)
    except Exception as exc:
        log.error("Fatal error: %s", exc, exc_info=verbose)
        sys.exit(1)


if __name__ == "__main__":
    main()
