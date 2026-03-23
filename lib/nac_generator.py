"""
EVPN Fabric Deployer - NetAsCode YAML Generator

Generates the host_vars/evpn-lab/*.nac.yaml data model files consumed by the
cisco.nac_dc_vxlan Ansible collection, and a companion .env file that exports
Nexus Dashboard credentials to the shell environment before running Ansible.

All values originate from the config dict (config.yaml) and the serial_numbers
dict produced by the CML / NDFC discovery phase.  Nothing is hard-coded in
this module.

Public API
----------
    from lib.nac_generator import generate_nac_files, generate_env_file

    paths = generate_nac_files(config, serial_numbers)
    env_path = generate_env_file(config)

File layout produced (relative to project root):
    host_vars/evpn-lab/
        global.nac.yaml
        underlay.nac.yaml
        topology.nac.yaml
        vrfs.nac.yaml
        networks.nac.yaml
        overlay_extensions.nac.yaml   (only if service_nodes configured)
    .env

Architecture notes
------------------
    +-------------------------+
    |   generate_nac_files     |  <- orchestrator, calls all per-file generators
    +------------+------------+
                 |
    +------------v--------------+
    | generate_global            |  -> global.nac.yaml  (fabric name, BGP, NTP)
    | generate_underlay          |  -> underlay.nac.yaml (routing proto, IP pools, OSPF)
    | generate_topology          |  -> topology.nac.yaml (switch inventory + serials)
    | generate_vrfs              |  -> vrfs.nac.yaml    (L3VNI / VRF definitions)
    | generate_networks          |  -> networks.nac.yaml (L2VNI / VXLAN segment defs)
    | generate_overlay_extensions|  -> overlay_extensions.nac.yaml (VRF-Lite statics)
    +----------------------------+

    generate_env_file      -> .env (ND + switch credentials for Ansible)
"""

from __future__ import annotations

import logging
import os
from typing import Any, Dict, List, Optional

import yaml

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Module-level constants
# ---------------------------------------------------------------------------

# Ordered list of (filename, generator_function_name) pairs.
# The order reflects a natural dependency chain (global -> underlay -> topology
# -> vrfs -> networks) and is preserved in the return value of generate_nac_files.
_FILE_GENERATORS = [
    ("global.nac.yaml", "generate_global"),
    ("underlay.nac.yaml", "generate_underlay"),
    ("topology.nac.yaml", "generate_topology"),
    ("vrfs.nac.yaml", "generate_vrfs"),
    ("networks.nac.yaml", "generate_networks"),
    ("overlay_extensions.nac.yaml", "generate_overlay_extensions"),
]

# Fallback serial number used when a switch is not yet discovered.
_SERIAL_PENDING = "<pending>"

# Resolve the project root once at import time (parent of the lib/ directory).
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Default output directory for .nac.yaml files.
_DEFAULT_NAC_OUTPUT_DIR = os.path.join(_PROJECT_ROOT, "host_vars", "evpn-lab")


# ---------------------------------------------------------------------------
# Internal YAML serialisation helper
# ---------------------------------------------------------------------------

def _to_yaml(data: Dict[str, Any]) -> str:
    """
    Serialise *data* to a YAML string prefixed with the document marker ``---``.

    Key ordering is preserved (sort_keys=False) so that the rendered files
    match the logical reading order of the data model rather than
    alphabetical order, which aids human review.

    Parameters
    ----------
    data:
        Arbitrary nested dict/list structure to serialise.

    Returns
    -------
    str
        Complete YAML document string including the leading ``---\\n``.
    """
    body = yaml.dump(data, default_flow_style=False, sort_keys=False)
    return f"---\n{body}"


def _write_file(path: str, content: str) -> None:
    """
    Write *content* to *path*, creating any missing parent directories.

    Parameters
    ----------
    path:
        Absolute path of the target file.
    content:
        Text to write (UTF-8).

    Raises
    ------
    OSError
        If the file cannot be created or written.
    """
    parent = os.path.dirname(path)
    os.makedirs(parent, exist_ok=True)

    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content)

    logger.debug("Wrote %d bytes to: %s", len(content), path)


# ---------------------------------------------------------------------------
# Individual file generators
# ---------------------------------------------------------------------------

