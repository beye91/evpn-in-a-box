"""
cml_bridge.py - Phase 0b: CML bridge1 setup.

Creates a Linux bridge called ``bridge1`` inside the CML virtual appliance
and attaches the newly added second NIC (the one NOT already enslaved to
``bridge0``) to it.  This bridge carries the switch management plane traffic
between CML-hosted N9Kv nodes and the Nexus Dashboard fabric0 interface.

Design notes
------------
* bridge1 is intentionally non-persistent across CML reboots (CML manages
  its own bridge0 via its platform services; bridge1 is a lab-time overlay).
  The function is therefore safe to call at the start of every deployer run.
* All SSH parameters come from the *config* dict — nothing is hardcoded.
* Password-based auth is used because CML's sysadmin account does not expose
  key-based SSH in the default appliance configuration.
* Every public function is idempotent: it checks current state before
  issuing any modifying command.
"""

from __future__ import annotations

import logging
import re
from typing import Any

import paramiko

log = logging.getLogger(__name__)

# Name of the bridge that CML creates for its own external connectivity.
# Kept as a module-level constant because it is a CML appliance implementation
# detail, not something operators configure.
_CML_PRIMARY_BRIDGE = "bridge0"


# ---------------------------------------------------------------------------
# Internal SSH helpers
# ---------------------------------------------------------------------------

def _open_ssh(config: dict[str, Any]) -> paramiko.SSHClient:
    """Open an SSH connection to the CML appliance (password auth).

    Connection parameters sourced from config:
      - config['cml']['host']             - IP / hostname
      - config['cml']['console_user']     - SSH username (typically sysadmin)
      - config['cml']['console_password'] - SSH password
      - config['cml'].get('ssh_port', 22) - TCP port (default 22)

    Returns:
        A connected and authenticated ``paramiko.SSHClient``.

    Raises:
        paramiko.AuthenticationException: on bad credentials.
        OSError: if the host is unreachable.
    """
    host = config["cml"]["host"]
    user = config["cml"]["console_user"]
    password = config["cml"]["console_password"]
    port = int(config["cml"].get("ssh_port", 22))

    log.debug("Opening SSH to CML %s@%s:%d", user, host, port)

    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    client.connect(
        hostname=host,
        port=port,
        username=user,
        password=password,
        timeout=30,
        look_for_keys=False,     # password-only; skip agent / key files
        allow_agent=False,
    )
    log.info("SSH session established to CML host %s", host)
    return client


def _exec(
    ssh: paramiko.SSHClient,
    command: str,
    *,
    sudo: bool = False,
    sudo_password: str = "",
    timeout: int = 60,
) -> tuple[str, str, int]:
    """Execute a remote command and return (stdout, stderr, exit_code).

    When *sudo* is True the command is wrapped with ``sudo -S`` and the
    password is fed to stdin.  CML's sysadmin account requires sudo for
    network-level commands.

    Args:
        ssh:           Open paramiko SSH client.
        command:       Shell command to run.
        sudo:          If True, prefix with ``sudo -S``.
        sudo_password: Password to feed to sudo via stdin.
        timeout:       Command execution timeout in seconds.

    Returns:
        Tuple of (stdout_text, stderr_text, exit_status_int).
    """
    if sudo:
        full_cmd = f"echo '{sudo_password}' | sudo -S -p '' {command}"
    else:
        full_cmd = command

    log.debug("CML remote exec: %s", command)  # do NOT log the sudo form with password

    stdin_fh, stdout_fh, stderr_fh = ssh.exec_command(full_cmd, timeout=timeout)
    stdin_fh.close()

    exit_code = stdout_fh.channel.recv_exit_status()
    stdout = stdout_fh.read().decode("utf-8", errors="replace").strip()
    stderr = stderr_fh.read().decode("utf-8", errors="replace").strip()

    if stdout:
        log.debug("  stdout: %s", stdout)
    if stderr:
        log.debug("  stderr: %s", stderr)

    return stdout, stderr, exit_code


# ---------------------------------------------------------------------------
# Phase 0b sub-steps
# ---------------------------------------------------------------------------

