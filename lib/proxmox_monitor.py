"""
proxmox_monitor.py - Proxmox resource monitoring, VM lifecycle, and backup.

Provides SSH-based functions for the lab orchestrator to monitor Proxmox host
resources, start/stop VMs, and trigger vzdump backups.  Reuses the SSH
connection pattern from ``lib.proxmox_prep`` (paramiko, key-based auth with
password fallback).

All host addresses, VM IDs, and credentials are read from the config dict
loaded from config.yaml.

Functions
---------
    get_proxmox_resources(ssh)
        Query available RAM and CPU load from the Proxmox host.

    get_vm_status(ssh, vm_id)
        Return the current status string for a VM ("running", "stopped", etc).

    start_vm(ssh, vm_id)
        Start a VM via ``qm start``.  Idempotent (skips if already running).

    stop_vm(ssh, vm_id, timeout)
        Graceful ``qm shutdown`` with forced ``qm stop`` fallback.

    wait_for_vm_stopped(ssh, vm_id, timeout)
        Poll ``qm status`` until the VM reaches "stopped".

    check_resources_ok(ssh, thresholds)
        Check whether available memory and CPU load meet thresholds.

    wait_for_resources(ssh, thresholds, timeout, interval)
        Block until resource thresholds are met or timeout fires.

    backup_vm(ssh, vm_id, storage, mode, compress)
        Run vzdump for a single VM and wait for completion.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Optional

import paramiko

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Internal SSH helpers (same pattern as proxmox_prep.py)
# ---------------------------------------------------------------------------

def open_ssh(config: dict[str, Any]) -> paramiko.SSHClient:
    """Open an SSH connection to the Proxmox host.

    Reads connection parameters from ``config['proxmox']``:
      - host, ssh_user, ssh_port (default 22)
      - ssh_key_path (optional), ssh_password (optional fallback)

    Returns:
        A connected and authenticated ``paramiko.SSHClient``.
    """
    host = config["proxmox"]["host"]
    user = config["proxmox"]["ssh_user"]
    port = int(config["proxmox"].get("ssh_port", 22))
    key_path = config["proxmox"].get("ssh_key_path")
    password = config["proxmox"].get("ssh_password")

    log.debug("Opening SSH to %s@%s:%d", user, host, port)

    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())

    connect_kwargs: dict[str, Any] = {
        "hostname": host,
        "port": port,
        "username": user,
        "timeout": 30,
    }

    if key_path:
        connect_kwargs["key_filename"] = key_path
    if password:
        connect_kwargs["password"] = password

    client.connect(**connect_kwargs)
    log.info("SSH session established to Proxmox host %s", host)
    return client


def exec_cmd(ssh: paramiko.SSHClient, command: str, timeout: int = 120) -> tuple[str, str, int]:
    """Execute a remote command and return (stdout, stderr, exit_code).

    Args:
        ssh:     An open paramiko SSH client.
        command: Shell command string to run on the remote host.
        timeout: Command execution timeout in seconds.

    Returns:
        Tuple of (stdout_text, stderr_text, exit_status_int).
    """
    log.debug("Remote exec: %s", command)
    _, stdout_fh, stderr_fh = ssh.exec_command(command, timeout=timeout)
    exit_code = stdout_fh.channel.recv_exit_status()
    stdout = stdout_fh.read().decode("utf-8", errors="replace").strip()
    stderr = stderr_fh.read().decode("utf-8", errors="replace").strip()
    if stdout:
        log.debug("  stdout: %s", stdout[:500])
    if stderr:
        log.debug("  stderr: %s", stderr[:500])
    return stdout, stderr, exit_code


# ---------------------------------------------------------------------------
# Resource monitoring
# ---------------------------------------------------------------------------

def get_proxmox_resources(ssh: paramiko.SSHClient) -> dict[str, Any]:
    """Query available RAM and CPU metrics from the Proxmox host.

    Returns a dict with:
      - available_memory_gb (float): available RAM in GB from ``free -b``
      - total_memory_gb (float): total RAM in GB
      - cpu_load_1m (float): 1-minute load average
      - cpu_cores (int): number of CPU cores
      - cpu_load_ratio (float): load_1m / cpu_cores
    """
    # Memory: parse "available" column from free -b
    stdout, _, rc = exec_cmd(ssh, "free -b | grep '^Mem:'")
    if rc != 0 or not stdout:
        raise RuntimeError("Failed to read memory info from Proxmox")

    # free -b output: Mem: total used free shared buff/cache available
    parts = stdout.split()
    if len(parts) < 7:
        raise RuntimeError(f"Unexpected free -b output: {stdout}")

    total_bytes = int(parts[1])
    available_bytes = int(parts[6])

    # CPU: load average + core count
    stdout, _, rc = exec_cmd(ssh, "cat /proc/loadavg")
    if rc != 0 or not stdout:
        raise RuntimeError("Failed to read load average from Proxmox")
    load_1m = float(stdout.split()[0])

    stdout, _, rc = exec_cmd(ssh, "nproc")
    if rc != 0 or not stdout:
        raise RuntimeError("Failed to read CPU core count from Proxmox")
    cpu_cores = int(stdout.strip())

    resources = {
        "available_memory_gb": round(available_bytes / (1024 ** 3), 2),
        "total_memory_gb": round(total_bytes / (1024 ** 3), 2),
        "cpu_load_1m": load_1m,
        "cpu_cores": cpu_cores,
        "cpu_load_ratio": round(load_1m / cpu_cores, 3) if cpu_cores > 0 else 0.0,
    }

    log.info(
        "Proxmox resources: %.1f GB available / %.1f GB total, "
        "load %.2f / %d cores (ratio %.3f)",
        resources["available_memory_gb"],
        resources["total_memory_gb"],
        resources["cpu_load_1m"],
        resources["cpu_cores"],
        resources["cpu_load_ratio"],
    )

    return resources


def check_resources_ok(
    ssh: paramiko.SSHClient,
    thresholds: dict[str, Any],
) -> tuple[bool, str]:
    """Check whether Proxmox resources meet the configured thresholds.

    Args:
        ssh:        Open SSH session to Proxmox.
        thresholds: Dict with ``min_available_memory_gb`` and ``max_cpu_load_ratio``.

    Returns:
        Tuple of (ok: bool, reason: str). If ok is False, reason describes
        which threshold was violated.
    """
    resources = get_proxmox_resources(ssh)

    min_mem = thresholds.get("min_available_memory_gb", 8)
    max_cpu = thresholds.get("max_cpu_load_ratio", 0.85)

    if resources["available_memory_gb"] < min_mem:
        reason = (
            f"Available memory {resources['available_memory_gb']:.1f} GB "
            f"< threshold {min_mem} GB"
        )
        log.warning("Resource check FAILED: %s", reason)
        return False, reason

    if resources["cpu_load_ratio"] > max_cpu:
        reason = (
            f"CPU load ratio {resources['cpu_load_ratio']:.3f} "
            f"> threshold {max_cpu}"
        )
        log.warning("Resource check FAILED: %s", reason)
        return False, reason

    log.info("Resource check PASSED")
    return True, "OK"


def wait_for_resources(
    ssh: paramiko.SSHClient,
    thresholds: dict[str, Any],
    timeout: int = 300,
    interval: int = 10,
) -> bool:
    """Block until Proxmox resource thresholds are met.

    Args:
        ssh:        Open SSH session to Proxmox.
        thresholds: Dict with min_available_memory_gb and max_cpu_load_ratio.
        timeout:    Maximum seconds to wait.
        interval:   Seconds between polls.

    Returns:
        True when thresholds are met.

    Raises:
        TimeoutError: If thresholds not met within timeout.
    """
    deadline = time.monotonic() + timeout
    start = time.monotonic()

    log.info(
        "Waiting for resources (min_mem=%.1f GB, max_cpu=%.2f, timeout=%ds)",
        thresholds.get("min_available_memory_gb", 8),
        thresholds.get("max_cpu_load_ratio", 0.85),
        timeout,
    )

    while time.monotonic() < deadline:
        ok, reason = check_resources_ok(ssh, thresholds)
        if ok:
            elapsed = int(time.monotonic() - start)
            log.info("Resources available after %ds", elapsed)
            return True

        remaining = int(deadline - time.monotonic())
        log.info("Resources not ready (%s). %ds remaining", reason, remaining)

        sleep_secs = min(interval, max(0, int(deadline - time.monotonic())))
        if sleep_secs > 0:
            time.sleep(sleep_secs)

    raise TimeoutError(
        f"Proxmox resources did not meet thresholds within {timeout}s. "
        f"Last check: {reason}"
    )


# ---------------------------------------------------------------------------
# VM lifecycle
# ---------------------------------------------------------------------------

def get_vm_status(ssh: paramiko.SSHClient, vm_id: int) -> str:
    """Return the current status of a Proxmox VM.

    Returns:
        Status string, e.g. "running", "stopped".
    """
    stdout, _, rc = exec_cmd(ssh, f"qm status {vm_id}")
    if rc != 0:
        raise RuntimeError(f"Failed to query status of VM {vm_id}")

    # Output format: "status: running" or "status: stopped"
    status = stdout.lower()
    if "running" in status:
        return "running"
    if "stopped" in status:
        return "stopped"
    return status


def start_vm(ssh: paramiko.SSHClient, vm_id: int) -> None:
    """Start a VM via qm start.  Idempotent: skips if already running.

    Args:
        ssh:   Open SSH session to Proxmox.
        vm_id: Proxmox VM ID.
    """
    status = get_vm_status(ssh, vm_id)
    if status == "running":
        log.info("VM %d is already running, skipping start", vm_id)
        return

    log.info("Starting VM %d", vm_id)
    _, stderr, rc = exec_cmd(ssh, f"qm start {vm_id}")
    if rc != 0:
        raise RuntimeError(f"qm start {vm_id} failed: {stderr}")
    log.info("VM %d start command issued", vm_id)


def wait_for_vm_stopped(
    ssh: paramiko.SSHClient,
    vm_id: int,
    timeout: int = 120,
) -> bool:
    """Poll qm status until the VM reaches "stopped".

    Returns:
        True when stopped.

    Raises:
        TimeoutError: If VM doesn't stop within timeout.
    """
    deadline = time.monotonic() + timeout
    log.info("Waiting up to %ds for VM %d to reach 'stopped'", timeout, vm_id)

    while time.monotonic() < deadline:
        status = get_vm_status(ssh, vm_id)
        if status == "stopped":
            log.info("VM %d is stopped", vm_id)
            return True
        time.sleep(10)

    raise TimeoutError(f"VM {vm_id} did not stop within {timeout}s")


def stop_vm(
    ssh: paramiko.SSHClient,
    vm_id: int,
    timeout: int = 120,
) -> None:
    """Gracefully shut down a VM, falling back to forced stop after timeout.

    Args:
        ssh:     Open SSH session to Proxmox.
        vm_id:   Proxmox VM ID.
        timeout: Seconds to wait for graceful shutdown before forcing.
    """
    status = get_vm_status(ssh, vm_id)
    if status == "stopped":
        log.info("VM %d is already stopped, skipping", vm_id)
        return

    log.info("Initiating graceful shutdown of VM %d", vm_id)
    _, stderr, rc = exec_cmd(ssh, f"qm shutdown {vm_id}")
    if rc != 0:
        log.warning(
            "qm shutdown %d failed (%s), falling back to qm stop",
            vm_id, stderr,
        )
        _, stderr, rc = exec_cmd(ssh, f"qm stop {vm_id}")
        if rc != 0:
            raise RuntimeError(f"qm stop {vm_id} also failed: {stderr}")

    try:
        wait_for_vm_stopped(ssh, vm_id, timeout)
    except TimeoutError:
        log.warning(
            "VM %d did not stop within %ds, forcing stop", vm_id, timeout
        )
        _, stderr, rc = exec_cmd(ssh, f"qm stop {vm_id}")
        if rc != 0:
            raise RuntimeError(f"qm stop {vm_id} failed: {stderr}")
        wait_for_vm_stopped(ssh, vm_id, timeout=60)


# ---------------------------------------------------------------------------
# Backup (vzdump to PBS)
# ---------------------------------------------------------------------------

def backup_vm(
    ssh: paramiko.SSHClient,
    vm_id: int,
    storage: str = "qnap-pbs",
    mode: str = "stop",
    compress: str = "zstd",
    timeout: int = 3600,
) -> None:
    """Run vzdump for a single VM and wait for completion.

    Args:
        ssh:      Open SSH session to Proxmox.
        vm_id:    Proxmox VM ID to back up.
        storage:  PBS storage ID (default: qnap-pbs).
        mode:     Backup mode (snapshot, stop, suspend). Default: stop.
        compress: Compression algorithm (zstd, gzip, lzo). Default: zstd.
        timeout:  Max seconds to wait for backup. Default: 3600.

    Raises:
        RuntimeError: If vzdump fails.
        TimeoutError: If backup doesn't complete within timeout.
    """
    cmd = f"vzdump {vm_id} --storage {storage} --mode {mode} --compress {compress}"
    log.info("Starting backup of VM %d: %s", vm_id, cmd)

    # vzdump can run for a long time, use the full timeout
    stdout, stderr, rc = exec_cmd(ssh, cmd, timeout=timeout)

    if rc != 0:
        raise RuntimeError(
            f"vzdump for VM {vm_id} failed (exit code {rc}): {stderr}"
        )

    log.info("Backup of VM %d completed successfully", vm_id)
    if stdout:
        # Log last few lines for verification
        lines = stdout.strip().splitlines()
        for line in lines[-5:]:
            log.info("  vzdump: %s", line)


def schedule_self_backup_and_shutdown(
    ssh: paramiko.SSHClient,
    vm_id: int,
    storage: str = "qnap-pbs",
    compress: str = "zstd",
) -> None:
    """Schedule a detached vzdump + shutdown for the current VM (self-backup).

    This runs on Proxmox as a detached process. vzdump's stop mode handles
    the VM lifecycle, and the appended qm shutdown keeps it off after backup.
    The orchestrator script exits immediately after scheduling.

    Args:
        ssh:      Open SSH session to Proxmox.
        vm_id:    VM ID of the orchestrator host (102).
        storage:  PBS storage ID.
        compress: Compression algorithm.
    """
    log_file = f"/var/log/vzdump-{vm_id}-selfbackup.log"
    cmd = (
        f"nohup bash -c 'vzdump {vm_id} --storage {storage} "
        f"--mode stop --compress {compress} "
        f"&& qm shutdown {vm_id}' "
        f"> {log_file} 2>&1 &"
    )

    log.info(
        "Scheduling self-backup + shutdown for VM %d (detached on Proxmox)",
        vm_id,
    )
    log.info("Backup log will be at: %s (on Proxmox host)", log_file)

    _, stderr, rc = exec_cmd(ssh, cmd)
    if rc != 0:
        raise RuntimeError(
            f"Failed to schedule self-backup for VM {vm_id}: {stderr}"
        )

    log.info(
        "Self-backup scheduled. Proxmox will handle vzdump + shutdown for VM %d",
        vm_id,
    )


def shutdown_host(ssh: paramiko.SSHClient, delay: int = 10) -> None:
    """Shut down the Proxmox host itself.

    Issues ``shutdown -h`` on the Proxmox host.  This will power off
    the hypervisor and all VMs with it (including the automation VM
    running this script).

    The delay gives the SSH command time to be sent before the
    connection drops.  The script will lose connectivity and should
    exit shortly after calling this.

    Args:
        ssh:   Open SSH session to Proxmox.
        delay: Minutes to delay shutdown (default 1 for safety). Use 0
               for immediate (the command still takes a few seconds).
    """
    log.warning(
        "Shutting down Proxmox host in +%d min. "
        "All VMs (including this one) will power off.",
        delay,
    )
    cmd = f"shutdown -h +{delay}"
    _, stderr, rc = exec_cmd(ssh, cmd, timeout=30)
    if rc != 0:
        raise RuntimeError(f"Proxmox host shutdown failed: {stderr}")
    log.info("Proxmox host shutdown scheduled (+%d min)", delay)