def generate_global(config: Dict[str, Any]) -> Dict[str, Any]:
    """
    Build the data structure for ``global.nac.yaml``.

    Covers fabric identity (name, type), iBGP autonomous-system number,
    the number of spine nodes acting as route reflectors, the anycast
    gateway MAC shared across all leaf VTEPs, and NTP server configuration.

    Parameters
    ----------
    config:
        Fully validated configuration mapping (from config.yaml).

    Returns
    -------
    dict
        Nested dict ready to be serialised with :func:`_to_yaml`.
    """
    fabric = config["fabric"]

    # BGP ASN must be a string in the NDFC data model even if the operator
    # expressed it as an integer in config.yaml.
    bgp_asn = str(fabric["bgp_asn"])

    data = {
        "vxlan": {
            "fabric": {
                "name": fabric["name"],
                "type": fabric["type"],
            },
            "global": {
                "ibgp": {
                    "bgp_asn": bgp_asn,
                    "route_reflectors": fabric["route_reflectors"],
                    "anycast_gateway_mac": fabric["anycast_gateway_mac"],
                    "ntp_servers": [
                        {
                            "ip_address": fabric["ntp_server"],
                            "vrf": fabric["ntp_vrf"],
                        }
                    ],
                }
            },
        }
    }

    logger.debug(
        "global: fabric=%s type=%s asn=%s rr=%s",
        fabric["name"],
        fabric["type"],
        bgp_asn,
        fabric["route_reflectors"],
    )
    return data


def generate_underlay(config: Dict[str, Any]) -> Dict[str, Any]:
    """
    Build the data structure for ``underlay.nac.yaml``.

    Encodes all underlay routing parameters: protocol selection (OSPF/IS-IS/
    eBGP), BUM replication mode, loopback pool assignments, point-to-point
    subnet pool, MTU, OSPF area, and multicast RP loopback ID.

    The loopback IDs (0, 1, 250) are fixed by the cisco.nac_dc_vxlan collection
    contract and therefore live here as literals rather than config values.

    Parameters
    ----------
    config:
        Fully validated configuration mapping.

    Returns
    -------
    dict
        Nested dict ready for YAML serialisation.
    """
    underlay = config["underlay"]

    data = {
        "vxlan": {
            "underlay": {
                "general": {
                    "routing_protocol": underlay["routing_protocol"],
                    "replication_mode": underlay["replication_mode"],
                    # Loopback IDs are fixed by the collection API contract.
                    "underlay_routing_loopback_id": 0,
                    "underlay_vtep_loopback_id": 1,
                    "underlay_rp_loopback_id": 250,
                    "intra_fabric_interface_mtu": underlay["mtu"],
                    "manual_underlay_allocation": False,
                },
                "ipv4": {
                    "underlay_routing_loopback_ip_range": underlay["loopback0_range"],
                    "underlay_vtep_loopback_ip_range": underlay["vtep_loopback_range"],
                    "underlay_rp_loopback_ip_range": underlay["rp_loopback_range"],
                    "underlay_subnet_ip_range": underlay["subnet_range"],
                    "subnet_mask": underlay["subnet_mask"],
                },
                "ospf": {
                    "area_id": underlay["ospf_area"],
                },
                "multicast": {
                    # Mirrors the value in general so the collection can place
                    # the multicast RP on the correct loopback interface.
                    "underlay_rp_loopback_id": 250,
                },
            }
        }
    }

    logger.debug(
        "underlay: protocol=%s replication=%s mtu=%s",
        underlay["routing_protocol"],
        underlay["replication_mode"],
        underlay["mtu"],
    )
    return data