def detect_new_nic(ssh: paramiko.SSHClient, config: dict[str, Any]) -> str:
    """Identify the NIC that is not yet enslaved to bridge0.

    Algorithm:
      1. List all network interfaces via ``ip link show``.
      2. List the interfaces enslaved to bridge0 via ``brctl show bridge0``.
      3. Return the first interface that is:
         - not a loopback (lo)
         - not a bridge interface (name starts with 'bridge')
         - not the CML primary bridge itself
         - not already a member of bridge0

    Args:
        ssh:    Open SSH session to the CML appliance.
        config: Parsed config.yaml as a nested dict.

    Returns:
        The interface name (e.g. ``ens4``) of the unattached NIC.

    Raises:
        RuntimeError: if no eligible NIC is found.
    """
    log.info("Detecting new NIC on CML host (not in %s)", _CML_PRIMARY_BRIDGE)

    # --- Step 1: enumerate all interfaces ----------------------------------
    stdout, _, exit_code = _exec(ssh, "ip -o link show")
    if exit_code != 0:
        raise RuntimeError("'ip -o link show' failed on CML host")

    # Each line: "1: lo: <LOOPBACK,...>" or "2: ens3: <BROADCAST,...>"
    # Extract just the interface names.
    all_ifaces: list[str] = []
    for line in stdout.splitlines():
        # ip -o link show format: "<index>: <name>[@parent]: <flags> ..."
        match = re.match(r"^\d+:\s+([\w@]+):", line)
        if match:
            name = match.group(1).split("@")[0]  # strip @parent for veth/bond
            all_ifaces.append(name)

    log.debug("All interfaces on CML: %s", all_ifaces)

    # --- Step 2: find which NICs are in bridge0 ----------------------------
    # Use 'ip -o link show' output which includes "master bridge0" for enslaved NICs.
    # brctl may not be installed on CML, so we parse from the ip output directly.
    bridge0_members: set[str] = set()
    for line in stdout.splitlines():
        if f"master {_CML_PRIMARY_BRIDGE}" in line:
            match_member = re.match(r"^\d+:\s+([\w@]+):", line)
            if match_member:
                bridge0_members.add(match_member.group(1).split("@")[0])

    log.debug("bridge0 members (from ip link): %s", bridge0_members)

    # --- Step 3: find the unattached, non-bridge, non-loopback NIC ---------
    skip_prefixes = ("lo", "bridge", "docker", "virbr", "veth", "tun", "tap", "dummy")

    candidates: list[str] = [
        iface for iface in all_ifaces
        if not any(iface.startswith(pfx) for pfx in skip_prefixes)
        and iface not in bridge0_members
    ]

    log.debug("NIC candidates (not in bridge0): %s", candidates)

    if not candidates:
        raise RuntimeError(
            f"No unattached NIC found on CML host. "
            f"All interfaces: {all_ifaces}. "
            f"bridge0 members: {bridge0_members}. "
            f"Verify that the Proxmox net1 NIC was added to the CML VM."
        )

    if len(candidates) > 1:
        log.warning(
            "Multiple candidate NICs found: %s — using the first one (%s). "
            "Verify this is the correct interface.",
            candidates, candidates[0],
        )

    chosen = candidates[0]
    log.info("Detected new NIC for bridge1: '%s'", chosen)
    return chosen


def create_bridge1(
    ssh: paramiko.SSHClient,
    config: dict[str, Any],
    nic_name: str,
) -> None:
    """Create bridge1 on the CML host and enslave *nic_name* to it.

    Steps:
      1. Check if bridge1 already exists (``ip link show bridge1``).
      2. If absent: create it with ``ip link add name bridge1 type bridge``.
      3. Enslave *nic_name*: ``ip link set {nic} master bridge1``.
      4. Bring both bridge1 and *nic_name* up.

    All ip commands require sudo on the CML sysadmin account.

    Note: The bridge is intentionally not made persistent (no /etc/network
    config).  CML rebuilds its network state on each boot and bridge1 is
    re-created by the deployer at the start of every run.

    Args:
        ssh:      Open SSH session to the CML appliance.
        config:   Parsed config.yaml dict (used for sudo password).
        nic_name: Interface name to attach to bridge1.
    """
    sudo_pw = config["cml"]["console_password"]
    bridge_name = "bridge1"

    log.info("Checking whether '%s' already exists on CML", bridge_name)

    stdout, _, _ = _exec(ssh, f"ip link show {bridge_name}")
    bridge_exists = bridge_name in stdout

    if bridge_exists:
        # Bridge exists — check whether nic_name is already enslaved.
        stdout_br, _, br_exit = _exec(ssh, f"brctl show {bridge_name}")
        if br_exit == 0 and nic_name in stdout_br:
            log.info(
                "'%s' already exists and '%s' is already attached — "
                "skipping creation", bridge_name, nic_name
            )
            return
        log.info(
            "'%s' exists but '%s' is not attached — attaching NIC",
            bridge_name, nic_name,
        )
    else:
        log.info("Creating Linux bridge '%s'", bridge_name)
        _, stderr, exit_code = _exec(
            ssh,
            f"ip link add name {bridge_name} type bridge",
            sudo=True,
            sudo_password=sudo_pw,
        )
        if exit_code != 0:
            raise RuntimeError(f"Failed to create {bridge_name}: {stderr}")

    # Enslave the NIC.
    log.info("Attaching '%s' to '%s'", nic_name, bridge_name)
    _, stderr, exit_code = _exec(
        ssh,
        f"ip link set {nic_name} master {bridge_name}",
        sudo=True,
        sudo_password=sudo_pw,
    )
    if exit_code != 0:
        raise RuntimeError(
            f"Failed to enslave '{nic_name}' to '{bridge_name}': {stderr}"
        )

    # Bring both up.
    for iface in (bridge_name, nic_name):
        log.info("Bringing up '%s'", iface)
        _, stderr, exit_code = _exec(
            ssh,
            f"ip link set {iface} up",
            sudo=True,
            sudo_password=sudo_pw,
        )
        if exit_code != 0:
            raise RuntimeError(f"Failed to bring up '{iface}': {stderr}")

    log.info("'%s' created and '%s' attached successfully", bridge_name, nic_name)


