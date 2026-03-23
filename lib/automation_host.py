"""
EVPN Fabric Deployer - Phase 0c: Automation Host Provisioner
=============================================================

Creates and configures VM 102 on Proxmox as an Ubuntu 24.04 automation host
running GitLab CE (HTTPS), Docker CE, Container Registry, Ansible, and the
Cisco NetAsCode Ansible collections.

Architecture
------------

  Proxmox Host (192.168.1.158)
  └── VM 102 "automation" (Ubuntu 24.04)
       ├── ens18  → vmbr0 → 192.168.1.252/24  (management / GitLab UI)
       ├── ens19  → vmbr1 → 172.16.1.10/24    (fabric data plane)
       ├── GitLab CE          https://192.168.1.252 (self-signed TLS)
       ├── Container Registry https://192.168.1.252:5050 (same TLS cert)
       ├── Docker CE          hosts runner containers
       ├── Ansible Core       + cisco.nac_dc_vxlan, cisco.dcnm collections
       └── GitLab Runner      Docker executor (host networking)

  Pipeline Flow:
    git push -> GitLab CI -> Docker Runner pulls ansible-runner image
    -> validate stage (schema check) -> deploy stage (manual gate)
    -> Container runs on host network -> reaches NDFC at 172.16.1.250

Execution flow
--------------

  setup_automation_host()
    ├── create_vm()             idempotent VM creation on Proxmox
    ├── wait_for_vm_ready()     poll SSH port 22 until Ubuntu is up
    ├── generate_tls_certs()    generate + deploy self-signed TLS certs
    ├── install_gitlab()        GitLab CE with HTTPS + Container Registry
    ├── install_docker()        Docker CE with registry TLS trust
    ├── install_ansible()       ansible-core + galaxy collections
    ├── build_runner_image()    build + push ansible-runner to registry
    ├── setup_gitlab_project()  project creation + CI/CD variable injection
    └── push_repo_to_gitlab()   push local evpn-deployer repo to GitLab

All configuration values are sourced exclusively from the config dict
(loaded via lib.config_loader.get_config). Nothing is hard-coded.

Usage
-----
    from lib.automation_host import setup_automation_host
    from lib.config_loader import get_config

    config = get_config()
    setup_automation_host(config)
"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import socket
import subprocess
import tempfile
import textwrap
import time
from typing import Any, Dict, Optional

import paramiko
import requests
import yaml

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Custom exception
# ---------------------------------------------------------------------------

class AutomationHostError(Exception):
    """Raised when the automation host provisioning encounters an unrecoverable error."""


# ---------------------------------------------------------------------------
# SSH helper
# ---------------------------------------------------------------------------

class _SSHClient:
    """
    Thin wrapper around paramiko.SSHClient that provides:
    - Key-based authentication (agent + known system key paths)
    - A clean run() method that raises on non-zero exit
    - Context-manager support
    """

    _SYSTEM_KEY_PATHS = [
        os.path.expanduser("~/.ssh/id_ed25519"),
        os.path.expanduser("~/.ssh/id_rsa"),
        os.path.expanduser("~/.ssh/id_ecdsa"),
    ]

    def __init__(self, host: str, username: str, port: int = 22, timeout: int = 30) -> None:
        self._host = host
        self._username = username
        self._port = port
        self._timeout = timeout
        self._client: Optional[paramiko.SSHClient] = None

    # ------------------------------------------------------------------
    # Context manager
    # ------------------------------------------------------------------

    def __enter__(self) -> "_SSHClient":
        self.connect()
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Connection lifecycle
    # ------------------------------------------------------------------

    def connect(self) -> None:
        """Establish an SSH connection using available key material."""
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())

        # Collect private key objects from files that exist
        pkeys = []
        for path in self._SYSTEM_KEY_PATHS:
            if not os.path.isfile(path):
                continue
            try:
                for cls in (
                    paramiko.Ed25519Key,
                    paramiko.RSAKey,
                    paramiko.ECDSAKey,
                ):
                    try:
                        pkeys.append(cls.from_private_key_file(path))
                        break
                    except (paramiko.SSHException, ValueError):
                        continue
            except Exception as exc:  # noqa: BLE001
                logger.debug("Skipping key %s: %s", path, exc)

        if not pkeys:
            raise AutomationHostError(
                "No usable SSH private keys found in ~/.ssh/. "
                "Ensure at least one key (id_ed25519, id_rsa, id_ecdsa) exists."
            )

        last_exc: Optional[Exception] = None
        for pkey in pkeys:
            try:
                client.connect(
                    hostname=self._host,
                    port=self._port,
                    username=self._username,
                    pkey=pkey,
                    timeout=self._timeout,
                    allow_agent=True,
                    look_for_keys=False,
                )
                logger.debug(
                    "SSH connected to %s@%s:%d using %s",
                    self._username, self._host, self._port,
                    type(pkey).__name__,
                )
                self._client = client
                return
            except (paramiko.AuthenticationException, paramiko.SSHException) as exc:
                last_exc = exc
                logger.debug("Key %s rejected by %s: %s", type(pkey).__name__, self._host, exc)

        raise AutomationHostError(
            f"SSH authentication failed for {self._username}@{self._host}:{self._port}. "
            f"Last error: {last_exc}"
        )

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    # ------------------------------------------------------------------
    # Command execution
    # ------------------------------------------------------------------

    def run(
        self,
        command: str,
        *,
        sudo: bool = False,
        timeout: int = 300,
        check: bool = True,
        env: Optional[Dict[str, str]] = None,
    ) -> tuple[int, str, str]:
        """
        Execute a remote shell command.

        Parameters
        ----------
        command:
            Shell command string to execute.
        sudo:
            Prepend ``sudo`` to the command.
        timeout:
            Maximum seconds to wait for the command to complete.
        check:
            If True and exit code != 0, raise AutomationHostError.
        env:
            Optional dict of environment variables to prepend as KEY=VALUE exports.

        Returns
        -------
        (exit_code, stdout, stderr)
        """
        if self._client is None:
            raise AutomationHostError("SSH client is not connected.")

        env_prefix = ""
        if env:
            env_prefix = " ".join(f'{k}="{v}"' for k, v in env.items()) + " "

        full_cmd = f"{'sudo ' if sudo else ''}{env_prefix}{command}"
        logger.debug("[%s] $ %s", self._host, full_cmd)

        _, stdout_ch, stderr_ch = self._client.exec_command(full_cmd, timeout=timeout)
        exit_code = stdout_ch.channel.recv_exit_status()
        stdout = stdout_ch.read().decode("utf-8", errors="replace").strip()
        stderr = stderr_ch.read().decode("utf-8", errors="replace").strip()

        if stdout:
            logger.debug("[%s] stdout: %s", self._host, stdout[:500])
        if stderr:
            logger.debug("[%s] stderr: %s", self._host, stderr[:500])

        if check and exit_code != 0:
            raise AutomationHostError(
                f"Command failed on {self._host} (exit={exit_code}):\n"
                f"  CMD:    {full_cmd}\n"
                f"  STDOUT: {stdout[:300]}\n"
                f"  STDERR: {stderr[:300]}"
            )

        return exit_code, stdout, stderr

    def put_file(self, local_path: str, remote_path: str) -> None:
        """Upload a local file to the remote host via SFTP."""
        if self._client is None:
            raise AutomationHostError("SSH client is not connected.")
        sftp = self._client.open_sftp()
        try:
            sftp.put(local_path, remote_path)
            logger.debug("Uploaded %s -> %s:%s", local_path, self._host, remote_path)
        finally:
            sftp.close()

    def put_content(self, content: str, remote_path: str) -> None:
        """Write string content to a file on the remote host via SFTP."""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".tmp", delete=False) as tmp:
            tmp.write(content)
            tmp_path = tmp.name
        try:
            self.put_file(tmp_path, remote_path)
        finally:
            os.unlink(tmp_path)


# ---------------------------------------------------------------------------
# Socket polling utility (replaces wait_utils import until that module exists)
# ---------------------------------------------------------------------------

def _wait_for_port(
    host: str,
    port: int,
    timeout_s: int,
    poll_interval_s: int = 15,
    label: str = "",
) -> None:
    """
    Poll ``host:port`` with TCP connect attempts until success or timeout.

    Parameters
    ----------
    host:
        Target hostname or IP address.
    port:
        TCP port to probe.
    timeout_s:
        Total seconds to wait before raising AutomationHostError.
    poll_interval_s:
        Seconds between probe attempts.
    label:
        Human-readable description used in log messages.
    """
    deadline = time.monotonic() + timeout_s
    attempt = 0
    display = label or f"{host}:{port}"

    logger.info("Waiting for %s to become reachable (timeout=%ds) ...", display, timeout_s)

    while time.monotonic() < deadline:
        attempt += 1
        try:
            with socket.create_connection((host, port), timeout=5):
                elapsed = int(time.monotonic() - (deadline - timeout_s))
                logger.info(
                    "%s is reachable after ~%ds (%d attempt(s)).",
                    display, elapsed, attempt,
                )
                return
        except (OSError, socket.timeout):
            remaining = int(deadline - time.monotonic())
            logger.debug(
                "Attempt %d: %s not yet reachable (remaining: %ds). "
                "Retrying in %ds ...",
                attempt, display, remaining, poll_interval_s,
            )
            time.sleep(poll_interval_s)

    raise AutomationHostError(
        f"Timed out waiting for {display} after {timeout_s}s ({attempt} attempts)."
    )


def _wait_for_http(
    url: str,
    timeout_s: int,
    poll_interval_s: int = 20,
    expected_codes: tuple[int, ...] = (200, 302),
    verify_ssl: bool = False,
) -> None:
    """
    Poll an HTTP endpoint until it returns one of ``expected_codes``.

    Used to verify GitLab web UI / API availability.
    Self-signed TLS certs are accepted by default (verify_ssl=False).
    """
    deadline = time.monotonic() + timeout_s
    attempt = 0

    logger.info("Waiting for HTTP %s (timeout=%ds) ...", url, timeout_s)

    import urllib3
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    while time.monotonic() < deadline:
        attempt += 1
        try:
            resp = requests.get(url, timeout=10, allow_redirects=True, verify=verify_ssl)
            if resp.status_code in expected_codes:
                logger.info(
                    "HTTP %s responded with %d after %d attempt(s).",
                    url, resp.status_code, attempt,
                )
                return
            logger.debug(
                "Attempt %d: HTTP %s returned %d, expected %s.",
                attempt, url, resp.status_code, expected_codes,
            )
        except requests.RequestException as exc:
            logger.debug("Attempt %d: HTTP probe failed: %s", attempt, exc)

        time.sleep(poll_interval_s)

    raise AutomationHostError(
        f"Timed out waiting for HTTP {url} to respond with {expected_codes} "
        f"after {timeout_s}s ({attempt} attempts)."
    )


# ---------------------------------------------------------------------------
# Internal: IP helpers
# ---------------------------------------------------------------------------

def _netmask_to_prefix(netmask: str) -> int:
    """Convert dotted-decimal netmask to CIDR prefix length (e.g. '255.255.255.0' -> 24)."""
    return ipaddress.IPv4Network(f"0.0.0.0/{netmask}").prefixlen


# ---------------------------------------------------------------------------
# 1. generate_cloud_init
# ---------------------------------------------------------------------------

def generate_cloud_init(config: Dict[str, Any]) -> str:
    """
    Generate an Ubuntu 24.04 autoinstall cloud-init user-data YAML string.

    The resulting YAML is written to a temporary ISO that Proxmox attaches to
    the VM before first boot. The autoinstall stanza drives the Ubuntu live
    server installer non-interactively.

    Network configuration
    ---------------------
    - ens18 (net0): static management IP, default route via gateway
    - ens19 (net1): static fabric/data IP, no default route

    SSH access
    ----------
    Reads the Proxmox host's ``~/.ssh/authorized_keys`` and injects those
    public keys into the new VM's cbeye account so existing key material
    works without any manual step.

    Parameters
    ----------
    config:
        Full configuration dict from ``config.yaml``.

    Returns
    -------
    str
        Complete autoinstall user-data YAML as a string (begins with ``#cloud-config``).
    """
    ah = config["automation_host"]
    net0 = ah["networks"]["net0"]
    net1 = ah["networks"]["net1"]

    prefix0 = _netmask_to_prefix(net0["netmask"])
    prefix1 = _netmask_to_prefix(net1["netmask"])

    hostname = ah["hostname"]
    ssh_user = ah["ssh_user"]

    # Read SSH public keys from the local (Proxmox-side) authorized_keys so
    # the same key material grants access to the new VM.  Fall back gracefully.
    ssh_authorized_keys: list[str] = []
    # Collect SSH public keys from all available sources.  Identity keys
    # (id_*.pub) come first so the deployer host can SSH into the VM.
    # authorized_keys is also scanned so that any other trusted hosts
    # (e.g. Proxmox) retain access.
    key_sources = [
        os.path.expanduser("~/.ssh/id_ed25519.pub"),
        os.path.expanduser("~/.ssh/id_rsa.pub"),
        os.path.expanduser("~/.ssh/id_ecdsa.pub"),
        os.path.expanduser("~/.ssh/authorized_keys"),
    ]
    seen_keys: set[str] = set()
    for akpath in key_sources:
        if os.path.isfile(akpath):
            try:
                with open(akpath, "r", encoding="utf-8") as fh:
                    for line in fh:
                        line = line.strip()
                        if line and not line.startswith("#") and line not in seen_keys:
                            ssh_authorized_keys.append(line)
                            seen_keys.add(line)
                logger.debug("Loaded SSH keys from %s (%d total keys)", akpath, len(ssh_authorized_keys))
            except OSError as exc:
                logger.warning("Could not read %s: %s", akpath, exc)

    if not ssh_authorized_keys:
        logger.warning(
            "No SSH public keys found. The automation VM will be inaccessible "
            "via key-based auth. Add keys to ~/.ssh/authorized_keys before provisioning."
        )

    # Generate password hash at runtime from config
    import crypt as _crypt
    vm_password = ah.get("ssh_password", "changeme")
    passwd_hash = _crypt.crypt(vm_password, _crypt.mksalt(_crypt.METHOD_SHA512))

    # Build netplan YAML to write directly into the installed OS.
    # We do this via late-commands rather than relying on autoinstall's
    # network section because cloud-init on the installed OS may overwrite
    # the netplan config on first boot (Datasource: DataSourceNone).
    netplan_cfg = {
        "network": {
            "version": 2,
            "renderer": "networkd",
            "ethernets": {
                "enp6s18": {
                    "addresses": [f"{net0['ip']}/{prefix0}"],
                    "routes": [{"to": "default", "via": net0["gateway"]}],
                    "nameservers": {"addresses": ["8.8.8.8", "1.1.1.1"]},
                },
                "enp6s19": {
                    "addresses": [f"{net1['ip']}/{prefix1}"],
                },
            },
        },
    }
    netplan_yaml = yaml.dump(netplan_cfg, default_flow_style=False, indent=2)

    # Base64 encode the netplan config for reliable shell transport
    # (avoids quoting/escaping issues in YAML late-commands).
    import base64 as _b64
    netplan_b64 = _b64.b64encode(netplan_yaml.encode()).decode()

    # Build the autoinstall dict as a Python structure then serialise to YAML
    autoinstall: Dict[str, Any] = {
        "version": 1,
        "locale": "en_US.UTF-8",
        "keyboard": {"layout": "us"},
        "identity": {
            "hostname": hostname,
            "username": ssh_user,
            "password": passwd_hash,
        },
        "ssh": {
            "install-server": True,
            "authorized-keys": ssh_authorized_keys,
            "allow-pw": True,
        },
        "network": {
            "version": 2,
            "ethernets": {
                "enp6s18": {
                    "addresses": [f"{net0['ip']}/{prefix0}"],
                    "routes": [{"to": "default", "via": net0["gateway"]}],
                    "nameservers": {"addresses": ["8.8.8.8", "1.1.1.1"]},
                },
                "enp6s19": {
                    "addresses": [f"{net1['ip']}/{prefix1}"],
                },
            },
        },
        "storage": {
            "layout": {"name": "lvm"},
        },
        "packages": [
            "curl",
            "openssh-server",
            "ca-certificates",
            "tzdata",
            "perl",
            "git",
            "python3",
            "python3-pip",
            "python3-venv",
            "qemu-guest-agent",
        ],
        "late-commands": [
            # Ensure SSH service starts on boot
            "curtin in-target --target=/target -- systemctl enable ssh",
            # Enable QEMU guest agent for Proxmox management
            "curtin in-target --target=/target -- systemctl enable qemu-guest-agent",
            # Give cbeye passwordless sudo (needed for GitLab install)
            (
                f"echo '{ssh_user} ALL=(ALL) NOPASSWD:ALL' > "
                f"/target/etc/sudoers.d/{ssh_user}"
            ),
            f"chmod 440 /target/etc/sudoers.d/{ssh_user}",
            # Write netplan config directly into installed OS to ensure it
            # persists after reboot (cloud-init may overwrite it otherwise).
            # Use base64 encoding to avoid shell quoting/escaping issues.
            "rm -f /target/etc/netplan/*.yaml",
            f"echo '{netplan_b64}' | base64 -d > /target/etc/netplan/01-netcfg.yaml",
            "chmod 600 /target/etc/netplan/01-netcfg.yaml",
            # Disable cloud-init network configuration on the installed OS
            # to prevent it from overwriting our netplan config on first boot.
            "mkdir -p /target/etc/cloud/cloud.cfg.d",
            (
                "echo 'network: {config: disabled}' > "
                "/target/etc/cloud/cloud.cfg.d/99-disable-network-config.cfg"
            ),
            # NOTE: Do NOT create /target/var/lib/cloud/instance as a directory.
            # Cloud-init expects it to be a symlink and will crash with
            # IsADirectoryError during init-local if it's a real directory,
            # preventing user creation entirely.
        ],
        "user-data": {
            "runcmd": [
                # Expand LVM to use full disk after install
                "lvextend -l +100%FREE /dev/ubuntu-vg/ubuntu-lv",
                "resize2fs /dev/ubuntu-vg/ubuntu-lv",
            ]
        },
    }

    doc = {"autoinstall": autoinstall}
    yaml_str = "#cloud-config\n" + yaml.dump(doc, default_flow_style=False, allow_unicode=True, indent=2)
    logger.debug("Generated cloud-init user-data (%d bytes)", len(yaml_str))
    return yaml_str


# ---------------------------------------------------------------------------
# 2. create_vm
# ---------------------------------------------------------------------------

def create_vm(proxmox_ssh: _SSHClient, config: Dict[str, Any]) -> None:
    """
    Create VM 102 on the Proxmox host (idempotent).

    Steps
    -----
    1. Check if the VM already exists with ``qm status``.
    2. If absent, issue ``qm create`` with UEFI/Q35/VirtIO-SCSI configuration.
    3. Generate the autoinstall user-data cloud-init ISO and upload it.
    4. Attach the cloud-init ISO as a second IDE device.
    5. Start the VM.

    The VM is intentionally created from the Ubuntu live-server ISO. The
    autoinstall configuration embedded in the cloud-init drive drives a fully
    unattended installation.

    Parameters
    ----------
    proxmox_ssh:
        Connected _SSHClient targeting the Proxmox host as root.
    config:
        Full configuration dict.
    """
    ah = config["automation_host"]
    vm_id = ah["vm_id"]
    hostname = ah["hostname"]
    vcpus = ah["vcpus"]
    memory_mb = ah["memory_mb"]
    disk_gb = ah["disk_gb"]
    storage = ah["storage"]
    os_iso = ah["os_iso"]
    net0 = ah["networks"]["net0"]
    net1 = ah["networks"]["net1"]

    # ------------------------------------------------------------------
    # Idempotency: check if VM already exists
    # ------------------------------------------------------------------
    exit_code, stdout, _ = proxmox_ssh.run(
        f"qm status {vm_id}",
        check=False,
    )
    if exit_code == 0:
        logger.info(
            "VM %d already exists on Proxmox (status: %s). Skipping creation.",
            vm_id, stdout.strip(),
        )
        # Ensure the VM is running
        _ensure_vm_running(proxmox_ssh, vm_id)
        return

    logger.info("Creating VM %d ('%s') on Proxmox ...", vm_id, hostname)

    # ------------------------------------------------------------------
    # qm create: base VM definition
    # ------------------------------------------------------------------
    create_cmd = (
        f"qm create {vm_id}"
        f" --name {hostname}"
        f" --cores {vcpus}"
        f" --memory {memory_mb}"
        f" --ostype l26"
        f" --machine q35"
        f" --bios seabios"
        f" --scsi0 {storage}:{disk_gb},discard=on,ssd=1"
        f" --scsihw virtio-scsi-single"
        f" --ide2 {os_iso},media=cdrom"
        f" --net0 virtio,bridge={net0['bridge']}"
        f" --net1 virtio,bridge={net1['bridge']}"
        f" --boot 'order=scsi0;ide2'"
        f" --serial0 socket"
        f" --vga std"
        f" --onboot 1"
        f" --agent enabled=1"
    )
    proxmox_ssh.run(create_cmd, timeout=120)
    logger.info("VM %d created successfully.", vm_id)

    # ------------------------------------------------------------------
    # Cloud-init ISO: generate, upload, attach
    # ------------------------------------------------------------------
    _attach_cloud_init(proxmox_ssh, config)

    # ------------------------------------------------------------------
    # Start VM
    # ------------------------------------------------------------------
    _ensure_vm_running(proxmox_ssh, vm_id)

    # ------------------------------------------------------------------
    # Ubuntu 24.04 autoinstall confirmation bypass
    # ------------------------------------------------------------------
    # Ubuntu 24.04's subiquity installer shows a "Continue with
    # autoinstall? (yes|no)" prompt unless the 'autoinstall' kernel
    # parameter is present. Since we boot from a stock ISO (no GRUB
    # modification), we wait for the installer to load then send "yes"
    # via the QEMU monitor's sendkey command.
    _confirm_autoinstall(proxmox_ssh, vm_id)


def _attach_cloud_init(proxmox_ssh: _SSHClient, config: Dict[str, Any]) -> None:
    """
    Generate the autoinstall user-data, package it as a cloud-init ISO
    on the Proxmox host, and attach it to the VM as ide3.

    Proxmox has a built-in ``cloud-init`` subsystem but for Ubuntu live-server
    autoinstall we need a raw ISO with the user-data file at the root.
    We use ``genisoimage`` (or ``mkisofs``) available on most Proxmox hosts.
    """
    ah = config["automation_host"]
    vm_id = ah["vm_id"]
    storage = ah["storage"]
    iso_name = f"autoinstall-vm{vm_id}.iso"
    remote_tmp_dir = f"/tmp/cloud-init-vm{vm_id}"
    remote_iso_path = f"/var/lib/vz/template/iso/{iso_name}"

    user_data_yaml = generate_cloud_init(config)

    # Upload user-data to Proxmox host into a temp directory
    proxmox_ssh.run(f"mkdir -p {remote_tmp_dir}/nocloud")
    proxmox_ssh.put_content(user_data_yaml, f"{remote_tmp_dir}/nocloud/user-data")
    # meta-data must exist (can be empty)
    proxmox_ssh.run(
        f"echo 'instance-id: {ah['hostname']}-{vm_id}' > {remote_tmp_dir}/nocloud/meta-data",
    )

    # Ensure genisoimage is available on the Proxmox host
    proxmox_ssh.run(
        "which genisoimage || apt-get install -y genisoimage",
        timeout=120,
    )

    # Build the ISO
    proxmox_ssh.run(
        f"genisoimage -output {remote_iso_path}"
        f" -volid cidata -joliet -rock"
        f" {remote_tmp_dir}/nocloud/user-data"
        f" {remote_tmp_dir}/nocloud/meta-data",
        timeout=60,
    )
    logger.info("Cloud-init ISO created at %s", remote_iso_path)

    # Attach as ide3
    proxmox_ssh.run(
        f"qm set {vm_id} --ide3 local:iso/{iso_name},media=cdrom",
    )
    logger.info("Cloud-init ISO attached to VM %d as ide3.", vm_id)

    # Clean up temp directory
    proxmox_ssh.run(f"rm -rf {remote_tmp_dir}")


def _confirm_autoinstall(proxmox_ssh: _SSHClient, vm_id: int) -> None:
    """Send 'yes' to the Ubuntu 24.04 autoinstall confirmation prompt.

    Ubuntu 24.04's subiquity installer requires confirmation before
    proceeding with autoinstall unless the ``autoinstall`` kernel parameter
    is present. Since we boot from a stock ISO, we wait for the installer
    to load (~60s), then send ``yes<enter>`` via the QEMU monitor's
    ``sendkey`` command. Sending this before the prompt appears is harmless
    (the keystrokes are buffered but ignored). We send it twice with a gap
    to cover timing variance.
    """
    import time as _time

    logger.info("Waiting 90s for Ubuntu installer to reach autoinstall prompt ...")
    _time.sleep(90)

    logger.debug("Sending autoinstall confirmation 'yes' via QEMU monitor ...")
    for key in ["y", "e", "s", "ret"]:
        proxmox_ssh.run(
            f"qm monitor {vm_id} <<< 'sendkey {key}'",
            check=False,
        )
        _time.sleep(0.5)

    logger.info("Autoinstall confirmation sent. Installation should proceed.")


def _ensure_vm_running(proxmox_ssh: _SSHClient, vm_id: int) -> None:
    """Start the VM if it is not already running."""
    _, status_out, _ = proxmox_ssh.run(
        f"qm status {vm_id}", check=False
    )
    if "running" in status_out.lower():
        logger.info("VM %d is already running.", vm_id)
        return

    logger.info("Starting VM %d ...", vm_id)
    proxmox_ssh.run(f"qm start {vm_id}", timeout=60)
    logger.info("VM %d started.", vm_id)


# ---------------------------------------------------------------------------
# 3. wait_for_vm_ready
# ---------------------------------------------------------------------------

def wait_for_vm_ready(config: Dict[str, Any]) -> None:
    """
    Block until the automation VM's SSH port (22) is reachable.

    Ubuntu live-server autoinstall typically takes 8-20 minutes depending on
    disk and CPU speed. The timeout is set to 1200s (20 minutes) to accommodate
    worst-case scenarios.

    After SSH is reachable we perform one additional check to confirm the OS
    is fully booted (not just the installer's temporary environment).

    Parameters
    ----------
    config:
        Full configuration dict.
    """
    ah = config["automation_host"]
    mgmt_ip = ah["networks"]["net0"]["ip"]
    ssh_user = ah["ssh_user"]
    timeout_s = 1200
    poll_interval_s = 20

    logger.info(
        "Waiting for automation VM at %s to finish Ubuntu installation "
        "(timeout: %ds) ...", mgmt_ip, timeout_s,
    )

    # Wait for the installed OS to be reachable.  During the autoinstall,
    # the live-server installer may bring up the NIC with the static IP
    # and run its own SSH daemon, but our key won't be authorised there.
    # We therefore loop until we can actually log in via SSH.  A successful
    # SSH login proves the installed OS is running (the installer's SSH
    # never accepts our key).
    deadline = time.monotonic() + timeout_s
    attempt = 0

    while time.monotonic() < deadline:
        attempt += 1
        remaining = int(deadline - time.monotonic())
        try:
            with _SSHClient(mgmt_ip, ssh_user, timeout=15) as ssh:
                ssh.run("hostname", check=False)
                logger.info(
                    "Automation VM at %s is fully booted and ready.", mgmt_ip
                )
                return
        except (AutomationHostError, paramiko.SSHException, OSError) as exc:
            logger.debug(
                "Attempt %d: SSH not ready (%s). %ds remaining. Retrying in %ds ...",
                attempt, str(exc)[:120], remaining, poll_interval_s,
            )

        time.sleep(poll_interval_s)

    raise AutomationHostError(
        f"Automation VM at {mgmt_ip} did not become SSH-accessible within "
        f"{timeout_s}s. The autoinstall may have failed. "
        "Check the VM console in Proxmox."
    )


# ---------------------------------------------------------------------------
# 4. generate_tls_certs
# ---------------------------------------------------------------------------

def generate_tls_certs(config: Dict[str, Any]) -> str:
    """
    Generate self-signed CA and server TLS certificates for GitLab + Registry.

    Creates a local CA key + cert and a server key + cert with SAN entries
    for both the management IP and data plane IP. The certs are stored locally
    in the ``certs/`` directory and uploaded to the automation VM.

    SAN entries:
      IP:<mgmt_ip>, IP:<data_ip>, DNS:<hostname>

    Parameters
    ----------
    config:
        Full configuration dict.

    Returns
    -------
    str
        Path to the local certs directory.
    """
    ah = config["automation_host"]
    mgmt_ip = ah["networks"]["net0"]["ip"]
    data_ip = ah["networks"]["net1"]["ip"]
    hostname = ah["hostname"]
    ssh_user = ah["ssh_user"]
    tls_cfg = ah.get("tls", {})
    ca_days = tls_cfg.get("ca_validity_days", 3650)
    cert_days = tls_cfg.get("cert_validity_days", 730)
    org = tls_cfg.get("organization", "EVPN Lab")

    project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    certs_dir = os.path.join(project_root, "certs")
    os.makedirs(certs_dir, exist_ok=True)

    ca_key = os.path.join(certs_dir, "ca.key")
    ca_crt = os.path.join(certs_dir, "ca.crt")
    server_key = os.path.join(certs_dir, "server.key")
    server_crt = os.path.join(certs_dir, "server.crt")

    # ------------------------------------------------------------------
    # Generate CA key + certificate (skip if already exists)
    # ------------------------------------------------------------------
    if os.path.isfile(ca_crt) and os.path.isfile(ca_key):
        logger.info("CA certificate already exists at %s. Reusing.", certs_dir)
    else:
        logger.info("Generating CA key (4096-bit RSA) ...")
        subprocess.run(
            ["openssl", "genrsa", "-out", ca_key, "4096"],
            check=True, capture_output=True,
        )
        logger.info("Generating CA certificate (validity: %d days) ...", ca_days)
        subprocess.run(
            [
                "openssl", "req", "-new", "-x509",
                "-key", ca_key,
                "-out", ca_crt,
                "-days", str(ca_days),
                "-subj", f"/O={org}/CN={org} CA",
            ],
            check=True, capture_output=True,
        )
        logger.info("CA certificate created: %s", ca_crt)

    # ------------------------------------------------------------------
    # Generate server key + CSR with SAN + sign with CA
    # ------------------------------------------------------------------
    logger.info("Generating server certificate with SAN: IP:%s, IP:%s, DNS:%s",
                mgmt_ip, data_ip, hostname)

    subprocess.run(
        ["openssl", "genrsa", "-out", server_key, "4096"],
        check=True, capture_output=True,
    )

    # OpenSSL config with SAN extension
    openssl_cnf = textwrap.dedent(f"""\
        [req]
        default_bits = 4096
        prompt = no
        distinguished_name = dn
        req_extensions = v3_req

        [dn]
        O = {org}
        CN = {hostname}

        [v3_req]
        basicConstraints = CA:FALSE
        keyUsage = digitalSignature, keyEncipherment
        extendedKeyUsage = serverAuth
        subjectAltName = @alt_names

        [alt_names]
        IP.1 = {mgmt_ip}
        IP.2 = {data_ip}
        DNS.1 = {hostname}

        [v3_sign]
        basicConstraints = CA:FALSE
        keyUsage = digitalSignature, keyEncipherment
        extendedKeyUsage = serverAuth
        subjectAltName = @alt_names
    """)

    with tempfile.NamedTemporaryFile(mode="w", suffix=".cnf", delete=False) as cnf:
        cnf.write(openssl_cnf)
        cnf_path = cnf.name

    try:
        # Generate CSR
        csr_path = os.path.join(certs_dir, "server.csr")
        subprocess.run(
            [
                "openssl", "req", "-new",
                "-key", server_key,
                "-out", csr_path,
                "-config", cnf_path,
            ],
            check=True, capture_output=True,
        )

        # Sign with CA
        subprocess.run(
            [
                "openssl", "x509", "-req",
                "-in", csr_path,
                "-CA", ca_crt,
                "-CAkey", ca_key,
                "-CAcreateserial",
                "-out", server_crt,
                "-days", str(cert_days),
                "-extfile", cnf_path,
                "-extensions", "v3_sign",
            ],
            check=True, capture_output=True,
        )
    finally:
        for cleanup in [cnf_path, os.path.join(certs_dir, "server.csr"),
                        os.path.join(certs_dir, "ca.srl")]:
            if os.path.isfile(cleanup):
                os.unlink(cleanup)

    logger.info("TLS certificates generated in %s", certs_dir)

    # ------------------------------------------------------------------
    # Upload certs to VM 102
    # ------------------------------------------------------------------
    logger.info("Uploading TLS certificates to automation VM ...")
    with _SSHClient(mgmt_ip, ssh_user) as ssh:
        ssh.run("sudo mkdir -p /etc/gitlab/ssl", sudo=False)
        for local_file, remote_name in [
            (ca_crt, "ca.crt"),
            (ca_key, "ca.key"),
            (server_crt, "server.crt"),
            (server_key, "server.key"),
        ]:
            remote_tmp = f"/tmp/{remote_name}"
            ssh.put_file(local_file, remote_tmp)
            ssh.run(f"sudo mv {remote_tmp} /etc/gitlab/ssl/{remote_name}", sudo=False)
            ssh.run(f"sudo chmod 600 /etc/gitlab/ssl/{remote_name}", sudo=False)

        # Install CA cert into system trust store
        ssh.run(
            "sudo cp /etc/gitlab/ssl/ca.crt /usr/local/share/ca-certificates/evpn-lab-ca.crt",
            sudo=False,
        )
        ssh.run("sudo update-ca-certificates", sudo=False, timeout=60)
        logger.info("CA certificate installed in system trust store on VM.")

    return certs_dir


# ---------------------------------------------------------------------------
# 5. install_gitlab
# ---------------------------------------------------------------------------

def install_gitlab(ssh: _SSHClient, config: Dict[str, Any]) -> None:
    """
    Install GitLab CE with HTTPS and Container Registry on the automation VM.

    Process
    -------
    1. Check if ``gitlab-ctl`` already exists (idempotent guard).
    2. Install apt prerequisites.
    3. Add the official GitLab apt repository via the official shell script.
    4. Install ``gitlab-ce`` with ``EXTERNAL_URL`` set to the HTTPS URL.
    5. Configure TLS certificates and Container Registry in gitlab.rb.
    6. Run ``gitlab-ctl reconfigure`` to apply the configuration.
    7. Wait for all GitLab services to report as ``run``.
    8. Set the root account password via ``gitlab-rails runner``.
    9. Verify Container Registry is accessible.

    Parameters
    ----------
    ssh:
        Connected _SSHClient to the automation VM.
    config:
        Full configuration dict.
    """
    gitlab_cfg = config["automation_host"]["gitlab"]
    external_url = gitlab_cfg["external_url"]
    root_password = gitlab_cfg["root_password"]
    mgmt_ip = config["automation_host"]["networks"]["net0"]["ip"]
    registry_port = gitlab_cfg.get("registry_port",
                                   config["automation_host"].get("docker", {}).get("registry_port", 5050))

    # ------------------------------------------------------------------
    # Idempotency guard
    # ------------------------------------------------------------------
    exit_code, _, _ = ssh.run("which gitlab-ctl", check=False)
    if exit_code == 0:
        logger.info("GitLab CE is already installed. Ensuring HTTPS + Registry config ...")
        _configure_gitlab_https_registry(ssh, config)
        _wait_for_gitlab_healthy(ssh)
        return

    logger.info("Installing GitLab CE (external_url=%s) ...", external_url)

    # ------------------------------------------------------------------
    # Prerequisites
    # ------------------------------------------------------------------
    ssh.run(
        "DEBIAN_FRONTEND=noninteractive apt-get update -qq",
        sudo=True,
        timeout=300,
    )
    ssh.run(
        "DEBIAN_FRONTEND=noninteractive apt-get install -y "
        "curl openssh-server ca-certificates tzdata perl",
        sudo=True,
        timeout=300,
    )
    logger.info("Prerequisites installed.")

    # ------------------------------------------------------------------
    # GitLab apt repository
    # ------------------------------------------------------------------
    exit_code, _, _ = ssh.run(
        "test -f /etc/apt/sources.list.d/gitlab_gitlab-ce.list",
        check=False,
    )
    if exit_code != 0:
        logger.info("Adding GitLab CE apt repository ...")
        ssh.run(
            "curl -fsSL https://packages.gitlab.com/install/repositories/"
            "gitlab/gitlab-ce/script.deb.sh | sudo bash",
            sudo=False,
            timeout=120,
        )
        logger.info("GitLab apt repository added.")
    else:
        logger.info("GitLab apt repository already configured.")

    # ------------------------------------------------------------------
    # Install gitlab-ce
    # ------------------------------------------------------------------
    # Disable Let's Encrypt during initial install (we use self-signed TLS).
    # Set SSL cert paths so gitlab-ctl reconfigure uses our certs.
    omnibus_config = (
        "letsencrypt['enable'] = false; "
        "nginx['ssl_certificate'] = '/etc/gitlab/ssl/server.crt'; "
        "nginx['ssl_certificate_key'] = '/etc/gitlab/ssl/server.key'"
    )
    logger.info("Installing gitlab-ce package (this takes 5-10 minutes) ...")
    ssh.run(
        "DEBIAN_FRONTEND=noninteractive apt-get install -y gitlab-ce",
        sudo=True,
        timeout=900,
        env={
            "EXTERNAL_URL": external_url,
            "GITLAB_OMNIBUS_CONFIG": omnibus_config,
        },
    )
    logger.info("gitlab-ce package installed.")

    # ------------------------------------------------------------------
    # Configure HTTPS + Container Registry
    # ------------------------------------------------------------------
    _configure_gitlab_https_registry(ssh, config)

    # ------------------------------------------------------------------
    # Wait for healthy services
    # ------------------------------------------------------------------
    _wait_for_gitlab_healthy(ssh)

    # ------------------------------------------------------------------
    # Set root password
    # ------------------------------------------------------------------
    _set_gitlab_root_password(ssh, root_password)

    # ------------------------------------------------------------------
    # Verify Container Registry
    # ------------------------------------------------------------------
    logger.info("Verifying Container Registry at https://%s:%d ...", mgmt_ip, registry_port)
    exit_code, stdout, _ = ssh.run(
        f"curl -sk --cacert /etc/gitlab/ssl/ca.crt "
        f"https://{mgmt_ip}:{registry_port}/v2/",
        check=False,
        timeout=30,
    )
    if exit_code == 0:
        logger.info("Container Registry is accessible (response: %s)", stdout[:100])
    else:
        logger.warning(
            "Container Registry verification failed. It may need more time to start. "
            "Check: curl -sk https://%s:%d/v2/", mgmt_ip, registry_port
        )


def _configure_gitlab_https_registry(ssh: _SSHClient, config: Dict[str, Any]) -> None:
    """
    Configure gitlab.rb for HTTPS with self-signed TLS + Container Registry.

    Sets external_url to HTTPS, configures SSL cert paths, enables the
    Container Registry on the configured port with the same TLS cert.
    """
    gitlab_cfg = config["automation_host"]["gitlab"]
    external_url = gitlab_cfg["external_url"]
    mgmt_ip = config["automation_host"]["networks"]["net0"]["ip"]
    registry_port = gitlab_cfg.get("registry_port",
                                   config["automation_host"].get("docker", {}).get("registry_port", 5050))

    registry_url = f"https://{mgmt_ip}:{registry_port}"

    # Build gitlab.rb configuration block
    gitlab_rb_config = textwrap.dedent(f"""\
        # EVPN Deployer - Auto-configured HTTPS + Container Registry
        external_url '{external_url}'
        nginx['ssl_certificate'] = "/etc/gitlab/ssl/server.crt"
        nginx['ssl_certificate_key'] = "/etc/gitlab/ssl/server.key"
        letsencrypt['enable'] = false
        registry_external_url '{registry_url}'
        registry_nginx['ssl_certificate'] = "/etc/gitlab/ssl/server.crt"
        registry_nginx['ssl_certificate_key'] = "/etc/gitlab/ssl/server.key"
    """)

    logger.info("Configuring GitLab for HTTPS + Container Registry ...")

    # Write config block to a temp file, then append/replace in gitlab.rb
    ssh.put_content(gitlab_rb_config, "/tmp/gitlab_tls_config.rb")

    # Remove any existing auto-configured block, then append new one
    ssh.run(
        "sudo sed -i '/^# EVPN Deployer - Auto-configured/,/^registry_nginx/d' "
        "/etc/gitlab/gitlab.rb",
        sudo=False,
        check=False,
    )
    # Also update the external_url line if it exists
    ssh.run(
        f"sudo sed -i \"s|^external_url.*|# external_url managed below|\" "
        f"/etc/gitlab/gitlab.rb",
        sudo=False,
    )
    ssh.run(
        "cat /tmp/gitlab_tls_config.rb | sudo tee -a /etc/gitlab/gitlab.rb > /dev/null",
        sudo=False,
    )
    ssh.run("rm -f /tmp/gitlab_tls_config.rb")

    logger.info("Running gitlab-ctl reconfigure with HTTPS + Registry ...")
    ssh.run("gitlab-ctl reconfigure", sudo=True, timeout=600)
    logger.info("gitlab-ctl reconfigure completed (HTTPS + Registry).")


def _wait_for_gitlab_healthy(ssh: _SSHClient, timeout_s: int = 300) -> None:
    """
    Poll ``gitlab-ctl status`` until all services report ``run``.

    A healthy GitLab instance has all critical services running:
    - unicorn / puma (Rails application server)
    - sidekiq (background job processor)
    - nginx (web/proxy)
    - postgresql (database)
    - redis (cache/queue)
    """
    logger.info("Waiting for GitLab services to become healthy ...")
    deadline = time.monotonic() + timeout_s
    attempt = 0

    while time.monotonic() < deadline:
        attempt += 1
        exit_code, stdout, _ = ssh.run(
            "gitlab-ctl status", sudo=True, check=False, timeout=60
        )
        if exit_code == 0 and "down:" not in stdout:
            logger.info("All GitLab services are healthy (attempt %d).", attempt)
            return
        logger.debug(
            "Attempt %d: GitLab not fully healthy yet. Waiting 20s ...", attempt
        )
        time.sleep(20)

    raise AutomationHostError(
        f"GitLab services did not become healthy within {timeout_s}s. "
        "Check: sudo gitlab-ctl status"
    )


def _set_gitlab_root_password(ssh: _SSHClient, password: str) -> None:
    """
    Set the GitLab root account password via gitlab-rails runner.

    The runner executes Ruby in the GitLab Rails context, which is the
    documented approach for scripted password resets.
    """
    logger.info("Setting GitLab root account password ...")

    # Escape single quotes in the password for the Ruby string literal
    escaped_pw = password.replace("'", "\\'")
    # Use validate: false to bypass GitLab's password complexity rules
    # (e.g. "must not contain commonly used combinations of words and letters")
    ruby_script = (
        f"user = User.find_by(username: 'root'); "
        f"user.password = '{escaped_pw}'; "
        f"user.password_confirmation = '{escaped_pw}'; "
        f"user.password_automatically_set = false; "
        f"user.save(validate: false)"
    )

    ssh.run(
        f'gitlab-rails runner "{ruby_script}"',
        sudo=True,
        timeout=120,
    )
    logger.info("GitLab root password set successfully.")


# ---------------------------------------------------------------------------
# 5. install_ansible
# ---------------------------------------------------------------------------

def install_ansible(ssh: _SSHClient, config: Dict[str, Any]) -> None:
    """
    Install Ansible Core and required Cisco/Ansible Galaxy collections.

    Collections
    -----------
    - cisco.nac_dc_vxlan  - NetAsCode VXLAN/EVPN data model collection
    - cisco.dcnm          - Cisco DCNM/NDFC Ansible modules
    - ansible.netcommon   - Network-agnostic connection plugins
    - ansible.utils       - Network utility filters and modules

    Installation uses pipx-isolated virtual environment to avoid conflicts
    with system Python packages, following Ansible's recommended approach
    for Ubuntu 24.04 which enforces PEP 668 externally-managed restrictions.

    Parameters
    ----------
    ssh:
        Connected _SSHClient to the automation VM.
    config:
        Full configuration dict (reserved for future per-env collection versions).
    """
    # ------------------------------------------------------------------
    # Idempotency: check if ansible-core is already installed
    # ------------------------------------------------------------------
    exit_code, ansible_version, _ = ssh.run(
        "ansible --version 2>/dev/null | head -1", check=False
    )
    if exit_code == 0 and "ansible" in ansible_version.lower():
        logger.info("Ansible already installed: %s. Checking collections ...", ansible_version)
        _ensure_ansible_collections(ssh, config)
        return

    logger.info("Installing Python tooling and Ansible Core ...")

    # ------------------------------------------------------------------
    # Install system packages for pip / venv
    # ------------------------------------------------------------------
    ssh.run(
        "DEBIAN_FRONTEND=noninteractive apt-get install -y "
        "python3-pip python3-venv pipx",
        sudo=True,
        timeout=300,
    )

    # ------------------------------------------------------------------
    # Install ansible-core via pip into a user venv
    # (Ubuntu 24.04 enforces externally-managed Python; we use a venv)
    # ------------------------------------------------------------------
    venv_path = "/opt/ansible-venv"
    exit_code, _, _ = ssh.run(
        f"test -d {venv_path}",
        check=False,
    )
    if exit_code != 0:
        ssh.run(f"python3 -m venv {venv_path}", sudo=True)
        logger.info("Created Ansible virtual environment at %s", venv_path)

    ssh.run(
        f"{venv_path}/bin/pip install --quiet --upgrade pip",
        sudo=True,
        timeout=120,
    )
    ssh.run(
        f"{venv_path}/bin/pip install --quiet ansible-core",
        sudo=True,
        timeout=300,
    )
    logger.info("ansible-core installed in %s", venv_path)

    # Symlink ansible binaries to /usr/local/bin for PATH convenience
    for binary in ("ansible", "ansible-playbook", "ansible-galaxy", "ansible-vault"):
        src = f"{venv_path}/bin/{binary}"
        dst = f"/usr/local/bin/{binary}"
        ssh.run(f"ln -sf {src} {dst}", sudo=True)
    logger.info("Ansible binaries linked to /usr/local/bin")

    # ------------------------------------------------------------------
    # Install Galaxy collections
    # ------------------------------------------------------------------
    _ensure_ansible_collections(ssh, config)


def _ensure_ansible_collections(ssh: _SSHClient, config: Dict[str, Any]) -> None:
    """
    Install required Ansible Galaxy collections if not already present.

    Collection versions are pinned for reproducibility. Future version bumps
    should be managed through the config dict (config['ansible']['collections']).
    """
    # Define collections with pinned versions
    # These are the minimum tested versions for cisco.nac_dc_vxlan 0.6.0
    collections = [
        "cisco.nac_dc_vxlan:==0.6.0",
        "cisco.dcnm:==3.10.0",
        "ansible.netcommon",
        "ansible.utils",
    ]

    for collection in collections:
        collection_name = collection.split(":")[0]
        # Check if already installed
        exit_code, _, _ = ssh.run(
            f"ansible-galaxy collection list {collection_name} 2>/dev/null | grep -q {collection_name}",
            check=False,
        )
        if exit_code == 0:
            logger.info("Collection %s already installed. Skipping.", collection_name)
            continue

        logger.info("Installing Ansible collection: %s ...", collection)
        ssh.run(
            f"ansible-galaxy collection install '{collection}' --force",
            sudo=True,
            timeout=300,
        )
        logger.info("Collection %s installed.", collection_name)


# ---------------------------------------------------------------------------
# 6b. install_docker
# ---------------------------------------------------------------------------

def install_docker(ssh: _SSHClient, config: Dict[str, Any]) -> None:
    """
    Install Docker CE on the automation VM with registry TLS trust.

    Process
    -------
    1. Check if Docker is already installed (idempotent guard).
    2. Add Docker CE official apt repository for Ubuntu 24.04 (noble).
    3. Install docker-ce, docker-ce-cli, containerd.io.
    4. Add gitlab-runner user to the docker group.
    5. Copy CA cert to Docker's cert trust dir for the registry.
    6. Enable and start Docker service.

    Parameters
    ----------
    ssh:
        Connected _SSHClient to the automation VM.
    config:
        Full configuration dict.
    """
    mgmt_ip = config["automation_host"]["networks"]["net0"]["ip"]
    docker_cfg = config["automation_host"].get("docker", {})
    registry_port = docker_cfg.get("registry_port", 5050)
    registry_host = f"{mgmt_ip}:{registry_port}"

    # ------------------------------------------------------------------
    # Idempotency guard
    # ------------------------------------------------------------------
    exit_code, _, _ = ssh.run("which docker", check=False)
    if exit_code == 0:
        logger.info("Docker CE is already installed. Ensuring registry TLS trust ...")
        _setup_docker_registry_trust(ssh, mgmt_ip, registry_port)
        return

    logger.info("Installing Docker CE ...")

    # ------------------------------------------------------------------
    # Docker apt repository (Ubuntu 24.04 noble)
    # ------------------------------------------------------------------
    ssh.run(
        "DEBIAN_FRONTEND=noninteractive apt-get update -qq",
        sudo=True,
        timeout=300,
    )
    ssh.run(
        "DEBIAN_FRONTEND=noninteractive apt-get install -y "
        "ca-certificates curl gnupg",
        sudo=True,
        timeout=120,
    )

    # Add Docker's GPG key (entire pipe must run as root)
    ssh.run("install -m 0755 -d /etc/apt/keyrings", sudo=True)
    ssh.run(
        "bash -c 'curl -fsSL https://download.docker.com/linux/ubuntu/gpg "
        "| gpg --dearmor -o /etc/apt/keyrings/docker.gpg'",
        sudo=True,
        timeout=60,
    )
    ssh.run("chmod a+r /etc/apt/keyrings/docker.gpg", sudo=True)

    # Add Docker repo (entire pipe must run as root)
    ssh.run(
        "bash -c 'echo \"deb [arch=$(dpkg --print-architecture) "
        "signed-by=/etc/apt/keyrings/docker.gpg] "
        "https://download.docker.com/linux/ubuntu "
        "$(. /etc/os-release && echo $VERSION_CODENAME) stable\" "
        "> /etc/apt/sources.list.d/docker.list'",
        sudo=True,
    )

    # Install Docker CE
    ssh.run("DEBIAN_FRONTEND=noninteractive apt-get update -qq", sudo=True, timeout=300)
    ssh.run(
        "DEBIAN_FRONTEND=noninteractive apt-get install -y "
        "docker-ce docker-ce-cli containerd.io docker-buildx-plugin",
        sudo=True,
        timeout=600,
    )
    logger.info("Docker CE installed.")

    # Add gitlab-runner and ssh_user to docker group
    ssh_user = config["automation_host"]["ssh_user"]
    ssh.run("usermod -aG docker gitlab-runner", sudo=True, check=False)
    ssh.run(f"usermod -aG docker {ssh_user}", sudo=True, check=False)
    logger.info("gitlab-runner and %s users added to docker group.", ssh_user)

    # Enable and start Docker
    ssh.run("systemctl enable docker", sudo=True)
    ssh.run("systemctl start docker", sudo=True)
    logger.info("Docker service enabled and started.")

    # ------------------------------------------------------------------
    # Registry TLS trust
    # ------------------------------------------------------------------
    _setup_docker_registry_trust(ssh, mgmt_ip, registry_port)


def _setup_docker_registry_trust(ssh: _SSHClient, mgmt_ip: str, registry_port: int) -> None:
    """
    Configure Docker to trust the self-signed registry certificate.

    Copies the CA cert to Docker's per-registry cert directory so that
    docker pull/push work without insecure-registries configuration.
    """
    registry_host = f"{mgmt_ip}:{registry_port}"
    cert_dir = f"/etc/docker/certs.d/{registry_host}"

    ssh.run(f"mkdir -p {cert_dir}", sudo=True)
    ssh.run(
        f"cp /etc/gitlab/ssl/ca.crt {cert_dir}/ca.crt",
        sudo=True,
    )
    ssh.run(f"chmod a+r {cert_dir}/ca.crt", sudo=True)
    logger.info("Docker registry TLS trust configured for %s", registry_host)

    # Restart Docker to pick up cert changes
    ssh.run("systemctl restart docker", sudo=True, timeout=60)
    logger.info("Docker restarted with registry TLS trust.")


# ---------------------------------------------------------------------------
# 6c. build_runner_image
# ---------------------------------------------------------------------------

def build_runner_image(ssh: _SSHClient, config: Dict[str, Any], token: str) -> None:
    """
    Build the custom Ansible runner Docker image and push to GitLab registry.

    Process
    -------
    1. Create a temp build context directory on VM 102.
    2. Upload Dockerfile, requirements, patch script, CA cert.
    3. docker login to the local registry (HTTPS, self-signed CA trusted).
    4. docker build --no-cache.
    5. docker push to registry.
    6. Prune dangling images.

    Parameters
    ----------
    ssh:
        Connected _SSHClient to the automation VM.
    config:
        Full configuration dict.
    token:
        GitLab personal access token for registry login.
    """
    ah = config["automation_host"]
    mgmt_ip = ah["networks"]["net0"]["ip"]
    docker_cfg = ah.get("docker", {})
    registry_port = docker_cfg.get("registry_port", 5050)
    runner_image = docker_cfg.get("runner_image", "ansible-runner")
    runner_tag = docker_cfg.get("runner_tag", "latest")
    project_name = ah["gitlab"]["project_name"]

    registry_host = f"{mgmt_ip}:{registry_port}"
    full_image = f"{registry_host}/root/{project_name}/{runner_image}:{runner_tag}"
    project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    logger.info("Building runner image: %s", full_image)

    # ------------------------------------------------------------------
    # Create build context on VM
    # ------------------------------------------------------------------
    build_dir = "/tmp/runner-build"
    ssh.run(f"rm -rf {build_dir} && mkdir -p {build_dir}/scripts {build_dir}/certs")

    # Upload build files
    files_to_upload = [
        (os.path.join(project_root, "docker/ansible-runner/Dockerfile"), f"{build_dir}/Dockerfile"),
        (os.path.join(project_root, "requirements.txt"), f"{build_dir}/requirements.txt"),
        (os.path.join(project_root, "requirements.yaml"), f"{build_dir}/requirements.yaml"),
        (os.path.join(project_root, "scripts/patch_dcnm_bug.py"), f"{build_dir}/scripts/patch_dcnm_bug.py"),
    ]

    # CA cert (from local certs dir or from VM)
    ca_crt_local = os.path.join(project_root, "certs", "ca.crt")
    if os.path.isfile(ca_crt_local):
        files_to_upload.append((ca_crt_local, f"{build_dir}/certs/ca.crt"))
    else:
        # Copy from VM's GitLab SSL dir
        ssh.run(f"cp /etc/gitlab/ssl/ca.crt {build_dir}/certs/ca.crt", sudo=True)

    for local_path, remote_path in files_to_upload:
        if os.path.isfile(local_path):
            ssh.put_file(local_path, remote_path)
        else:
            logger.warning("Build file not found: %s", local_path)

    # ------------------------------------------------------------------
    # Docker login to registry
    # ------------------------------------------------------------------
    logger.info("Logging into registry %s ...", registry_host)
    ssh.run(
        f"bash -c \"echo '{token}' | docker login {registry_host} "
        f"--username root --password-stdin\"",
        sudo=True,
        timeout=30,
    )

    # ------------------------------------------------------------------
    # Build image
    # ------------------------------------------------------------------
    logger.info("Building Docker image (--no-cache) ...")
    ssh.run(
        f"docker build --no-cache -t {full_image} {build_dir}",
        sudo=True,
        timeout=600,
    )
    logger.info("Docker image built: %s", full_image)

    # ------------------------------------------------------------------
    # Push to registry
    # ------------------------------------------------------------------
    logger.info("Pushing image to registry ...")
    ssh.run(f"docker push {full_image}", sudo=True, timeout=300)
    logger.info("Image pushed: %s", full_image)

    # ------------------------------------------------------------------
    # Cleanup
    # ------------------------------------------------------------------
    ssh.run(f"rm -rf {build_dir}")
    ssh.run("docker image prune -f", sudo=True, timeout=60, check=False)
    ssh.run(f"docker logout {registry_host}", sudo=True, check=False)
    logger.info("Runner image build complete.")


# ---------------------------------------------------------------------------
# 7. setup_gitlab_project
# ---------------------------------------------------------------------------

def setup_gitlab_project(ssh: _SSHClient, config: Dict[str, Any]) -> str:
    """
    Create the GitLab project and configure CI/CD variables for NDFC automation.

    Steps
    -----
    1. Wait for the GitLab API to be responsive.
    2. Create a root personal access token (PAT) with API scope.
    3. Create the ``evpn-deployer`` project under the root namespace.
    4. Inject CI/CD variables: ND_HOST, ND_DOMAIN, ND_USERNAME, ND_PASSWORD,
       NDFC_SW_USERNAME, NDFC_SW_PASSWORD.
    5. Register a GitLab Runner with shell executor.

    Parameters
    ----------
    ssh:
        Connected _SSHClient to the automation VM.
    config:
        Full configuration dict.

    Returns
    -------
    str
        The GitLab personal access token for the root account. The caller
        uses this token to push the repository.
    """
    gitlab_cfg = config["automation_host"]["gitlab"]
    external_url = gitlab_cfg["external_url"]
    project_name = gitlab_cfg["project_name"]
    root_password = gitlab_cfg["root_password"]
    nd_cfg = config["nexus_dashboard"]
    sw_cfg = config["switches"]

    api_base = f"{external_url}/api/v4"

    # ------------------------------------------------------------------
    # Wait for GitLab API readiness
    # ------------------------------------------------------------------
    logger.info("Waiting for GitLab API at %s ...", api_base)
    _wait_for_http(
        url=f"{api_base}/version",
        timeout_s=300,
        poll_interval_s=20,
        expected_codes=(200, 401),  # 401 = API is up but needs auth
    )
    logger.info("GitLab API is ready.")

    # ------------------------------------------------------------------
    # Create personal access token for root via gitlab-rails runner
    # ------------------------------------------------------------------
    token = _get_or_create_root_pat(ssh, external_url, root_password)

    # ------------------------------------------------------------------
    # Create project (idempotent)
    # ------------------------------------------------------------------
    project_id = _create_gitlab_project(api_base, token, project_name)

    # ------------------------------------------------------------------
    # Inject CI/CD variables
    # ------------------------------------------------------------------
    ci_variables = {
        "ND_HOST": nd_cfg.get("management_ip", ""),
        "ND_DOMAIN": nd_cfg.get("domain", "local"),
        "ND_USERNAME": nd_cfg.get("username", "admin"),
        "ND_PASSWORD": nd_cfg.get("password", ""),
        "NDFC_SW_USERNAME": sw_cfg.get("ndfc_user", "ndfc"),
        "NDFC_SW_PASSWORD": sw_cfg.get("ndfc_password", ""),
    }
    _set_ci_variables(api_base, token, project_id, ci_variables)

    # ------------------------------------------------------------------
    # Add ANSIBLE_VAULT_PASSWORD CI variable
    # ------------------------------------------------------------------
    vault_password = root_password  # Use same password for vault
    _set_ci_variables(api_base, token, project_id, {"ANSIBLE_VAULT_PASSWORD": vault_password})

    # ------------------------------------------------------------------
    # Register GitLab Runner (Docker executor)
    # ------------------------------------------------------------------
    _register_gitlab_runner(ssh, api_base, token, project_id, config)

    return token


def _get_or_create_root_pat(
    ssh: _SSHClient,
    external_url: str,
    root_password: str,
) -> str:
    """
    Create a root personal access token via gitlab-rails runner.

    The token is named ``evpn-deployer-admin`` with api + write_repository scopes.
    If a token with this name already exists it is revoked and recreated to
    ensure we always have a valid, known token.

    Returns the token string.
    """
    token_name = "evpn-deployer-admin"

    ruby_script = textwrap.dedent(f"""
        user = User.find_by(username: 'root')
        existing = user.personal_access_tokens.find_by(name: '{token_name}')
        existing.revoke! if existing && !existing.revoked?
        token = user.personal_access_tokens.create!(
          name: '{token_name}',
          scopes: [:api, :write_repository, :read_repository],
          expires_at: 1.year.from_now
        )
        puts token.token
    """).strip()

    logger.info("Creating GitLab root personal access token '%s' ...", token_name)
    _, token_value, _ = ssh.run(
        f"gitlab-rails runner \"{ruby_script}\"",
        sudo=True,
        timeout=120,
    )

    # gitlab-rails runner may emit extra log lines; the token is the last line
    # that matches the glpat- prefix
    token = None
    for line in token_value.splitlines():
        line = line.strip()
        if line.startswith("glpat-") or (line and not any(
            c in line for c in ["[", "]", "=>", "WARNING", "ERROR", "DEPRECATION"]
        )):
            token = line
    if not token:
        # Fallback: last non-empty line
        lines = [l.strip() for l in token_value.splitlines() if l.strip()]
        token = lines[-1] if lines else ""

    if not token:
        raise AutomationHostError(
            "Failed to extract personal access token from gitlab-rails runner output. "
            f"Raw output: {token_value[:500]}"
        )

    logger.info("Root personal access token created (name=%s).", token_name)
    return token


def _create_gitlab_project(
    api_base: str,
    token: str,
    project_name: str,
) -> int:
    """
    Create a GitLab project via the API. Returns the project ID.

    Idempotent: if the project already exists, returns its existing ID.
    """
    headers = {"PRIVATE-TOKEN": token, "Content-Type": "application/json"}

    # Check if project already exists
    resp = requests.get(
        f"{api_base}/projects",
        headers=headers,
        params={"search": project_name, "owned": True},
        timeout=30,
        verify=False,
    )
    resp.raise_for_status()
    existing = [p for p in resp.json() if p.get("path") == project_name]

    if existing:
        project_id = existing[0]["id"]
        project_url = existing[0].get("http_url_to_repo", "")
        logger.info(
            "GitLab project '%s' already exists (id=%d, url=%s). Skipping creation.",
            project_name, project_id, project_url,
        )
        return project_id

    # Create the project
    payload = {
        "name": project_name,
        "path": project_name,
        "visibility": "private",
        "initialize_with_readme": True,
        "default_branch": "main",
        "description": "EVPN Fabric Deployer - Automated VXLAN/EVPN fabric provisioning",
    }
    resp = requests.post(
        f"{api_base}/projects",
        headers=headers,
        json=payload,
        timeout=30,
        verify=False,
    )
    resp.raise_for_status()
    project_data = resp.json()
    project_id = project_data["id"]
    project_url = project_data.get("http_url_to_repo", "")

    logger.info(
        "GitLab project '%s' created (id=%d, url=%s).",
        project_name, project_id, project_url,
    )
    return project_id


def _set_ci_variables(
    api_base: str,
    token: str,
    project_id: int,
    variables: Dict[str, str],
) -> None:
    """
    Upsert CI/CD variables on the GitLab project.

    Marked as ``masked=True`` and ``protected=False`` so they are available
    on all branches including feature branches used during development.

    Sensitive variables (containing PASSWORD or TOKEN) are also set as
    ``masked=True`` to prevent exposure in job logs.
    """
    headers = {"PRIVATE-TOKEN": token, "Content-Type": "application/json"}

    # Fetch existing variables for idempotency
    resp = requests.get(
        f"{api_base}/projects/{project_id}/variables",
        headers=headers,
        timeout=30,
        verify=False,
    )
    resp.raise_for_status()
    existing_keys = {v["key"] for v in resp.json()}

    for key, value in variables.items():
        is_sensitive = any(s in key.upper() for s in ("PASSWORD", "TOKEN", "SECRET", "KEY"))
        payload = {
            "key": key,
            "value": str(value),
            "protected": False,
            "masked": is_sensitive,
            "raw": False,
            "variable_type": "env_var",
        }

        if key in existing_keys:
            # Update existing variable
            resp = requests.put(
                f"{api_base}/projects/{project_id}/variables/{key}",
                headers=headers,
                json=payload,
                timeout=30,
                verify=False,
            )
            if resp.status_code >= 400 and is_sensitive and resp.status_code == 400:
                # Masking failed - retry unmasked
                payload["masked"] = False
                resp = requests.put(
                    f"{api_base}/projects/{project_id}/variables/{key}",
                    headers=headers,
                    json=payload,
                    timeout=30,
                    verify=False,
                )
            resp.raise_for_status()
            logger.info("CI/CD variable '%s' updated.", key)
        else:
            # Create new variable
            resp = requests.post(
                f"{api_base}/projects/{project_id}/variables",
                headers=headers,
                json=payload,
                timeout=30,
                verify=False,
            )
            if resp.status_code >= 400:
                logger.error(
                    "Failed to create CI/CD variable '%s': %d %s",
                    key, resp.status_code, resp.text,
                )
                # GitLab masking rules: value must be >=8 chars and
                # match Base64 regex. Fall back to unmasked if masking fails.
                if is_sensitive and resp.status_code == 400:
                    logger.warning(
                        "Retrying '%s' as unmasked variable ...", key,
                    )
                    payload["masked"] = False
                    resp = requests.post(
                        f"{api_base}/projects/{project_id}/variables",
                        headers=headers,
                        json=payload,
                        timeout=30,
                        verify=False,
                    )
                    if resp.status_code < 400:
                        logger.info("CI/CD variable '%s' created (masked=False, fallback).", key)
                        continue
                resp.raise_for_status()
            logger.info("CI/CD variable '%s' created (masked=%s).", key, is_sensitive)


def _register_gitlab_runner(
    ssh: _SSHClient,
    api_base: str,
    token: str,
    project_id: int,
    config: Dict[str, Any],
) -> None:
    """
    Install and register a GitLab Runner with Docker executor on the automation VM.

    The runner uses Docker executor with host networking, giving containers
    direct access to both the management (192.168.1.0/24) and fabric
    (172.16.1.0/24) networks. The default image is the custom ansible-runner
    from the local Container Registry.

    Idempotent: skips registration if a runner is already registered.

    Parameters
    ----------
    ssh:
        Connected _SSHClient to the automation VM.
    api_base:
        GitLab API base URL (e.g. https://192.168.1.252/api/v4).
    token:
        GitLab personal access token.
    project_id:
        GitLab project ID.
    config:
        Full configuration dict.
    """
    ah = config["automation_host"]
    mgmt_ip = ah["networks"]["net0"]["ip"]
    docker_cfg = ah.get("docker", {})
    registry_port = docker_cfg.get("registry_port", 5050)
    runner_image = docker_cfg.get("runner_image", "ansible-runner")
    runner_tag = docker_cfg.get("runner_tag", "latest")
    network_mode = docker_cfg.get("network_mode", "host")
    project_name = ah["gitlab"]["project_name"]

    registry_host = f"{mgmt_ip}:{registry_port}"
    default_image = f"{registry_host}/root/{project_name}/{runner_image}:{runner_tag}"

    # Check if runner is already installed and registered
    exit_code, _, _ = ssh.run("which gitlab-runner", check=False)
    if exit_code == 0:
        exit_code2, runner_list, _ = ssh.run(
            "gitlab-runner list 2>&1", sudo=True, check=False
        )
        if "Executor" in runner_list:
            logger.info("GitLab Runner already registered. Updating config ...")
            _update_runner_config(ssh, default_image, network_mode, registry_host)
            return

    # Install gitlab-runner if absent
    if exit_code != 0:
        logger.info("Installing GitLab Runner ...")
        ssh.run(
            "curl -fsSL https://packages.gitlab.com/install/repositories/"
            "runner/gitlab-runner/script.deb.sh | sudo bash",
            sudo=False,
            timeout=120,
        )
        ssh.run(
            "DEBIAN_FRONTEND=noninteractive apt-get install -y gitlab-runner",
            sudo=True,
            timeout=300,
        )
        logger.info("GitLab Runner installed.")

    # Copy CA cert for runner TLS verification
    ssh.run("mkdir -p /etc/gitlab-runner/certs", sudo=True)
    ssh.run(
        "cp /etc/gitlab/ssl/ca.crt /etc/gitlab-runner/certs/ca.crt",
        sudo=True,
    )

    # Obtain a runner registration token via the API (GitLab 16+ uses runner tokens)
    headers = {"PRIVATE-TOKEN": token, "Content-Type": "application/json"}

    resp = requests.post(
        f"{api_base}/user/runners",
        headers=headers,
        json={
            "runner_type": "project_type",
            "project_id": project_id,
            "description": "automation-host-docker-runner",
            "tag_list": ["ansible", "evpn", "docker"],
            "run_untagged": True,
        },
        timeout=30,
        verify=False,
    )
    resp.raise_for_status()
    runner_token = resp.json().get("token", "")

    if not runner_token:
        raise AutomationHostError(
            "Failed to obtain runner registration token from GitLab API. "
            f"Response: {resp.json()}"
        )

    # The registration URL base (strip /api/v4)
    gitlab_url = api_base.replace("/api/v4", "")

    logger.info("Registering GitLab Runner (Docker executor, host networking) ...")
    # Note: With runner auth tokens (glrt-*), tags, run_untagged, locked,
    # etc. must be set via the API (done above), NOT on the register command.
    ssh.run(
        f"gitlab-runner register"
        f" --non-interactive"
        f" --url '{gitlab_url}'"
        f" --token '{runner_token}'"
        f" --executor docker"
        f" --docker-image '{default_image}'"
        f" --docker-network-mode {network_mode}"
        f" --docker-pull-policy if-not-present"
        f" --tls-ca-file /etc/gitlab-runner/certs/ca.crt",
        sudo=True,
        timeout=60,
    )

    # Update config.toml with additional Docker settings
    _update_runner_config(ssh, default_image, network_mode, registry_host)

    # Enable and start the runner service
    ssh.run("systemctl enable gitlab-runner", sudo=True)
    ssh.run("systemctl restart gitlab-runner", sudo=True)

    logger.info("GitLab Runner registered with Docker executor (image=%s).", default_image)


def _update_runner_config(
    ssh: _SSHClient,
    default_image: str,
    network_mode: str,
    registry_host: str,
) -> None:
    """
    Patch the GitLab Runner config.toml with Docker-specific settings.

    Ensures pull_policy, network_mode, and volumes are correctly set even
    after re-registration.
    """
    # Ensure pull_policy is set to if-not-present in config.toml
    exit_code, config_content, _ = ssh.run(
        "cat /etc/gitlab-runner/config.toml",
        sudo=True,
        check=False,
    )
    if exit_code != 0:
        logger.warning("Could not read runner config.toml. Skipping config update.")
        return

    # Add /etc/gitlab/ssl volume for TLS certs if not already present
    if '/etc/gitlab/ssl' not in config_content:
        # Replace the existing volumes line to include the TLS cert mount
        ssh.run(
            "bash -c 'python3 -c \""
            "import re\\n"
            "with open(\\\"/etc/gitlab-runner/config.toml\\\") as f:\\n"
            "    c = f.read()\\n"
            "c = re.sub("
            "r\\\"volumes = \\\\[(.*?)\\\\]\\\","
            "lambda m: \\\"volumes = [\\\" + m.group(1) + \\\", \\\\\\\"/etc/gitlab/ssl:/etc/gitlab/ssl:ro\\\\\\\"]\\\" "
            "if \\\"/etc/gitlab/ssl\\\" not in m.group(1) else m.group(0),"
            "c)\\n"
            "with open(\\\"/etc/gitlab-runner/config.toml\\\", \\\"w\\\") as f:\\n"
            "    f.write(c)\\n"
            "\"'",
            sudo=True,
            check=False,
        )

    ssh.run("systemctl restart gitlab-runner", sudo=True, check=False)
    logger.debug("Runner config.toml updated.")


# ---------------------------------------------------------------------------
# 7. push_repo_to_gitlab
# ---------------------------------------------------------------------------

def push_repo_to_gitlab(config: Dict[str, Any], token: str) -> None:
    """
    Push the local evpn-deployer repository to the GitLab instance on VM 102.

    The remote is added as ``gitlab-local`` to avoid overwriting any existing
    ``origin`` remote. The push targets the ``main`` branch.

    Authentication uses the root personal access token embedded in the HTTP
    remote URL (standard GitLab token auth pattern).

    Parameters
    ----------
    config:
        Full configuration dict.
    token:
        GitLab personal access token obtained during ``setup_gitlab_project``.
    """
    gitlab_cfg = config["automation_host"]["gitlab"]
    external_url = gitlab_cfg["external_url"]
    project_name = gitlab_cfg["project_name"]

    # Determine the local project root (parent of this file's lib/ directory)
    project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    # Construct authenticated remote URL
    # Format: http://root:<token>@<host>/root/<project>.git
    host_part = external_url.lstrip("http://").lstrip("https://")
    scheme = "https" if external_url.startswith("https://") else "http"
    remote_url = f"{scheme}://root:{token}@{host_part}/root/{project_name}.git"

    remote_name = "gitlab-local"

    logger.info(
        "Pushing local repo at '%s' to GitLab remote '%s' ...",
        project_root, remote_name,
    )

    def _run_git(args: list[str], cwd: str, check: bool = True) -> subprocess.CompletedProcess:
        # Set GIT_SSL_NO_VERIFY for self-signed certs
        git_env = os.environ.copy()
        git_env["GIT_SSL_NO_VERIFY"] = "true"
        result = subprocess.run(
            ["git"] + args,
            cwd=cwd,
            capture_output=True,
            text=True,
            env=git_env,
        )
        if check and result.returncode != 0:
            raise AutomationHostError(
                f"git {' '.join(args)} failed (exit={result.returncode}):\n"
                f"  STDOUT: {result.stdout[:300]}\n"
                f"  STDERR: {result.stderr[:300]}"
            )
        return result

    # Ensure we are in a git repo
    result = _run_git(["rev-parse", "--git-dir"], project_root, check=False)
    if result.returncode != 0:
        raise AutomationHostError(
            f"'{project_root}' is not a git repository. Cannot push to GitLab."
        )

    # Add or update the remote
    result = _run_git(
        ["remote", "get-url", remote_name], project_root, check=False
    )
    if result.returncode == 0:
        # Remote exists - update URL
        _run_git(["remote", "set-url", remote_name, remote_url], project_root)
        logger.debug("Updated existing git remote '%s'.", remote_name)
    else:
        # Add new remote
        _run_git(["remote", "add", remote_name, remote_url], project_root)
        logger.debug("Added git remote '%s'.", remote_name)

    # Unprotect the main branch via API so we can push (GitLab protects by default)
    import urllib3 as _urllib3
    _urllib3.disable_warnings(_urllib3.exceptions.InsecureRequestWarning)
    api_base = f"{external_url}/api/v4"
    api_headers = {"PRIVATE-TOKEN": token}

    # Get project ID
    resp = requests.get(
        f"{api_base}/projects",
        headers=api_headers,
        params={"search": project_name},
        timeout=30,
        verify=False,
    )
    project_id = None
    if resp.status_code == 200:
        for p in resp.json():
            if p.get("path") == project_name:
                project_id = p["id"]
                break

    if project_id:
        # Remove branch protection on main
        requests.delete(
            f"{api_base}/projects/{project_id}/protected_branches/main",
            headers=api_headers,
            timeout=30,
            verify=False,
        )
        logger.debug("Unprotected 'main' branch for push.")

    # Push to main branch
    logger.info("Pushing to %s/root/%s.git (branch: main) ...", external_url, project_name)
    _run_git(
        ["push", "--force", remote_name, "HEAD:main"],
        project_root,
    )

    # Re-protect main branch after push
    if project_id:
        requests.post(
            f"{api_base}/projects/{project_id}/protected_branches",
            headers=api_headers,
            json={"name": "main", "push_access_level": 40, "merge_access_level": 40},
            timeout=30,
            verify=False,
        )
        logger.debug("Re-protected 'main' branch.")

    # Remove the token from the remote URL for security (replace with tokenless URL)
    safe_url = f"{scheme}://{host_part}/root/{project_name}.git"
    _run_git(["remote", "set-url", remote_name, safe_url], project_root)

    logger.info(
        "Repository successfully pushed to GitLab: %s/root/%s",
        external_url, project_name,
    )


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def setup_automation_host(config: Dict[str, Any]) -> None:
    """
    Orchestrate the full automation host provisioning lifecycle.

    Execution order
    ---------------

      Phase 0c-1   create_vm()             Create VM 102 on Proxmox (idempotent)
      Phase 0c-2   wait_for_vm_ready()     Block until Ubuntu installation completes
      Phase 0c-2b  generate_tls_certs()    Generate + deploy self-signed TLS certs
      Phase 0c-3   install_gitlab()        GitLab CE with HTTPS + Container Registry
      Phase 0c-3b  install_docker()        Docker CE with registry TLS trust
      Phase 0c-4   install_ansible()       ansible-core + galaxy collections
      Phase 0c-4b  build_runner_image()    Build + push ansible-runner to registry
      Phase 0c-5   setup_gitlab_project()  Project creation + CI/CD vars + runner
      Phase 0c-6   push_repo_to_gitlab()   Push evpn-deployer repo via HTTPS

    Each phase is idempotent and logs its start/completion. If any phase fails
    an AutomationHostError is raised with sufficient context for diagnosis.

    Parameters
    ----------
    config:
        Full configuration dict loaded from config.yaml via
        ``lib.config_loader.get_config()``.
    """
    proxmox_cfg = config["proxmox"]
    ah_cfg = config["automation_host"]
    mgmt_ip = ah_cfg["networks"]["net0"]["ip"]
    ssh_user = ah_cfg["ssh_user"]
    docker_cfg = ah_cfg.get("docker", {})
    registry_port = docker_cfg.get("registry_port", 5050)

    logger.info(
        "=== Phase 0c: Automation Host Provisioning ==="
        "\n  VM ID:       %d"
        "\n  Hostname:    %s"
        "\n  Management:  %s (HTTPS)"
        "\n  Fabric:      %s"
        "\n  Registry:    %s:%d"
        "\n  Proxmox:     %s",
        ah_cfg["vm_id"],
        ah_cfg["hostname"],
        mgmt_ip,
        ah_cfg["networks"]["net1"]["ip"],
        mgmt_ip,
        registry_port,
        proxmox_cfg["host"],
    )

    # ------------------------------------------------------------------
    # Phase 0c-1: Create VM on Proxmox
    # ------------------------------------------------------------------
    logger.info("--- Phase 0c-1: Creating VM on Proxmox ---")
    with _SSHClient(proxmox_cfg["host"], proxmox_cfg["ssh_user"]) as proxmox_ssh:
        create_vm(proxmox_ssh, config)
    logger.info("Phase 0c-1 complete.")

    # ------------------------------------------------------------------
    # Phase 0c-2: Wait for Ubuntu autoinstall to complete
    # ------------------------------------------------------------------
    logger.info("--- Phase 0c-2: Waiting for Ubuntu installation to complete ---")
    wait_for_vm_ready(config)
    logger.info("Phase 0c-2 complete.")

    # ------------------------------------------------------------------
    # Phase 0c-2b: Generate and deploy TLS certificates
    # ------------------------------------------------------------------
    logger.info("--- Phase 0c-2b: Generating TLS certificates ---")
    generate_tls_certs(config)
    logger.info("Phase 0c-2b complete.")

    # ------------------------------------------------------------------
    # Phases 0c-3 through 0c-5: GitLab, Docker, Ansible, runner, project
    # ------------------------------------------------------------------
    gitlab_token: Optional[str] = None

    with _SSHClient(mgmt_ip, ssh_user) as vm_ssh:
        # Phase 0c-3: GitLab CE with HTTPS + Container Registry
        logger.info("--- Phase 0c-3: Installing GitLab CE (HTTPS + Registry) ---")
        install_gitlab(vm_ssh, config)
        logger.info("Phase 0c-3 complete.")

        # Phase 0c-3b: Docker CE with registry TLS trust
        logger.info("--- Phase 0c-3b: Installing Docker CE ---")
        install_docker(vm_ssh, config)
        logger.info("Phase 0c-3b complete.")

        # Phase 0c-4: Ansible + collections (kept for local Ansible on VM)
        logger.info("--- Phase 0c-4: Installing Ansible and Galaxy collections ---")
        install_ansible(vm_ssh, config)
        logger.info("Phase 0c-4 complete.")

        # Phase 0c-5: GitLab project + CI/CD variables + Docker runner
        logger.info("--- Phase 0c-5: Configuring GitLab project and CI/CD ---")
        gitlab_token = setup_gitlab_project(vm_ssh, config)
        logger.info("Phase 0c-5 complete.")

        # Phase 0c-4b: Build + push ansible-runner image to registry
        if gitlab_token:
            logger.info("--- Phase 0c-4b: Building runner Docker image ---")
            build_runner_image(vm_ssh, config, gitlab_token)
            logger.info("Phase 0c-4b complete.")
        else:
            logger.warning("No GitLab token. Skipping runner image build.")

    # ------------------------------------------------------------------
    # Phase 0c-6: Push repository to GitLab
    # ------------------------------------------------------------------
    logger.info("--- Phase 0c-6: Pushing evpn-deployer repo to GitLab ---")
    if gitlab_token:
        push_repo_to_gitlab(config, gitlab_token)
    else:
        logger.warning(
            "No GitLab token available. Skipping repo push. "
            "Push manually: git remote add gitlab-local %s/root/%s.git",
            ah_cfg["gitlab"]["external_url"],
            ah_cfg["gitlab"]["project_name"],
        )
    logger.info("Phase 0c-6 complete.")

    logger.info(
        "=== Phase 0c Complete: Automation Host Ready ==="
        "\n  GitLab UI:    %s"
        "\n  Registry:     https://%s:%d"
        "\n  GitLab Login: root / %s"
        "\n  Project:      %s/root/%s"
        "\n  Runner:       Docker executor (host networking)"
        "\n  SSH Access:   ssh %s@%s"
        "\n  Fabric net:   %s (ens19)",
        ah_cfg["gitlab"]["external_url"],
        mgmt_ip,
        registry_port,
        ah_cfg["gitlab"]["root_password"],
        ah_cfg["gitlab"]["external_url"],
        ah_cfg["gitlab"]["project_name"],
        ssh_user,
        mgmt_ip,
        ah_cfg["networks"]["net1"]["ip"],
    )