def generate_topology(
    config: Dict[str, Any],
    serial_numbers: Dict[str, str],
) -> Dict[str, Any]:
    """
    Build the data structure for ``topology.nac.yaml``.

    Maps each switch node from config.yaml to a topology entry that includes
    the NDFC-facing management IP, default gateway, role, and hardware serial
    number.  Switches whose serial has not yet been discovered are tagged with
    ``<pending>`` so the file is still valid YAML and the operator can see
    which devices still need to be onboarded.

    Parameters
    ----------
    config:
        Fully validated configuration mapping.
    serial_numbers:
        Mapping of switch name -> serial number string.  May be a partial dict
        if some switches are not yet discovered.

    Returns
    -------
    dict
        Nested dict ready for YAML serialisation.
    """
    nodes = config["switches"]["nodes"]
    default_gw = config["switches"]["default_gateway"]
    hosts = config.get("hosts", [])
    net_configs = config.get("overlay", {}).get("networks", [])
    service_nodes = config.get("service_nodes", [])

    # Build a lookup: network name -> vlan_id for access port assignment.
    vrf_to_networks: Dict[str, List[Dict[str, Any]]] = {}
    for net in net_configs:
        vrf_to_networks.setdefault(net["vrf"], []).append(net)

    # Build a lookup: VRF name -> VLAN ID (for service node interface ports).
    vrf_vlan_lookup: Dict[str, int] = {}
    for net in net_configs:
        vrf_vlan_lookup[net["vrf"]] = net["vlan_id"]

    # Build a lookup: (leaf_name, interface) -> host config for access ports.
    host_port_map: Dict[str, List[Dict[str, Any]]] = {}
    for host in hosts:
        leaf_name = host.get("connected_to", "")
        if leaf_name:
            host_port_map.setdefault(leaf_name, []).append(host)

    # Build service node port map: leaf_name -> list of interface dicts
    svc_port_map: Dict[str, List[Dict[str, Any]]] = {}
    for svc in service_nodes:
        leaf_name = svc.get("connected_to", "")
        if leaf_name:
            for iface in svc.get("interfaces", []):
                svc_port_map.setdefault(leaf_name, []).append({
                    "svc_name": svc["name"],
                    "leaf_interface": iface["leaf_interface"],
                    "vrf": iface["vrf"],
                    "iface_name": iface["name"],
                })

    switches: List[Dict[str, Any]] = []
    for node in nodes:
        name = node["name"]
        serial = serial_numbers.get(name, _SERIAL_PENDING)

        if serial == _SERIAL_PENDING:
            logger.warning(
                "Serial number not found for switch '%s'; using placeholder '%s'.",
                name,
                _SERIAL_PENDING,
            )

        switch_entry: Dict[str, Any] = {
            "name": name,
            "serial_number": serial,
            "role": node["role"],
            "management": {
                "default_gateway_v4": default_gw,
                "management_ipv4_address": node["mgmt_ip"],
            },
        }

        # Add access interface definitions for leaf switches with connected hosts.
        if node["role"].lower() == "leaf" and name in host_port_map:
            interfaces: List[Dict[str, Any]] = []
            for host in host_port_map[name]:
                iface_name = host.get("interface", "")
                if not iface_name:
                    continue

                # Find the VLAN ID for this host's network.
                host_vrf = host.get("vrf", "")
                vlan_id = None
                for net in net_configs:
                    if net["vrf"] == host_vrf and net["access_port"] == iface_name:
                        vlan_id = net["vlan_id"]
                        break

                if vlan_id is None:
                    logger.warning(
                        "No matching network found for host '%s' on %s %s (VRF=%s).",
                        host["name"], name, iface_name, host_vrf,
                    )
                    continue

                interfaces.append({
                    "name": iface_name,
                    "mode": "access",
                    "description": f"{host['name']} access port",
                    "enabled": True,
                    "access_vlan": vlan_id,
                    "spanning_tree_portfast": True,
                    "enable_bpdu_guard": True,
                })

            # Add service node access port definitions for this leaf
            if name in svc_port_map:
                for svc_port in svc_port_map[name]:
                    svc_vlan = vrf_vlan_lookup.get(svc_port["vrf"])
                    if svc_vlan is None:
                        logger.warning(
                            "No network VLAN found for VRF '%s' on service node '%s' "
                            "interface '%s'. Skipping port.",
                            svc_port["vrf"], svc_port["svc_name"],
                            svc_port["leaf_interface"],
                        )
                        continue

                    interfaces.append({
                        "name": svc_port["leaf_interface"],
                        "mode": "access",
                        "description": (
                            f"{svc_port['svc_name']} {svc_port['iface_name']} "
                            f"({svc_port['vrf']})"
                        ),
                        "enabled": True,
                        "access_vlan": svc_vlan,
                        "spanning_tree_portfast": True,
                        "enable_bpdu_guard": True,
                    })

            if interfaces:
                switch_entry["interfaces"] = interfaces
                logger.debug(
                    "topology: %s has %d access interface(s).",
                    name, len(interfaces),
                )

        switches.append(switch_entry)

    logger.debug(
        "topology: %d switch(es) written (%d with resolved serials).",
        len(switches),
        sum(1 for s in switches if s["serial_number"] != _SERIAL_PENDING),
    )

    return {"vxlan": {"topology": {"switches": switches}}}