def verify_bridge(ssh: paramiko.SSHClient, config: dict[str, Any]) -> None:  # noqa: ARG001
    """Verify that bridge1 is UP and has at least one enslaved interface.

    Args:
        ssh:    Open SSH session to the CML appliance.
        config: Parsed config.yaml dict (unused here, kept for signature
                consistency with other sub-functions).

    Raises:
        RuntimeError: if bridge1 is missing, down, or has no members.
    """
    bridge_name = "bridge1"
    log.info("Verifying '%s' state on CML", bridge_name)

    stdout, _, exit_code = _exec(ssh, f"brctl show {bridge_name}")
    if exit_code != 0 or bridge_name not in stdout:
        raise RuntimeError(
            f"Verification failed: '{bridge_name}' not found via brctl. "
            f"Output: {stdout}"
        )

    # Parse brctl output to find attached interfaces.
    # Format:
    #   bridge name  bridge id         STP enabled  interfaces
    #   bridge1      8000.aabbccddeeff no           ens4
    lines = stdout.splitlines()
    attached: list[str] = []
    for line in lines[1:]:
        parts = line.split()
        if parts:
            attached.append(parts[-1])

    if not attached:
        raise RuntimeError(
            f"'{bridge_name}' exists but has no enslaved interfaces. "
            f"brctl output: {stdout}"
        )

    # Also confirm the kernel shows the bridge as UP.
    ip_out, _, ip_exit = _exec(ssh, f"ip link show {bridge_name}")
    if ip_exit != 0:
        raise RuntimeError(
            f"'ip link show {bridge_name}' failed — bridge may not be active."
        )

    if "UP" not in ip_out and "UNKNOWN" not in ip_out:
        raise RuntimeError(
            f"'{bridge_name}' does not appear to be UP. "
            f"ip link output: {ip_out}"
        )

    log.info(
        "Verification passed: '%s' is active with interface(s): %s",
        bridge_name, attached,
    )


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def setup_cml_bridge(config: dict[str, Any]) -> None:
    """Phase 0b main entry point — configure bridge1 on the CML appliance.

    Steps executed:
      1. detect_new_nic  - find the NIC added by Phase 0a (not in bridge0)
      2. create_bridge1  - create bridge1 and enslave the NIC
      3. verify_bridge   - confirm bridge1 is up and has a member interface

    The SSH connection is opened once and reused.  It is always closed in the
    finally block regardless of success or failure.

    Args:
        config: Parsed config.yaml dict (see config.example.yaml for schema).

    Raises:
        RuntimeError: if any sub-step fails.
        paramiko.AuthenticationException: on SSH auth failure.
    """
    log.info("=== Phase 0b: CML bridge1 setup ===")

    ssh = _open_ssh(config)
    try:
        nic_name = detect_new_nic(ssh, config)
        create_bridge1(ssh, config, nic_name)
        verify_bridge(ssh, config)
    finally:
        try:
            ssh.close()
            log.debug("CML SSH session closed")
        except Exception:
            pass  # best-effort cleanup

    log.info("=== Phase 0b complete ===")
