"""
cml_manager.py - CML Lab Lifecycle Management (Phase 1)

Handles the full Phase 1 pipeline for the EVPN Fabric Deployer:

  1. Authenticate against the CML REST API.
  2. Remove any pre-existing lab that would conflict with the target name.
  3. Import and start a fresh lab from a YAML topology definition.
  4. Wait for every N9Kv switch node to reach the BOOTED state.
  5. SSH into each switch and harvest the chassis serial number.

The only public entry-point for end-to-end orchestration is ``run_phase1()``.
All other functions are composable helpers that can be called individually
for testing or partial re-runs.

Usage
-----
    from lib.cml_manager import run_phase1

    serials = run_phase1(config)
    # {'Spine-1': '9A3H4URJFLT', 'Leaf-1': 'ABCD1234EFG', ...}

External dependencies
---------------------
    virl2_client  - Cisco CML Python client (pip install virl2-client)
    netmiko       - Multi-vendor SSH library (pip install netmiko)
    urllib3       - Bundled with requests; used to suppress self-signed cert warnings
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any, Dict, List, Optional

import urllib3

# Suppress InsecureRequestWarning for the self-signed certificate on the CML
# API endpoint.  This must be done before any virl2_client import so that the
# underlying requests session inherits the suppressed state.
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Internal constants
# ---------------------------------------------------------------------------

#: Target state reported by CML for a fully booted node.
_BOOTED_STATE: str = "BOOTED"

#: How many seconds to wait between node-state polls.
_POLL_INTERVAL_SECONDS: int = 30

#: Maximum SSH connection attempts per switch before giving up.
_SSH_MAX_RETRIES: int = 3

#: Seconds between consecutive SSH retry attempts.
_SSH_RETRY_DELAY_SECONDS: int = 15

#: Regex that matches the chassis serial from NX-OS "show inventory".
#  NDFC uses the chassis serial, NOT the Processor Board ID from "show
#  version" (which is the SUP serial on N9Kv and may differ from chassis).
#  Example inventory line:
#    NAME: "Chassis", ... SN: 9HU3CMWGGXD
_CHASSIS_SERIAL_RE = re.compile(
    r'NAME:\s*"Chassis".*?SN:\s*(\S+)', re.IGNORECASE | re.DOTALL
)

#: Fallback regex for "show version" Processor Board ID (used if
#  "show inventory" parsing fails).
_SERIAL_RE = re.compile(r"Processor Board ID\s+(\S+)", re.IGNORECASE)


# ---------------------------------------------------------------------------
# CML client factory
# ---------------------------------------------------------------------------

def get_cml_client(config: Dict[str, Any]):
    """Create and return an authenticated CML ``ClientLibrary`` instance.

    The client connects over HTTPS using the host, port, and credentials
    defined in ``config['cml']``.  TLS certificate verification is disabled
    because CML ships with a self-signed certificate.

    Parameters
    ----------
    config:
        Full project configuration dict (as returned by
        ``lib.config_loader.get_config()``).

    Returns
    -------
    virl2_client.ClientLibrary
        An authenticated CML client ready for API calls.

    Raises
    ------
    Exception
        Any network or authentication error propagates from virl2_client.
    """
    from virl2_client import ClientLibrary  # imported here to keep the module

    # importable even when the optional dependency is absent (e.g. unit tests
    # that mock this function).

    cml_cfg = config["cml"]
    url = f"https://{cml_cfg['host']}:{cml_cfg['api_port']}"

    logger.info(
        "Connecting to CML API at %s as user '%s'.", url, cml_cfg["api_user"]
    )

    client = ClientLibrary(
        url,
        cml_cfg["api_user"],
        cml_cfg["api_password"],
        ssl_verify=False,
    )

    logger.info("CML client authenticated successfully.")
    return client


# ---------------------------------------------------------------------------
# Lab cleanup
# ---------------------------------------------------------------------------

def cleanup_existing_lab(config: Dict[str, Any]) -> None:
    """Find and permanently remove an existing lab that matches the target name.

    If no matching lab exists the function returns without error.  If a lab
    is found it is stopped (if currently running), wiped, and then removed
    so that a clean re-deploy can proceed.

    Parameters
    ----------
    config:
        Full project configuration dict.
    """
    lab_name: str = config["cml"]["lab_name"]
    logger.info("Checking for existing CML lab named '%s'.", lab_name)

    client = get_cml_client(config)

    # virl2_client returns all labs owned by the authenticated user.
    all_labs = client.all_labs()
    target_lab = None

    for lab in all_labs:
        if lab.title == lab_name:
            target_lab = lab
            break

    if target_lab is None:
        logger.info(
            "No existing lab named '%s' found. Nothing to clean up.", lab_name
        )
        return

    logger.info(
        "Found existing lab '%s' (id=%s). Beginning removal.",
        lab_name,
        target_lab.id,
    )

    # Stop the lab first if it is in a running or active state.
    try:
        lab_state: str = target_lab.state()
        if lab_state not in ("DEFINED_ON_CORE", "STOPPED"):
            logger.info(
                "Lab '%s' is currently in state '%s'. Stopping it before removal.",
                lab_name,
                lab_state,
            )
            target_lab.stop()
            logger.info("Lab '%s' stopped.", lab_name)
        else:
            logger.info(
                "Lab '%s' is already in state '%s'. No stop required.",
                lab_name,
                lab_state,
            )
    except Exception as exc:  # noqa: BLE001
        # A failure to stop is non-fatal; we still attempt the wipe.
        logger.warning(
            "Could not determine or stop lab '%s' state: %s. Proceeding with wipe.",
            lab_name,
            exc,
        )

    # Wipe removes all node configurations and frees allocated resources.
    logger.info("Wiping lab '%s'.", lab_name)
    target_lab.wipe(wait=True)
    logger.info("Lab '%s' wiped.", lab_name)

    # Remove deletes the lab definition from the CML catalogue.
    logger.info("Removing lab '%s' from CML.", lab_name)
    target_lab.remove()
    logger.info("Lab '%s' removed successfully.", lab_name)


# ---------------------------------------------------------------------------
# Topology deployment
# ---------------------------------------------------------------------------

def deploy_topology(config: Dict[str, Any], topology_yaml: str):
    """Import a YAML topology into CML and start the lab.

    Parameters
    ----------
    config:
        Full project configuration dict.
    topology_yaml:
        A string containing the CML topology YAML (as generated by
        ``lib.topology_builder``).

    Returns
    -------
    virl2_client.models.lab.Lab
        The running CML lab object.

    Raises
    ------
    Exception
        Propagated from virl2_client on import or start failures.
    """
    lab_name: str = config["cml"]["lab_name"]
    client = get_cml_client(config)

    logger.info("Importing topology into CML as lab '%s'.", lab_name)
    lab = client.import_lab(topology_yaml, title=lab_name)
    logger.info(
        "Topology imported. Lab ID: %s | Node count: %d.",
        lab.id,
        len(lab.nodes()),
    )

    logger.info("Starting lab '%s' (id=%s).", lab_name, lab.id)
    lab.start()
    logger.info("Lab '%s' start command issued successfully.", lab_name)

    return lab


# ---------------------------------------------------------------------------
# Boot-state polling
# ---------------------------------------------------------------------------

def wait_for_switches_ready(
    config: Dict[str, Any],
    lab,
    timeout: int = 900,
) -> None:
    """Block until every configured switch node reports the BOOTED state.

    The function polls each N9Kv node defined in ``config['switches']['nodes']``
    every ``_POLL_INTERVAL_SECONDS`` seconds.  Progress is logged on each poll
    cycle so that the operator can see how many nodes have come up.

    Parameters
    ----------
    config:
        Full project configuration dict.
    lab:
        The running CML lab object returned by ``deploy_topology()``.
    timeout:
        Maximum number of seconds to wait before raising ``TimeoutError``.
        Defaults to 900 seconds (15 minutes).

    Raises
    ------
    TimeoutError
        If one or more switch nodes have not reached ``BOOTED`` within
        *timeout* seconds.
    ValueError
        If a node name listed in the config cannot be found in the CML lab.
    """
    switch_names: List[str] = [
        sw["name"] for sw in config["switches"]["nodes"]
    ]
    total: int = len(switch_names)
    lab_name: str = config["cml"]["lab_name"]

    logger.info(
        "Waiting for %d switch node(s) to boot in lab '%s' "
        "(timeout=%ds, poll_interval=%ds): %s",
        total,
        lab_name,
        timeout,
        _POLL_INTERVAL_SECONDS,
        switch_names,
    )

    # Build a lookup from node name -> node object once, up front.
    lab_nodes = {node.label: node for node in lab.nodes()}
    missing = [name for name in switch_names if name not in lab_nodes]
    if missing:
        raise ValueError(
            f"The following switch node(s) defined in config were not found "
            f"in CML lab '{lab_name}': {missing}. "
            f"Available nodes: {list(lab_nodes.keys())}"
        )

    deadline: float = time.monotonic() + timeout

    while True:
        booted: List[str] = []
        pending: List[str] = []

        for name in switch_names:
            node = lab_nodes[name]
            try:
                state: str = node.state
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Could not read state for node '%s': %s. Treating as pending.",
                    name,
                    exc,
                )
                pending.append(name)
                continue

            if state == _BOOTED_STATE:
                booted.append(name)
            else:
                pending.append(name)

        logger.info(
            "%d/%d switches booted. Pending: %s",
            len(booted),
            total,
            pending if pending else "none",
        )

        if not pending:
            logger.info(
                "All %d switch node(s) have reached state '%s'.",
                total,
                _BOOTED_STATE,
            )
            return

        elapsed: float = time.monotonic()
        if elapsed >= deadline:
            raise TimeoutError(
                f"Timed out after {timeout}s waiting for switch node(s) to boot "
                f"in lab '{lab_name}'. Still pending: {pending}."
            )

        remaining: float = deadline - elapsed
        sleep_time: float = min(_POLL_INTERVAL_SECONDS, remaining)
        logger.debug(
            "Sleeping %.0fs before next state poll (%.0fs remaining before timeout).",
            sleep_time,
            remaining,
        )
        time.sleep(sleep_time)


# ---------------------------------------------------------------------------
# Serial number collection via SSH
# ---------------------------------------------------------------------------

def _parse_serial_number(
    show_inventory_output: str,
    show_version_output: str = "",
) -> Optional[str]:
    """Extract the chassis serial number from NX-OS command output.

    Preferred source is ``show inventory`` (chassis SN), because NDFC uses
    the chassis serial for switch identification.  On N9Kv the Processor
    Board ID from ``show version`` is the *SUP* serial, which can differ
    from the chassis serial and will cause VRF attachment failures in NDFC.

    Falls back to ``show version`` Processor Board ID if the inventory
    parse fails.

    Parameters
    ----------
    show_inventory_output:
        Raw text returned by ``show inventory``.
    show_version_output:
        Raw text returned by ``show version`` (optional fallback).

    Returns
    -------
    str or None
        The serial number string, or ``None`` if parsing failed.
    """
    # Primary: chassis serial from "show inventory"
    match = _CHASSIS_SERIAL_RE.search(show_inventory_output)
    if match:
        return match.group(1)

    # Fallback: Processor Board ID from "show version"
    if show_version_output:
        match = _SERIAL_RE.search(show_version_output)
        if match:
            return match.group(1)

    return None


def _open_proxmox_jump_ssh(config: Dict[str, Any]):
    """Open an SSH connection to Proxmox for use as a jump host.

    Proxmox has vmbr1 on the 172.16.1.0/24 network and can reach the
    switch management interfaces directly. Key-based auth is used since
    SSH keys are deployed to Proxmox.

    Returns
    -------
    paramiko.SSHClient
        Connected SSH client to the Proxmox host.
    """
    import paramiko

    host = config["proxmox"]["host"]
    user = config["proxmox"]["ssh_user"]

    logger.debug("Opening jump SSH to Proxmox %s@%s", user, host)
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    client.connect(
        hostname=host,
        username=user,
        timeout=30,
    )
    return client


def _ssh_collect_serial(
    switch: Dict[str, Any],
    config: Dict[str, Any],
) -> Optional[str]:
    """SSH to a switch via Proxmox jump host and return its serial number.

    The deployer host may not have direct L3 connectivity to the switch
    management network (172.16.1.0/24, internal vmbr1). This function uses
    Proxmox as an SSH jump host, since Proxmox owns vmbr1 and can route
    directly to the switch management IPs.

    Retries up to ``_SSH_MAX_RETRIES`` times with a delay of
    ``_SSH_RETRY_DELAY_SECONDS`` between attempts.

    Parameters
    ----------
    switch:
        A single entry from ``config['switches']['nodes']`` containing at
        minimum ``name`` and ``mgmt_ip``.
    config:
        Full project configuration dict.

    Returns
    -------
    str or None
        The parsed serial number, or ``None`` if every attempt failed.
    """
    from netmiko import ConnectHandler
    from netmiko.exceptions import NetmikoAuthenticationException, NetmikoTimeoutException
    import paramiko
    import socket

    switch_name: str = switch["name"]
    mgmt_ip: str = switch["mgmt_ip"]

    proxmox_host = config["proxmox"]["host"]
    proxmox_user = config["proxmox"]["ssh_user"]

    sw_user = config["switches"]["ndfc_user"]
    sw_password = config["switches"]["ndfc_password"]

    for attempt in range(1, _SSH_MAX_RETRIES + 1):
        logger.info(
            "SSH attempt %d/%d to switch '%s' at %s (via Proxmox jump host %s).",
            attempt,
            _SSH_MAX_RETRIES,
            switch_name,
            mgmt_ip,
            proxmox_host,
        )
        jump_ssh = None
        try:
            # Step 1: Connect to Proxmox as jump host (key-based auth)
            jump_ssh = paramiko.SSHClient()
            jump_ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            jump_ssh.connect(
                hostname=proxmox_host,
                username=proxmox_user,
                timeout=30,
            )

            # Step 2: Open a channel through the jump host to the switch
            jump_transport = jump_ssh.get_transport()
            dest_addr = (mgmt_ip, 22)
            local_addr = ("127.0.0.1", 0)
            jump_channel = jump_transport.open_channel(
                "direct-tcpip", dest_addr, local_addr, timeout=30,
            )

            # Step 3: Use netmiko through the proxied channel
            device_params: Dict[str, Any] = {
                "device_type": "cisco_nxos",
                "host": mgmt_ip,
                "username": sw_user,
                "password": sw_password,
                "timeout": 30,
                "sock": jump_channel,
            }

            with ConnectHandler(**device_params) as conn:
                logger.debug(
                    "SSH session established to '%s' via Proxmox jump. "
                    "Running 'show inventory' for chassis serial.",
                    switch_name,
                )
                inv_output: str = conn.send_command("show inventory")
                ver_output: str = conn.send_command("show version")

            serial: Optional[str] = _parse_serial_number(
                inv_output, ver_output
            )
            if serial:
                logger.info(
                    "Collected serial number for '%s': %s.", switch_name, serial
                )
                return serial

            logger.warning(
                "Connected to '%s' but chassis serial not found in "
                "'show inventory' or 'show version'. Inventory snippet: %.200s",
                switch_name,
                inv_output,
            )
            return None

        except NetmikoAuthenticationException as exc:
            logger.error(
                "Authentication failed for switch '%s' at %s: %s. "
                "Check ndfc_user / ndfc_password in config.",
                switch_name,
                mgmt_ip,
                exc,
            )
            return None

        except (NetmikoTimeoutException, socket.timeout, OSError) as exc:
            logger.warning(
                "SSH timeout on attempt %d/%d for switch '%s' (%s): %s.",
                attempt,
                _SSH_MAX_RETRIES,
                switch_name,
                mgmt_ip,
                exc,
            )

        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "SSH error on attempt %d/%d for switch '%s' (%s): %s.",
                attempt,
                _SSH_MAX_RETRIES,
                switch_name,
                mgmt_ip,
                exc,
            )

        finally:
            if jump_ssh:
                try:
                    jump_ssh.close()
                except Exception:
                    pass

        if attempt < _SSH_MAX_RETRIES:
            logger.info(
                "Retrying SSH to '%s' in %ds.", switch_name, _SSH_RETRY_DELAY_SECONDS
            )
            time.sleep(_SSH_RETRY_DELAY_SECONDS)

    logger.error(
        "All %d SSH attempts to switch '%s' (%s) failed. "
        "Serial number could not be collected.",
        _SSH_MAX_RETRIES,
        switch_name,
        mgmt_ip,
    )
    return None


def collect_serial_numbers(config: Dict[str, Any]) -> Dict[str, str]:
    """SSH into every configured switch and collect its chassis serial number.

    Iterates through ``config['switches']['nodes']``, opens an SSH session
    to each switch, runs ``show version``, and parses the ``Processor Board ID``
    field.  Each switch is attempted up to ``_SSH_MAX_RETRIES`` times to
    handle devices that are still finishing their boot sequence.

    Parameters
    ----------
    config:
        Full project configuration dict.

    Returns
    -------
    dict
        Mapping of switch name to serial number string.
        Example: ``{'Spine-1': '9A3H4URJFLT', 'Leaf-1': 'ZXYW9876543'}``.
        Switches whose serial could not be collected are omitted from the dict
        and a warning is logged.
    """
    nodes: List[Dict[str, Any]] = config["switches"]["nodes"]
    serial_map: Dict[str, str] = {}

    logger.info(
        "Beginning serial number collection for %d switch(es).", len(nodes)
    )

    for switch in nodes:
        switch_name: str = switch["name"]
        serial: Optional[str] = _ssh_collect_serial(switch, config)
        if serial:
            serial_map[switch_name] = serial
        else:
            logger.warning(
                "Serial number for switch '%s' could not be determined and "
                "will be absent from the result set.",
                switch_name,
            )

    logger.info(
        "Serial collection complete. Collected %d/%d serial(s): %s",
        len(serial_map),
        len(nodes),
        serial_map,
    )
    return serial_map


# ---------------------------------------------------------------------------
# Phase 1 orchestrator
# ---------------------------------------------------------------------------

def run_phase1(config: Dict[str, Any]) -> Dict[str, str]:
    """Orchestrate the full Phase 1 pipeline.

    Phase 1 steps
    -------------
    1. Generate the CML topology YAML via ``lib.topology_builder``.
    2. Remove any pre-existing lab with the same name (``cleanup_existing_lab``).
    3. Import and start the fresh lab (``deploy_topology``).
    4. Wait for all switch nodes to reach BOOTED state
       (``wait_for_switches_ready``).
    5. SSH into each switch and collect its serial number
       (``collect_serial_numbers``).

    The collected serial numbers are required by downstream phases (NDFC
    onboarding) that use them to associate switches with fabric roles.

    Parameters
    ----------
    config:
        Full project configuration dict (as returned by
        ``lib.config_loader.get_config()``).

    Returns
    -------
    dict
        Mapping of switch name to serial number string, e.g.::

            {
                'Spine-1': '9A3H4URJFLT',
                'Spine-2': 'BFGH5678IJK',
                'Leaf-1':  'ZXYW9876543',
                'Leaf-2':  'QRST1122334',
            }

    Raises
    ------
    TimeoutError
        If switches do not reach the BOOTED state within the allowed window.
    ImportError
        If ``lib.topology_builder`` is not available in the Python path.
    Exception
        Any unhandled error from virl2_client or netmiko propagates upward.
    """
    from lib import topology_builder  # local import to avoid circular deps

    lab_name: str = config["cml"]["lab_name"]
    logger.info(
        "=== Phase 1: CML Lab Deployment starting for lab '%s' ===", lab_name
    )

    # Step 1 - Generate topology YAML.
    logger.info("Step 1/5: Generating topology YAML.")
    topology_yaml: str = topology_builder.generate_topology(config)
    logger.info("Topology YAML generated (%d bytes).", len(topology_yaml))

    # Step 2 - Remove any conflicting lab.
    logger.info("Step 2/5: Cleaning up any existing lab named '%s'.", lab_name)
    cleanup_existing_lab(config)

    # Step 3 - Deploy fresh lab.
    logger.info("Step 3/5: Deploying topology to CML.")
    lab = deploy_topology(config, topology_yaml)

    # Step 4 - Wait for all switches to boot.
    logger.info("Step 4/5: Waiting for all switch nodes to reach BOOTED state.")
    wait_for_switches_ready(config, lab)

    # Step 5 - Collect serial numbers.
    logger.info("Step 5/5: Collecting serial numbers via SSH.")
    serial_numbers: Dict[str, str] = collect_serial_numbers(config)

    node_count: int = len(config["switches"]["nodes"])
    logger.info(
        "=== Phase 1 complete. %d/%d serial number(s) collected. ===",
        len(serial_numbers),
        node_count,
    )

    return serial_numbers