def generate_vrfs(config: Dict[str, Any]) -> Dict[str, Any]:
    """
    Build the data structure for ``vrfs.nac.yaml``.

    Produces the VRF definitions (L3VNI bindings) and a single attach group
    named ``all_leaf`` that targets every switch with role ``leaf``.  Using a
    shared attach group avoids duplicating the leaf list per VRF, which keeps
    the file maintainable as the fabric grows.

    Parameters
    ----------
    config:
        Fully validated configuration mapping.

    Returns
    -------
    dict
        Nested dict ready for YAML serialisation.
    """
    vrf_configs = config["overlay"]["vrfs"]
    nodes = config["switches"]["nodes"]

    # Build the VRF list; all VRFs are attached to all leaf switches via
    # the shared attach group.
    vrfs: List[Dict[str, Any]] = [
        {
            "name": v["name"],
            "vrf_id": v["vrf_id"],
            "vlan_id": v["vlan_id"],
            "vrf_attach_group": "all_leaf",
        }
        for v in vrf_configs
    ]

    # Collect leaf switches for the attach group, including the management
    # IP so the cisco.nac_dc_vxlan collection can resolve the hostname
    # without relying solely on the prep_105 plugin.
    leaf_switches: List[Dict[str, str]] = [
        {"hostname": n["name"], "mgmt_ip_address": n["mgmt_ip"]}
        for n in nodes
        if n.get("role", "").lower() == "leaf"
    ]

    if not leaf_switches:
        logger.warning(
            "No leaf switches found in config; vrf_attach_groups will be empty. "
            "Verify that at least one node has role='leaf'."
        )

    vrf_attach_groups: List[Dict[str, Any]] = [
        {
            "name": "all_leaf",
            "switches": leaf_switches,
        }
    ]

    logger.debug(
        "vrfs: %d VRF(s), attach group 'all_leaf' has %d leaf switch(es).",
        len(vrfs),
        len(leaf_switches),
    )

    return {
        "vxlan": {
            "overlay": {
                "vrfs": vrfs,
                "vrf_attach_groups": vrf_attach_groups,
            }
        }
    }


def generate_networks(config: Dict[str, Any]) -> Dict[str, Any]:
    """
    Build the data structure for ``networks.nac.yaml``.

    Produces one network entry and one network_attach_group per overlay
    network defined in config.yaml.  Each attach group targets all leaf
    switches and specifies the access port where hosts are connected, allowing
    NDFC to configure the correct trunk/access VLAN on the right interface.

    Attach group naming convention:
        ``{network_name_lowercase_no_prefix}_access``
        e.g. "Net-Red" -> "net-red_access"

    Parameters
    ----------
    config:
        Fully validated configuration mapping.

    Returns
    -------
    dict
        Nested dict ready for YAML serialisation.
    """
    net_configs = config["overlay"]["networks"]
    nodes = config["switches"]["nodes"]

    leaf_nodes = [n for n in nodes if n.get("role", "").lower() == "leaf"]

    if not leaf_nodes:
        logger.warning(
            "No leaf switches found; network_attach_groups will have empty switch lists. "
            "Verify that at least one node has role='leaf'."
        )

    networks: List[Dict[str, Any]] = []
    attach_groups: List[Dict[str, Any]] = []

    for net in net_configs:
        # Derive a stable, lower-case attach group name from the network name.
        raw_name = net["name"].lower()
        group_name = f"{raw_name}_attach"

        networks.append({
            "name": net["name"],
            "vrf_name": net["vrf"],
            "net_id": net["net_id"],
            "vlan_id": net["vlan_id"],
            # VLAN name follows NDFC convention: <network_name>_vlan<vlan_id>
            "vlan_name": f"{net['name']}_vlan{net['vlan_id']}",
            # Gateway must carry the prefix length (e.g. "10.10.10.1/24").
            "gw_ip_address": net["gateway"],
            "network_attach_group": group_name,
        })

        # Network attach groups without 'ports' — access port configuration
        # is handled by the interface definitions in topology.nac.yaml.
        # Including 'ports' here would create trunk interfaces that conflict
        # with the access mode configuration.
        attach_groups.append({
            "name": group_name,
            "switches": [
                {"hostname": n["name"], "mgmt_ip_address": n["mgmt_ip"]}
                for n in leaf_nodes
            ],
        })

        logger.debug(
            "network '%s': vrf=%s vlan=%s group='%s'",
            net["name"],
            net["vrf"],
            net["vlan_id"],
            group_name,
        )

    logger.debug(
        "networks: %d network(s) and %d attach group(s) generated.",
        len(networks),
        len(attach_groups),
    )

    return {
        "vxlan": {
            "overlay": {
                "networks": networks,
                "network_attach_groups": attach_groups,
            }
        }
    }


