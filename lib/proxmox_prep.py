"""
proxmox_prep.py - Phase 0a: Proxmox infrastructure preparation.

Idempotent functions that bring the Proxmox host into the required state
before CML and Nexus Dashboard are configured:

  1. Create the internal vmbr1 bridge (no physical uplink).
  2. Move the ND VM's fabric0 NIC (net2) from vmbr0 to vmbr1.
  3. Attach a second NIC (net1) to the CML VM on vmbr1.
  4. Restart the ND VM and wait until its management HTTPS endpoint is up.

Every host address, VM ID, MAC address, bridge name, and credential is read
from the *config* dict that is loaded from config.yaml — nothing is
hardcoded in this module.

SSH transport: paramiko with key-based auth (Proxmox root typically uses an
SSH key installed by the operator).  Password auth is supported as a fallback
if ``proxmox.ssh_password`` is present in config.
"""

from __future__ import annotations

import logging
import time
from typing import Any

import paramiko

from .wait_utils import wait_for_https

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Internal SSH helpers
# ---------------------------------------------------------------------------

def _open_ssh(config: dict[str, Any]) -> paramiko.SSHClient:
    """Open an SSH connection to the Proxmox host.

    Connection parameters are sourced exclusively from *config*:
      - config['proxmox']['host']       - target IP / hostname
      - config['proxmox']['ssh_user']   - login username
      - config['proxmox'].get('ssh_key_path')     - path to private key (optional)
      - config['proxmox'].get('ssh_password')     - password fallback (optional)
      - config['proxmox'].get('ssh_port', 22)     - port (default 22)

    Returns:
        A connected and authenticated ``paramiko.SSHClient`` instance.

    Raises:
        paramiko.SSHException: on authentication failure.
        OSError: if the host is unreachable.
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
    # If neither is provided, paramiko will fall back to the SSH agent /
    # ~/.ssh/id_* defaults — valid for most Proxmox root deployments.

    client.connect(**connect_kwargs)
    log.info("SSH session established to Proxmox host %s", host)
    return client


def _exec(ssh: paramiko.SSHClient, command: str) -> tuple[str, str, int]:
    """Execute a remote command and return (stdout, stderr, exit_code).

    Args:
        ssh:     An open paramiko SSH client.
        command: Shell command string to run on the remote host.

    Returns:
        Tuple of (stdout_text, stderr_text, exit_status_int).
    """
    log.debug("Remote exec: %s", command)
    _, stdout_fh, stderr_fh = ssh.exec_command(command, timeout=120)
    exit_code = stdout_fh.channel.recv_exit_status()
    stdout = stdout_fh.read().decode("utf-8", errors="replace").strip()
    stderr = stderr_fh.read().decode("utf-8", errors="replace").strip()
    if stdout:
        log.debug("  stdout: %s", stdout)
    if stderr:
        log.debug("  stderr: %s", stderr)
    return stdout, stderr, exit_code


# ---------------------------------------------------------------------------
# Phase 0a sub-steps
# ---------------------------------------------------------------------------

def create_vmbr1(ssh: paramiko.SSHClient, config: dict[str, Any]) -> None:
    """Create the internal vmbr1 Linux bridge on the Proxmox host if absent.

    The bridge is configured with:
      - bridge_ports none  (no physical uplink — internal VM-to-VM traffic only)
      - bridge_stp off
      - bridge_fd  0

    The bridge name is read from ``config['proxmox']['bridges']['data']`` so
    that it can be changed in config.yaml without touching this code.

    After appending the stanza, ``ifreload -a`` is called to activate the
    bridge without a full host reboot.

    Args:
        ssh:    Open SSH session to the Proxmox host.
        config: Parsed config.yaml as a nested dict.
    """
    bridge_name = config["proxmox"]["bridges"]["data"]
    interfaces_file = "/etc/network/interfaces"

    log.info("Checking whether bridge '%s' exists on Proxmox", bridge_name)

    stdout, _, _ = _exec(ssh, f"grep -qw 'iface {bridge_name}' {interfaces_file} && echo EXISTS || echo MISSING")

    if "EXISTS" in stdout:
        log.info("Bridge '%s' already present in %s — skipping creation",
                 bridge_name, interfaces_file)
        return

    log.info("Bridge '%s' not found — appending definition to %s",
             bridge_name, interfaces_file)

    # Build the stanza.  The heredoc uses 'EOF' with no leading spaces so
    # that it lands cleanly at column-0 inside the interfaces file.
    stanza = (
        f"\\nauto {bridge_name}\\n"
        f"iface {bridge_name} inet manual\\n"
        f"    bridge_ports none\\n"
        f"    bridge_stp off\\n"
        f"    bridge_fd 0\\n"
        f"    bridge_maxwait 0\\n"
    )
    append_cmd = f"printf '{stanza}' >> {interfaces_file}"
    _, stderr, exit_code = _exec(ssh, append_cmd)
    if exit_code != 0:
        raise RuntimeError(
            f"Failed to append vmbr1 stanza to {interfaces_file}: {stderr}"
        )

    log.info("Activating bridge '%s' with 'ifreload -a'", bridge_name)
    _, stderr, exit_code = _exec(ssh, "ifreload -a")
    if exit_code != 0:
        raise RuntimeError(f"'ifreload -a' failed: {stderr}")

    # Verify the bridge is now visible to the kernel.
    stdout, _, _ = _exec(ssh, f"ip link show {bridge_name}")
    if bridge_name not in stdout:
        raise RuntimeError(
            f"Bridge '{bridge_name}' not visible after ifreload. "
            f"Check /etc/network/interfaces manually."
        )

    log.info("Bridge '%s' created and activated successfully", bridge_name)


def move_nd_fabric0_to_vmbr1(ssh: paramiko.SSHClient, config: dict[str, Any]) -> None:
    """Move the ND VM's fabric0 NIC (net2) from its current bridge to vmbr1.

    Reads from config:
      - nexus_dashboard.vm_id                        - Proxmox VM ID
      - nexus_dashboard.interfaces.net2.mac          - MAC to preserve
      - proxmox.bridges.data                         - target bridge name

    The function is idempotent: if net2 is already on the target bridge the
    qm set command is skipped.

    Args:
        ssh:    Open SSH session to the Proxmox host.
        config: Parsed config.yaml as a nested dict.
    """
    vm_id = config["nexus_dashboard"]["vm_id"]
    net2_mac = config["nexus_dashboard"]["interfaces"]["net2"]["mac"]
    target_bridge = config["proxmox"]["bridges"]["data"]

    log.info("Checking ND VM %d net2 bridge assignment", vm_id)

    stdout, _, _ = _exec(ssh, f"qm config {vm_id}")
    if not stdout:
        raise RuntimeError(f"Could not retrieve config for VM {vm_id}")

    # Parse the net2 line, e.g.:
    #   net2: virtio=BC:24:11:0E:A3:EF,bridge=vmbr0,firewall=1
    net2_line = ""
    for line in stdout.splitlines():
        if line.startswith("net2:"):
            net2_line = line
            break

    if not net2_line:
        raise RuntimeError(
            f"VM {vm_id} has no net2 interface — check config.yaml vm_id."
        )

    log.debug("Current net2 config: %s", net2_line)

    if f"bridge={target_bridge}" in net2_line:
        log.info("ND VM %d net2 is already on bridge '%s' — skipping move",
                 vm_id, target_bridge)
        return

    log.info("Moving ND VM %d net2 (MAC %s) to bridge '%s'",
             vm_id, net2_mac, target_bridge)

    # Preserve the MAC exactly as stored in config so the ND initrd .link
    # files continue to match.
    cmd = f"qm set {vm_id} -net2 virtio={net2_mac},bridge={target_bridge}"
    _, stderr, exit_code = _exec(ssh, cmd)
    if exit_code != 0:
        raise RuntimeError(
            f"Failed to move ND net2 to {target_bridge}: {stderr}"
        )

    # Confirm the change took effect.
    stdout, _, _ = _exec(ssh, f"qm config {vm_id}")
    confirmed = any(
        line.startswith("net2:") and f"bridge={target_bridge}" in line
        for line in stdout.splitlines()
    )
    if not confirmed:
        raise RuntimeError(
            f"VM {vm_id} net2 bridge change not reflected in qm config output."
        )

    log.info("ND VM %d net2 successfully moved to bridge '%s'",
             vm_id, target_bridge)


def add_cml_nic_on_vmbr1(ssh: paramiko.SSHClient, config: dict[str, Any]) -> None:
    """Attach a second NIC (net1) to the CML VM on the internal data bridge.

    Reads from config:
      - cml.vm_id               - Proxmox VM ID for the CML appliance
      - proxmox.bridges.data    - bridge to attach (vmbr1)

    Idempotent: if net1 already exists in the VM config the function returns
    without making any change.

    Args:
        ssh:    Open SSH session to the Proxmox host.
        config: Parsed config.yaml as a nested dict.
    """
    vm_id = config["cml"]["vm_id"]
    target_bridge = config["proxmox"]["bridges"]["data"]

    log.info("Checking whether CML VM %d already has net1", vm_id)

    stdout, _, _ = _exec(ssh, f"qm config {vm_id}")
    if not stdout:
        raise RuntimeError(f"Could not retrieve config for CML VM {vm_id}")

    net1_line = next(
        (line for line in stdout.splitlines() if line.startswith("net1:")),
        None,
    )

    if net1_line is not None:
        log.info("CML VM %d already has net1 ('%s') — skipping NIC addition",
                 vm_id, net1_line.strip())
        return

    log.info("Adding net1 on bridge '%s' to CML VM %d", target_bridge, vm_id)

    # virtio without a specific MAC lets Proxmox auto-assign one.
    cmd = f"qm set {vm_id} -net1 virtio,bridge={target_bridge}"
    _, stderr, exit_code = _exec(ssh, cmd)
    if exit_code != 0:
        raise RuntimeError(
            f"Failed to add net1 to CML VM {vm_id}: {stderr}"
        )

    # Verify.
    stdout, _, _ = _exec(ssh, f"qm config {vm_id}")
    confirmed = any(
        line.startswith("net1:") and target_bridge in line
        for line in stdout.splitlines()
    )
    if not confirmed:
        raise RuntimeError(
            f"CML VM {vm_id} net1 addition not reflected in qm config output."
        )

    log.info("CML VM %d net1 added on bridge '%s' successfully",
             vm_id, target_bridge)


def restart_nd_vm(ssh: paramiko.SSHClient, config: dict[str, Any]) -> None:
    """Gracefully shut down and restart the ND VM, then wait for it to be up.

    The function:
      1. Issues ``qm shutdown`` and polls until the VM status is 'stopped'.
      2. Issues ``qm start``.
      3. Delegates to :func:`wait_utils.wait_for_https` to block until the ND
         management web UI returns an acceptable HTTP status.

    Wait parameters (timeout, poll interval) are read from
    ``config['nexus_dashboard']`` with sensible defaults so the caller can
    tune them in config.yaml:
      - nexus_dashboard.restart_timeout_seconds   (default 900)
      - nexus_dashboard.poll_interval_seconds     (default 20)

    Args:
        ssh:    Open SSH session to the Proxmox host.
        config: Parsed config.yaml as a nested dict.
    """
    vm_id = config["nexus_dashboard"]["vm_id"]
    nd_host = config["nexus_dashboard"]["management_ip"]
    nd_port = int(config["nexus_dashboard"].get("api_port", 443))
    restart_timeout = int(config["nexus_dashboard"].get("restart_timeout_seconds", 900))
    poll_interval = int(config["nexus_dashboard"].get("poll_interval_seconds", 20))
    shutdown_wait = int(config["nexus_dashboard"].get("shutdown_wait_seconds", 120))

    # Check if VM is already stopped
    status_out, _, _ = _exec(ssh, f"qm status {vm_id}")
    if "stopped" in status_out.lower():
        log.info("ND VM %d is already stopped", vm_id)
    else:
        log.info("Initiating graceful shutdown of ND VM %d", vm_id)
        _, stderr, exit_code = _exec(ssh, f"qm shutdown {vm_id}")
        if exit_code != 0:
            # Guest agent not available (common for ND), fall back to forced stop
            log.warning(
                "Graceful shutdown failed (no guest agent?): %s. "
                "Falling back to forced stop.", stderr.strip()
            )
            _, stderr, exit_code = _exec(ssh, f"qm stop {vm_id}")
            if exit_code != 0:
                raise RuntimeError(
                    f"qm stop for VM {vm_id} also failed: {stderr}"
                )

        log.info("Waiting up to %ds for ND VM %d to reach 'stopped' state",
                 shutdown_wait, vm_id)
        deadline = time.monotonic() + shutdown_wait
        while time.monotonic() < deadline:
            status_out, _, _ = _exec(ssh, f"qm status {vm_id}")
            if "stopped" in status_out.lower():
                log.info("ND VM %d is stopped", vm_id)
                break
            time.sleep(10)
        else:
            log.warning("ND VM %d did not stop within %ds — forcing stop",
                        vm_id, shutdown_wait)
            _exec(ssh, f"qm stop {vm_id}")

    log.info("Starting ND VM %d", vm_id)
    _, stderr, exit_code = _exec(ssh, f"qm start {vm_id}")
    if exit_code != 0:
        raise RuntimeError(f"qm start for VM {vm_id} failed: {stderr}")

    log.info("ND VM %d start command issued — waiting for HTTPS at %s:%d",
             vm_id, nd_host, nd_port)

    # wait_for_https raises TimeoutError on failure; True means reachable.
    # Signature: wait_for_https(host, port, timeout, interval, verify_tls, path)
    try:
        wait_for_https(
            nd_host,
            nd_port,
            restart_timeout,
            poll_interval,
        )
    except TimeoutError as exc:
        raise RuntimeError(
            f"Nexus Dashboard at {nd_host}:{nd_port} did not become reachable "
            f"within {restart_timeout}s after VM restart."
        ) from exc

    log.info("Nexus Dashboard at %s is reachable — Phase 0a restart complete",
             nd_host)


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def prepare_proxmox(config: dict[str, Any]) -> None:
    """Phase 0a main entry point — run all Proxmox prep steps in order.

    Steps executed:
      1. create_vmbr1          - idempotent bridge creation
      2. move_nd_fabric0_to_vmbr1 - wire ND fabric0 NIC to the data bridge
      3. add_cml_nic_on_vmbr1  - attach a second NIC to CML on the data bridge
      4. restart_nd_vm         - cycle ND to pick up the NIC change, wait for up

    The SSH connection is opened once and reused across all sub-steps to avoid
    repeated handshake overhead.  It is always closed in the finally block.

    Args:
        config: Parsed config.yaml dict (see config.example.yaml for schema).

    Raises:
        RuntimeError: if any sub-step fails.
        paramiko.SSHException: if the SSH connection to Proxmox cannot be
            established.
    """
    log.info("=== Phase 0a: Proxmox infrastructure preparation ===")

    ssh = _open_ssh(config)
    try:
        create_vmbr1(ssh, config)
        move_nd_fabric0_to_vmbr1(ssh, config)
        add_cml_nic_on_vmbr1(ssh, config)
        restart_nd_vm(ssh, config)
    finally:
        try:
            ssh.close()
            log.debug("Proxmox SSH session closed")
        except Exception:
            pass  # best-effort cleanup

    log.info("=== Phase 0a complete ===")