def generate_overlay_extensions(config: Dict[str, Any]) -> Dict[str, Any]:
    """
    Build the data structure for ``overlay_extensions.nac.yaml``.

    Generates VRF-Lite static routes that enable inter-VRF routing through
    service nodes (firewalls). For each service node, static routes are
    created on the connected leaf so that traffic destined for a remote VRF
    subnet is forwarded to the firewall's interface in the local VRF.

    Returns an empty dict (and logs a skip) when no service_nodes are
    configured, which causes the orchestrator to write an empty file.

    Parameters
    ----------
    config:
        Fully validated configuration mapping.

    Returns
    -------
    dict
        Nested dict ready for YAML serialisation, or empty dict if no
        service nodes are configured.
    """
    service_nodes = config.get("service_nodes", [])
    if not service_nodes:
        logger.debug("overlay_extensions: no service_nodes configured, skipping.")
        return {}

    net_configs = config.get("overlay", {}).get("networks", [])

    # Build VRF -> subnet lookup from overlay networks.
    # Gateway "10.10.10.1/24" -> subnet "10.10.10.0/24"
    vrf_subnet: Dict[str, str] = {}
    for net in net_configs:
        gw = net.get("gateway", "")
        if "/" in gw:
            ip_part, prefix = gw.rsplit("/", 1)
            octets = ip_part.split(".")
            # Compute network address (assumes /24 for simplicity)
            octets[-1] = "0"
            vrf_subnet[net["vrf"]] = f"{'.'.join(octets)}/{prefix}"

    vrf_lites: List[Dict[str, Any]] = []

    for svc in service_nodes:
        leaf_name = svc.get("connected_to", "")
        ifaces = svc.get("interfaces", [])

        # For each pair of interfaces, create cross-VRF static routes.
        # Interface A in VRF-X gets a route to VRF-Y's subnet via fw's VRF-X IP.
        # Interface B in VRF-Y gets a route to VRF-X's subnet via fw's VRF-Y IP.
        for i, iface_a in enumerate(ifaces):
            for j, iface_b in enumerate(ifaces):
                if i >= j:
                    continue

                vrf_a = iface_a["vrf"]
                vrf_b = iface_b["vrf"]
                ip_a = iface_a["ip"].split("/")[0]  # strip prefix
                ip_b = iface_b["ip"].split("/")[0]

                subnet_a = vrf_subnet.get(vrf_a)
                subnet_b = vrf_subnet.get(vrf_b)

                if not subnet_a or not subnet_b:
                    logger.warning(
                        "Cannot determine subnet for VRF pair %s/%s. "
                        "Skipping static route generation.",
                        vrf_a, vrf_b,
                    )
                    continue

                # In VRF-A: route to VRF-B subnet via fw's VRF-A IP
                vrf_a_name = (
                    f"{svc['name']}_{vrf_a.lower().replace('-', '_')}_static"
                )
                vrf_lites.append({
                    "name": vrf_a_name,
                    "vrf": vrf_a,
                    "switches": [{
                        "name": leaf_name,
                        "static_routes": {
                            "static_ipv4": [{
                                "prefix": subnet_b,
                                "next_hops": [{"ip": ip_a}],
                            }],
                        },
                    }],
                })

                # In VRF-B: route to VRF-A subnet via fw's VRF-B IP
                vrf_b_name = (
                    f"{svc['name']}_{vrf_b.lower().replace('-', '_')}_static"
                )
                vrf_lites.append({
                    "name": vrf_b_name,
                    "vrf": vrf_b,
                    "switches": [{
                        "name": leaf_name,
                        "static_routes": {
                            "static_ipv4": [{
                                "prefix": subnet_a,
                                "next_hops": [{"ip": ip_b}],
                            }],
                        },
                    }],
                })

                logger.debug(
                    "overlay_extensions: %s -> route %s via %s in %s, "
                    "route %s via %s in %s",
                    svc["name"], subnet_b, ip_a, vrf_a,
                    subnet_a, ip_b, vrf_b,
                )

    if not vrf_lites:
        logger.debug("overlay_extensions: no VRF-Lite routes generated.")
        return {}

    logger.info(
        "overlay_extensions: %d VRF-Lite static route(s) generated.",
        len(vrf_lites),
    )

    return {
        "vxlan": {
            "overlay_extensions": {
                "vrf_lites": vrf_lites,
            }
        }
    }


# ---------------------------------------------------------------------------
# .env file generator
# ---------------------------------------------------------------------------

def generate_env_file(
    config: Dict[str, Any],
    output_dir: Optional[str] = None,
) -> str:
    """
    Generate the ``.env`` shell environment file with Nexus Dashboard and
    switch credentials required by the cisco.nac_dc_vxlan Ansible collection.

    The file uses ``export VAR=VALUE`` syntax so it can be sourced directly::

        source .env && ansible-playbook vxlan.yaml ...

    Also generates an Ansible Vault encrypted ``group_vars/ndfc/vault.yml``
    if a ``.vault_pass`` file exists in the project root.

    Parameters
    ----------
    config:
        Fully validated configuration mapping.
    output_dir:
        Directory in which to write the ``.env`` file.  Defaults to the
        project root (one level above ``lib/``).

    Returns
    -------
    str
        Absolute path of the written ``.env`` file.

    Raises
    ------
    OSError
        If the file cannot be created or written.
    """
    nd = config["nexus_dashboard"]
    sw = config["switches"]

    target_dir = output_dir or _PROJECT_ROOT
    env_path = os.path.join(target_dir, ".env")

    lines = [
        "# Auto-generated by nac_generator.py — do not edit manually.",
        "# Source this file before running Ansible against the fabric.",
        "#",
        f"export ND_HOST={nd['management_ip']}",
        f"export ND_DOMAIN={nd['domain']}",
        f"export ND_USERNAME={nd['username']}",
        f"export ND_PASSWORD={nd['password']}",
        f"export NDFC_SW_USERNAME={sw['ndfc_user']}",
        f"export NDFC_SW_PASSWORD={sw['ndfc_password']}",
    ]

    content = "\n".join(lines) + "\n"
    _write_file(env_path, content)

    logger.info("Generated .env file: %s (ND_HOST=%s)", env_path, nd["management_ip"])

    # Generate Ansible Vault file for encrypted credential storage
    _generate_vault_file(config, target_dir)

    return env_path


def _generate_vault_file(
    config: Dict[str, Any],
    project_root: Optional[str] = None,
) -> None:
    """
    Generate ``group_vars/ndfc/vault.yml`` with sensitive credentials.

    If ``.vault_pass`` exists in the project root, the file is encrypted
    with ``ansible-vault encrypt``. Otherwise it is written as plaintext
    with a warning.
    """
    import subprocess

    nd = config["nexus_dashboard"]
    sw = config["switches"]
    root = project_root or _PROJECT_ROOT

    vault_dir = os.path.join(root, "group_vars", "ndfc")
    os.makedirs(vault_dir, exist_ok=True)
    vault_path = os.path.join(vault_dir, "vault.yml")

    vault_data = {
        "vault_nd_password": nd["password"],
        "vault_ndfc_sw_password": sw["ndfc_password"],
    }

    vault_content = _to_yaml(vault_data)
    _write_file(vault_path, vault_content)
    logger.info("Generated vault.yml: %s", vault_path)

    # Encrypt with ansible-vault if .vault_pass exists
    vault_pass_file = os.path.join(root, ".vault_pass")
    if os.path.isfile(vault_pass_file):
        try:
            # Check if already encrypted
            with open(vault_path, "r") as f:
                first_line = f.readline().strip()
            if first_line.startswith("$ANSIBLE_VAULT"):
                logger.info("vault.yml is already encrypted. Skipping encryption.")
                return

            result = subprocess.run(
                [
                    "ansible-vault", "encrypt", vault_path,
                    "--vault-password-file", vault_pass_file,
                ],
                capture_output=True,
                text=True,
                cwd=root,
            )
            if result.returncode == 0:
                logger.info("vault.yml encrypted with ansible-vault.")
            else:
                logger.warning(
                    "ansible-vault encrypt failed: %s. vault.yml left unencrypted.",
                    result.stderr[:200],
                )
        except FileNotFoundError:
            logger.warning(
                "ansible-vault not found in PATH. vault.yml left unencrypted. "
                "Run: ansible-vault encrypt group_vars/ndfc/vault.yml"
            )
    else:
        logger.warning(
            "No .vault_pass file found. vault.yml written as plaintext. "
            "Create .vault_pass and run: ansible-vault encrypt group_vars/ndfc/vault.yml"
        )


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------

def generate_nac_files(
    config: Dict[str, Any],
    serial_numbers: Dict[str, str],
    output_dir: Optional[str] = None,
) -> List[str]:
    """
    Generate all host_vars ``*.nac.yaml`` files for the cisco.nac_dc_vxlan
    Ansible collection and return the list of written file paths.

    This is the primary entry point for external callers.  It delegates to
    the individual generator functions (:func:`generate_global`,
    :func:`generate_underlay`, :func:`generate_topology`,
    :func:`generate_vrfs`, :func:`generate_networks`) and writes each
    resulting dict to the appropriate YAML file.

    File layout (using default output_dir):

    .. code-block:: text

        host_vars/
        └── evpn-lab/
            ├── global.nac.yaml
            ├── underlay.nac.yaml
            ├── topology.nac.yaml
            ├── vrfs.nac.yaml
            └── networks.nac.yaml

    Parameters
    ----------
    config:
        Fully validated configuration mapping loaded from ``config.yaml``.
    serial_numbers:
        Dict mapping switch name to hardware serial number.  Switches not
        present in this dict will be written with ``<pending>`` as the
        serial number.
    output_dir:
        Override the directory where ``*.nac.yaml`` files are written.
        Defaults to ``<project_root>/host_vars/evpn-lab/``.

    Returns
    -------
    list[str]
        Absolute paths of all files written, in generation order.

    Raises
    ------
    KeyError
        If a required config key is missing (propagated from a generator).
    OSError
        If any target file cannot be created or written.
    """
    target_dir = output_dir or _DEFAULT_NAC_OUTPUT_DIR
    os.makedirs(target_dir, exist_ok=True)

    logger.info(
        "Generating NetAsCode YAML files in: %s  (serial_numbers provided: %d)",
        target_dir,
        len(serial_numbers),
    )

    # Map generator function names to the callables in this module's namespace.
    # topology generator needs serial_numbers; others only need config.
    _generators_needing_serials = {"generate_topology"}

    written_paths: List[str] = []

    for filename, func_name in _FILE_GENERATORS:
        file_path = os.path.join(target_dir, filename)
        generator = globals()[func_name]

        try:
            if func_name in _generators_needing_serials:
                data = generator(config, serial_numbers)
            else:
                data = generator(config)
        except KeyError as exc:
            logger.error(
                "Generator '%s' raised KeyError — missing config key: %s",
                func_name,
                exc,
            )
            raise

        # Skip writing empty data (e.g. overlay_extensions with no service_nodes)
        if not data:
            logger.debug("Generator '%s' returned empty data, skipping file.", func_name)
            continue

        content = _to_yaml(data)
        _write_file(file_path, content)
        written_paths.append(file_path)
        logger.info("Generated: %s", file_path)

    logger.info(
        "NetAsCode generation complete. %d file(s) written.",
        len(written_paths),
    )
    return written_paths
