"""
topology_builder.py - CML Lab Topology Generator for VXLAN/EVPN Fabric

Generates a complete Cisco Modeling Labs (CML) lab topology YAML file for a
VXLAN/EVPN fabric composed of N9Kv spine/leaf switches and Alpine Linux test
hosts. All topology parameters are derived from the caller-supplied config
dictionary; nothing is hardcoded here.

Physical topology overview
--------------------------

              Spine-1             Spine-2
             /    \\              /    \\
            /      \\            /      \\
        Leaf-1            Leaf-2
        |    |            |    |
   Eth1/3  Eth1/4   Eth1/3  Eth1/4
     |        |        |        |
 host-red-1  host-blue-1  host-red-2  host-blue-2

Management plane (172.16.1.0/24):
  ext-connector (bridge1) --> mgmt-sw --> all switches mgmt0

N9Kv interface slot mapping in CML:
  slot 0 = mgmt0
  slot 1 = Ethernet1/1
  slot 2 = Ethernet1/2
  slot 3 = Ethernet1/3
  slot 4 = Ethernet1/4

Link wiring plan:
  ext-connector port  --> mgmt-sw port0
  mgmt-sw port1       --> Spine-1  mgmt0
  mgmt-sw port2       --> Spine-2  mgmt0
  mgmt-sw port3       --> Leaf-1   mgmt0
  mgmt-sw port4       --> Leaf-2   mgmt0   (pattern continues for N leaves)
  Spine-1  Eth1/1     --> Leaf-1   Eth1/1
  Spine-1  Eth1/2     --> Leaf-2   Eth1/1
  Spine-2  Eth1/1     --> Leaf-1   Eth1/2
  Spine-2  Eth1/2     --> Leaf-2   Eth1/2
  Leaf-1   Eth1/3     --> host-red-1  eth0
  Leaf-1   Eth1/4     --> host-blue-1 eth0
  Leaf-2   Eth1/3     --> host-red-2  eth0
  Leaf-2   Eth1/4     --> host-blue-2 eth0

Usage
-----
    from lib.topology_builder import generate_topology, save_topology

    topology_yaml = generate_topology(config)
    output_path   = save_topology(config)        # writes topology.yaml to project root
    output_path   = save_topology(config, "/tmp/lab.yaml")
"""

from __future__ import annotations

import logging
import os
import textwrap
from typing import Any, Dict, List, Optional, Tuple

import yaml

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Internal constants - slot numbers in CML for N9Kv interfaces
# ---------------------------------------------------------------------------

_MGMT_SLOT: int = 0       # mgmt0
_ETH1_1_SLOT: int = 1     # Ethernet1/1  (spine-leaf uplinks)
_ETH1_2_SLOT: int = 2     # Ethernet1/2  (spine-leaf uplinks)
_ETH1_3_SLOT: int = 3     # Ethernet1/3  (host access port)
_ETH1_4_SLOT: int = 4     # Ethernet1/4  (host access port)
_ETH1_5_SLOT: int = 5     # Ethernet1/5  (service node port)
_ETH1_6_SLOT: int = 6     # Ethernet1/6  (service node port)

# CML layout coordinates (x, y) for visual clarity when the lab opens
_EXT_CONN_POS: Tuple[int, int] = (0, -400)
_MGMT_SW_POS: Tuple[int, int] = (0, -300)

# Horizontal spacing between nodes at each tier
_SPINE_Y: int = -150
_LEAF_Y: int = 0
_HOST_Y: int = 150
_SERVICE_NODE_Y: int = 100

# Default project directory (one level above this file)
_PROJECT_DIR: str = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# ---------------------------------------------------------------------------
# Bootstrap config templates
# ---------------------------------------------------------------------------

def _n9kv_bootstrap(
    name: str,
    mgmt_ip: str,
    admin_password: str,
    ndfc_password: str,
    default_gateway: str,
    boot_image: str = "nxos64-cs-lite.10.4.7.M.bin",
) -> str:
    """Return the NX-OS day-0 bootstrap configuration for a single N9Kv node.

    The configuration:
    - Disables password-strength enforcement so lab passwords are accepted.
    - Creates the ``admin`` and ``ndfc`` accounts with the supplied credentials.
    - Enables SSH and NXAPI features for NDFC management.
    - Configures SNMPv3 for the ndfc user.
    - Configures mgmt0 with a static IP and sets the management VRF default route.

    Args:
        name:            Hostname to assign (e.g. "Spine-1").
        mgmt_ip:         IPv4 address for mgmt0 (without prefix; /24 is appended).
        admin_password:  Cleartext password for the ``admin`` account.
        ndfc_password:   Cleartext password for the ``ndfc`` account (also used
                         as SNMP auth/priv key).
        default_gateway: Default-route next-hop inside the management VRF.
        boot_image:      NX-OS image filename on bootflash for the boot variable.

    Returns:
        Multi-line string containing the NX-OS configuration block.
    """
    return textwrap.dedent(f"""\
        no password strength-check
        hostname {name}
        feature ssh
        feature nxapi
        feature scp-server
        username admin role network-admin
        username admin password {admin_password} role network-admin
        username ndfc password {ndfc_password} role network-admin
        snmp-server user ndfc network-admin auth md5 {ndfc_password} priv aes-128 {ndfc_password}
        boot nxos bootflash:{boot_image}
        interface mgmt0
          ip address {mgmt_ip}/24
          no shutdown
        vrf context management
          ip route 0.0.0.0/0 {default_gateway}
    """)


def _alpine_cloud_init(name: str, ip: str, gateway: str) -> str:
    """Return a shell script configuration block for a CML Alpine Linux host.

    CML Alpine nodes source the configuration field as a shell script at boot
    (it is NOT cloud-init). The script sets the hostname, assigns a static IP
    to eth0, and adds a default route.

    Args:
        name:    Hostname to assign (e.g. "host-red-1").
        ip:      IP address with prefix length (e.g. "10.10.10.11/24").
        gateway: Default-gateway IP (e.g. "10.10.10.1").

    Returns:
        Multi-line shell script string sourced by CML at boot.
    """
    return textwrap.dedent(f"""\
        hostname {name}
        ip address add {ip} dev eth0
        ip link set dev eth0 up
        ip route add default via {gateway}
    """)


def _firewall_cloud_init(
    name: str,
    interfaces: List[Dict[str, Any]],
    firewall_rules: List[Dict[str, Any]],
) -> str:
    """Return a shell script for a CML Alpine firewall service node.

    Configures IP addresses on all interfaces, enables IP forwarding,
    and sets iptables with a default FORWARD DROP policy plus explicit
    allow rules from the firewall_rules config.

    Args:
        name:           Hostname (e.g. "fw-1").
        interfaces:     List of interface dicts with name, ip, and optional gateway.
        firewall_rules: List of rule dicts with protocol and action fields.

    Returns:
        Multi-line shell script string sourced by CML at boot.
    """
    lines = [f"hostname {name}"]

    for iface in interfaces:
        lines.append(f"ip address add {iface['ip']} dev {iface['name']}")
        lines.append(f"ip link set dev {iface['name']} up")

    # Default route via the first interface that has a gateway
    for iface in interfaces:
        if iface.get("gateway"):
            lines.append(f"ip route add default via {iface['gateway']}")
            break

    # Enable IP forwarding
    lines.append("echo 1 > /proc/sys/net/ipv4/ip_forward")

    # iptables: default FORWARD DROP
    lines.append("iptables -P FORWARD DROP")

    # Allow established/related return traffic
    lines.append("iptables -A FORWARD -m state --state ESTABLISHED,RELATED -j ACCEPT")

    # Explicit allow rules from config
    for rule in firewall_rules:
        proto = rule.get("protocol", "")
        action = rule.get("action", "accept").upper()
        if proto:
            lines.append(f"iptables -A FORWARD -p {proto} -j {action}")

    return "\n".join(lines) + "\n"


def _build_firewall_node(
    node_id: str,
    svc: Dict[str, Any],
    x: int,
    y: int,
) -> Dict[str, Any]:
    """Build an Alpine Linux firewall service node.

    The node exposes one physical interface per entry in svc['interfaces']
    (eth0 on slot 0, eth1 on slot 1, etc.).

    Args:
        node_id: CML node identifier (e.g. "n8").
        svc:     Service node dict from config['service_nodes'].
        x:       Canvas X coordinate.
        y:       Canvas Y coordinate.

    Returns:
        Node dict ready for inclusion in the nodes list.
    """
    name = svc["name"]
    ifaces = svc["interfaces"]
    fw_rules = svc.get("firewall_rules", [])

    cloud_init = _firewall_cloud_init(
        name=name,
        interfaces=ifaces,
        firewall_rules=fw_rules,
    )

    cml_interfaces = [
        {
            "id": f"i{idx}",
            "slot": idx,
            "label": iface["name"],
            "type": "physical",
        }
        for idx, iface in enumerate(ifaces)
    ]

    node: Dict[str, Any] = {
        "id": node_id,
        "label": name,
        "node_definition": "alpine",
        "configuration": cloud_init,
        "x": x,
        "y": y,
        "interfaces": cml_interfaces,
    }

    ram_mb = svc.get("ram_mb")
    if ram_mb is not None:
        node["ram"] = ram_mb

    return node


# ---------------------------------------------------------------------------
# Internal node builders
# ---------------------------------------------------------------------------

def _build_ext_connector(node_id: str) -> Dict[str, Any]:
    """Build the external-connector node (bridges CML to the host's bridge1).

    The external connector has a single physical port (slot 0 / label "port")
    and is placed at the top of the topology canvas.

    Args:
        node_id: CML node identifier string (e.g. "n0").

    Returns:
        Node dict ready for inclusion in the ``nodes`` list.
    """
    x, y = _EXT_CONN_POS
    return {
        "id": node_id,
        "label": "ext-conn",
        "node_definition": "external_connector",
        "configuration": "bridge1",
        "x": x,
        "y": y,
        "interfaces": [
            {
                "id": "i0",
                "slot": 0,
                "label": "port",
                "type": "physical",
            }
        ],
    }


def _build_mgmt_switch(node_id: str, port_count: int) -> Dict[str, Any]:
    """Build the unmanaged management switch node.

    Generates *port_count* physical ports (i0 .. i{port_count-1}).  The number
    of ports is derived at runtime: 1 uplink to ext-connector + 1 per switch
    node + 1 spare.

    Args:
        node_id:    CML node identifier string (e.g. "n1").
        port_count: Total number of physical ports to declare.

    Returns:
        Node dict ready for inclusion in the ``nodes`` list.
    """
    x, y = _MGMT_SW_POS
    interfaces = [
        {
            "id": f"i{idx}",
            "slot": idx,
            "label": f"port{idx}",
            "type": "physical",
        }
        for idx in range(port_count)
    ]
    return {
        "id": node_id,
        "label": "mgmt-sw",
        "node_definition": "unmanaged_switch",
        "x": x,
        "y": y,
        "interfaces": interfaces,
    }


def _build_n9kv_node(
    node_id: str,
    switch: Dict[str, Any],
    image: str,
    admin_password: str,
    ndfc_password: str,
    default_gateway: str,
    boot_image: str,
    x: int,
    y: int,
    ram_mb: Optional[int] = None,
    vcpus: Optional[int] = None,
    extra_slots: Optional[List[Tuple[int, str]]] = None,
) -> Dict[str, Any]:
    """Build a single N9Kv switch node with its bootstrap configuration.

    By default five physical interfaces are declared (mgmt0 through Ethernet1/4).
    When *extra_slots* is provided, additional interfaces are appended (e.g. for
    service node connections on Ethernet1/5, Ethernet1/6, etc.).

    Args:
        node_id:         CML node identifier (e.g. "n2").
        switch:          Switch dict from ``config['switches']['nodes']`` with
                         keys: name, role, mgmt_ip.
        image:           CML image definition ID (e.g. "nxosv9300-lite-10-4-7").
        admin_password:  Cleartext password for the admin account.
        ndfc_password:   Cleartext password for the ndfc account.
        default_gateway: Management VRF default-route next-hop.
        boot_image:      NX-OS image filename on bootflash for the boot variable.
        x:               Canvas X coordinate.
        y:               Canvas Y coordinate.
        ram_mb:          Optional RAM override in MB.
        vcpus:           Optional vCPU count override.
        extra_slots:     Optional list of (slot_number, label) tuples for additional
                         interfaces beyond the default Eth1/1-Eth1/4 set.

    Returns:
        Node dict ready for inclusion in the ``nodes`` list.
    """
    name = switch["name"]
    mgmt_ip = switch["mgmt_ip"]

    bootstrap = _n9kv_bootstrap(
        name=name,
        mgmt_ip=mgmt_ip,
        admin_password=admin_password,
        ndfc_password=ndfc_password,
        default_gateway=default_gateway,
        boot_image=boot_image,
    )

    # Slot -> label mapping for the base interfaces
    interface_map: List[Tuple[int, str]] = [
        (_MGMT_SLOT,   "mgmt0"),
        (_ETH1_1_SLOT, "Ethernet1/1"),
        (_ETH1_2_SLOT, "Ethernet1/2"),
        (_ETH1_3_SLOT, "Ethernet1/3"),
        (_ETH1_4_SLOT, "Ethernet1/4"),
    ]

    # Append extra slots for service node connections
    if extra_slots:
        interface_map.extend(extra_slots)

    interfaces = [
        {
            "id": f"i{idx}",
            "slot": slot,
            "label": label,
            "type": "physical",
        }
        for idx, (slot, label) in enumerate(interface_map)
    ]

    node = {
        "id": node_id,
        "label": name,
        "node_definition": "nxosv9000",
        "image_definition": image,
        "configuration": bootstrap,
        "x": x,
        "y": y,
        "interfaces": interfaces,
    }
    if ram_mb is not None:
        node["ram"] = ram_mb
    if vcpus is not None:
        node["cpus"] = vcpus
    return node


def _build_alpine_node(
    node_id: str,
    host: Dict[str, Any],
    x: int,
    y: int,
) -> Dict[str, Any]:
    """Build an Alpine Linux host node with cloud-init configuration.

    The host exposes a single physical interface (eth0, slot 0).

    Args:
        node_id: CML node identifier (e.g. "n7").
        host:    Host dict from ``config['hosts']`` with keys: name, ip, gateway.
        x:       Canvas X coordinate.
        y:       Canvas Y coordinate.

    Returns:
        Node dict ready for inclusion in the ``nodes`` list.
    """
    name = host["name"]
    cloud_init = _alpine_cloud_init(
        name=name,
        ip=host["ip"],
        gateway=host["gateway"],
    )

    return {
        "id": node_id,
        "label": name,
        "node_definition": "alpine",
        "configuration": cloud_init,
        "x": x,
        "y": y,
        "interfaces": [
            {
                "id": "i0",
                "slot": 0,
                "label": "eth0",
                "type": "physical",
            }
        ],
    }


# ---------------------------------------------------------------------------
# Internal link builders
# ---------------------------------------------------------------------------

def _make_link(
    link_id: str,
    src_node: str,
    src_iface: str,
    dst_node: str,
    dst_iface: str,
) -> Dict[str, Any]:
    """Create a CML link descriptor between two node interfaces.

    Args:
        link_id:   CML link identifier (e.g. "l0").
        src_node:  Source node id (e.g. "n0").
        src_iface: Source interface id within that node (e.g. "i0").
        dst_node:  Destination node id.
        dst_iface: Destination interface id.

    Returns:
        Link dict ready for inclusion in the ``links`` list.
    """
    return {
        "id": link_id,
        "n1": src_node,
        "i1": src_iface,
        "n2": dst_node,
        "i2": dst_iface,
    }


# ---------------------------------------------------------------------------
# Layout helpers
# ---------------------------------------------------------------------------

def _spine_x_positions(spine_count: int, spacing: int = 300) -> List[int]:
    """Compute evenly spaced X coordinates for spine nodes, centred on x=0.

    Args:
        spine_count: Number of spine switches.
        spacing:     Pixels between adjacent spines.

    Returns:
        List of integer X positions, one per spine.
    """
    total_width = (spine_count - 1) * spacing
    start_x = -(total_width // 2)
    return [start_x + i * spacing for i in range(spine_count)]


def _leaf_x_positions(leaf_count: int, spacing: int = 300) -> List[int]:
    """Compute evenly spaced X coordinates for leaf nodes, centred on x=0.

    Args:
        leaf_count: Number of leaf switches.
        spacing:    Pixels between adjacent leaves.

    Returns:
        List of integer X positions, one per leaf.
    """
    total_width = (leaf_count - 1) * spacing
    start_x = -(total_width // 2)
    return [start_x + i * spacing for i in range(leaf_count)]


def _host_x_positions(hosts_per_leaf: int, leaf_x: int, spacing: int = 150) -> List[int]:
    """Compute X coordinates for hosts attached to a single leaf, centred on the leaf.

    Args:
        hosts_per_leaf: Number of hosts connected to this leaf.
        leaf_x:         Canvas X position of the parent leaf switch.
        spacing:        Pixels between adjacent hosts.

    Returns:
        List of integer X positions for each host.
    """
    total_width = (hosts_per_leaf - 1) * spacing
    start_x = leaf_x - (total_width // 2)
    return [start_x + i * spacing for i in range(hosts_per_leaf)]


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def generate_topology(config: Dict[str, Any]) -> str:
    """Generate a complete CML lab topology YAML string for a VXLAN/EVPN fabric.

    The function is fully driven by *config*; no values are hardcoded. It
    dynamically handles any number of spine and leaf switches as long as the
    wiring conventions are met (spines connect to all leaves via Eth1/1..N,
    leaves accept host connections on Eth1/3+).

    Topology is assembled in three passes:

    1. Node construction - ext-connector, mgmt-sw, N9Kv switches, Alpine hosts.
    2. Link construction - mgmt links, spine-leaf fabric links, host access links.
    3. YAML serialisation via ``yaml.dump``.

    Args:
        config: Validated configuration dictionary, typically returned by
                ``lib.config_loader.get_config()``. Required keys:

                ``config['cml']['lab_name']``         - Lab display title.
                ``config['switches']['image']``        - N9Kv QCOW2 image name.
                ``config['switches']['admin_user']``   - NX-OS admin username.
                ``config['switches']['admin_password']``
                ``config['switches']['ndfc_user']``    - NDFC service account.
                ``config['switches']['ndfc_password']``
                ``config['switches']['default_gateway']``
                ``config['switches']['nodes']``        - list[{name, role, mgmt_ip}]
                ``config['hosts']``                    - list[{name, connected_to,
                                                                interface, ip,
                                                                gateway, vrf}]

    Returns:
        String containing valid CML topology YAML.

    Raises:
        KeyError:  If a required config key is absent.
        ValueError: If the switch list contains no spine or no leaf nodes.
    """
    logger.info("Building CML topology from configuration.")

    # ------------------------------------------------------------------
    # Extract configuration values
    # ------------------------------------------------------------------
    lab_name: str = config["cml"]["lab_name"]
    sw_cfg = config["switches"]
    image: str = sw_cfg["image"]
    boot_image: str = sw_cfg.get("boot_image", "nxos64-cs-lite.10.4.7.M.bin")
    ram_mb: Optional[int] = sw_cfg.get("ram_mb")
    vcpus: Optional[int] = sw_cfg.get("vcpus")
    admin_password: str = sw_cfg["admin_password"]
    ndfc_password: str = sw_cfg["ndfc_password"]
    default_gateway: str = sw_cfg["default_gateway"]
    all_switches: List[Dict[str, Any]] = sw_cfg["nodes"]
    hosts: List[Dict[str, Any]] = config["hosts"]
    service_nodes: List[Dict[str, Any]] = config.get("service_nodes", [])

    # Pre-compute extra interface slots needed per leaf from service nodes.
    # Maps leaf_name -> list of (slot_number, label) tuples.
    leaf_extra_slots: Dict[str, List[Tuple[int, str]]] = {}
    for svc in service_nodes:
        leaf_name = svc.get("connected_to", "")
        for iface in svc.get("interfaces", []):
            leaf_iface = iface.get("leaf_interface", "")
            if leaf_iface and leaf_name:
                try:
                    slot_num = int(leaf_iface.split("/")[-1])
                except (ValueError, IndexError):
                    continue
                leaf_extra_slots.setdefault(leaf_name, []).append(
                    (slot_num, leaf_iface)
                )

    # Partition switches by role (case-insensitive)
    spines: List[Dict[str, Any]] = [
        sw for sw in all_switches if sw["role"].lower() == "spine"
    ]
    leaves: List[Dict[str, Any]] = [
        sw for sw in all_switches if sw["role"].lower() == "leaf"
    ]

    if not spines:
        raise ValueError(
            "No switches with role 'spine' found in config['switches']['nodes']. "
            "At least one spine is required."
        )
    if not leaves:
        raise ValueError(
            "No switches with role 'leaf' found in config['switches']['nodes']. "
            "At least one leaf is required."
        )

    logger.debug(
        "Topology: %d spine(s), %d leaf(ves), %d host(s).",
        len(spines),
        len(leaves),
        len(hosts),
    )

    # ------------------------------------------------------------------
    # Node id allocation
    # Layout of node ids:
    #   n0        -> ext-connector
    #   n1        -> mgmt-sw
    #   n2..n2+S-1 -> spines  (S = len(spines))
    #   n2+S..n2+S+L-1 -> leaves (L = len(leaves))
    #   remaining  -> hosts (in order of config['hosts'])
    # ------------------------------------------------------------------
    node_id_counter = 0

    def _next_node_id() -> str:
        nonlocal node_id_counter
        nid = f"n{node_id_counter}"
        node_id_counter += 1
        return nid

    link_id_counter = 0

    def _next_link_id() -> str:
        nonlocal link_id_counter
        lid = f"l{link_id_counter}"
        link_id_counter += 1
        return lid

    nodes: List[Dict[str, Any]] = []
    links: List[Dict[str, Any]] = []

    # ------------------------------------------------------------------
    # ext-connector (n0)
    # ------------------------------------------------------------------
    ext_conn_id = _next_node_id()
    nodes.append(_build_ext_connector(ext_conn_id))
    logger.debug("Added ext-connector as %s.", ext_conn_id)

    # ------------------------------------------------------------------
    # mgmt-sw (n1)
    # Port layout: port0=ext-conn, port1..portN=switch mgmt0, portN+1=spare
    # ------------------------------------------------------------------
    mgmt_sw_port_count = 1 + len(all_switches) + 1   # ext-conn + switches + spare
    mgmt_sw_id = _next_node_id()
    nodes.append(_build_mgmt_switch(mgmt_sw_id, mgmt_sw_port_count))
    logger.debug(
        "Added mgmt-sw as %s with %d ports.",
        mgmt_sw_id,
        mgmt_sw_port_count,
    )

    # ------------------------------------------------------------------
    # Link: ext-connector -> mgmt-sw port0
    # ------------------------------------------------------------------
    links.append(
        _make_link(
            _next_link_id(),
            ext_conn_id, "i0",   # ext-connector port
            mgmt_sw_id, "i0",    # mgmt-sw port0
        )
    )

    # ------------------------------------------------------------------
    # Spine nodes
    # ------------------------------------------------------------------
    spine_x_coords = _spine_x_positions(len(spines))

    # Map from switch name -> (node_id, spine_index)
    spine_meta: Dict[str, Tuple[str, int]] = {}

    for spine_idx, spine in enumerate(spines):
        s_id = _next_node_id()
        nodes.append(
            _build_n9kv_node(
                node_id=s_id,
                switch=spine,
                image=image,
                admin_password=admin_password,
                ndfc_password=ndfc_password,
                default_gateway=default_gateway,
                boot_image=boot_image,
                x=spine_x_coords[spine_idx],
                y=_SPINE_Y,
                ram_mb=ram_mb,
                vcpus=vcpus,
            )
        )
        spine_meta[spine["name"]] = (s_id, spine_idx)

        # mgmt-sw portN -> spine mgmt0
        # mgmt-sw ports are allocated in the order spines appear first, then leaves
        mgmt_sw_port_idx = 1 + spine_idx  # port0 is ext-conn
        links.append(
            _make_link(
                _next_link_id(),
                mgmt_sw_id, f"i{mgmt_sw_port_idx}",   # mgmt-sw portN
                s_id, "i0",                              # spine mgmt0 slot
            )
        )
        logger.debug(
            "Added spine %s as %s, mgmt-sw port%d -> %s mgmt0.",
            spine["name"],
            s_id,
            mgmt_sw_port_idx,
            spine["name"],
        )

    # ------------------------------------------------------------------
    # Leaf nodes
    # ------------------------------------------------------------------
    leaf_x_coords = _leaf_x_positions(len(leaves))

    # Map from leaf name -> (node_id, leaf_index)
    leaf_meta: Dict[str, Tuple[str, int]] = {}

    for leaf_idx, leaf in enumerate(leaves):
        l_id = _next_node_id()
        extra = leaf_extra_slots.get(leaf["name"])
        nodes.append(
            _build_n9kv_node(
                node_id=l_id,
                switch=leaf,
                image=image,
                admin_password=admin_password,
                ndfc_password=ndfc_password,
                default_gateway=default_gateway,
                boot_image=boot_image,
                x=leaf_x_coords[leaf_idx],
                y=_LEAF_Y,
                ram_mb=ram_mb,
                vcpus=vcpus,
                extra_slots=extra,
            )
        )
        leaf_meta[leaf["name"]] = (l_id, leaf_idx)

        # mgmt-sw portM -> leaf mgmt0 (ports come after all spine ports)
        mgmt_sw_port_idx = 1 + len(spines) + leaf_idx
        links.append(
            _make_link(
                _next_link_id(),
                mgmt_sw_id, f"i{mgmt_sw_port_idx}",   # mgmt-sw portM
                l_id, "i0",                              # leaf mgmt0 slot
            )
        )
        logger.debug(
            "Added leaf %s as %s, mgmt-sw port%d -> %s mgmt0.",
            leaf["name"],
            l_id,
            mgmt_sw_port_idx,
            leaf["name"],
        )

    # ------------------------------------------------------------------
    # Spine-to-leaf fabric links
    #
    # Convention:
    #   Each spine uses Eth1/1 (slot 1), Eth1/2 (slot 2), ... for one leaf each.
    #   Each leaf uses Eth1/1 (slot 1) for spine-0, Eth1/2 (slot 2) for spine-1.
    #
    # Interface id layout inside an N9Kv node (built by _build_n9kv_node):
    #   i0 = mgmt0  (slot 0)
    #   i1 = Eth1/1 (slot 1)
    #   i2 = Eth1/2 (slot 2)
    #   i3 = Eth1/3 (slot 3)
    #   i4 = Eth1/4 (slot 4)
    #
    # So the fabric uplink index into the interface list = spine_idx + 1 (for leaf)
    # and leaf_idx + 1 (for spine).
    # ------------------------------------------------------------------
    for spine_idx, spine in enumerate(spines):
        s_id, _ = spine_meta[spine["name"]]
        # Spine uses one port per leaf: Eth1/(leaf_idx+1)
        # Interface id = i{leaf_idx+1}  (i0=mgmt, so leaf 0 -> i1)
        for leaf_idx, leaf in enumerate(leaves):
            l_id, _ = leaf_meta[leaf["name"]]
            spine_iface_id = f"i{leaf_idx + 1}"    # Spine Eth1/(leaf_idx+1)
            leaf_iface_id  = f"i{spine_idx + 1}"   # Leaf  Eth1/(spine_idx+1)
            links.append(
                _make_link(
                    _next_link_id(),
                    s_id, spine_iface_id,
                    l_id, leaf_iface_id,
                )
            )
            logger.debug(
                "Fabric link: %s Eth1/%d <-> %s Eth1/%d.",
                spine["name"], leaf_idx + 1,
                leaf["name"], spine_idx + 1,
            )

    # ------------------------------------------------------------------
    # Host nodes and access links
    #
    # Hosts are grouped by the leaf they connect to, then placed beneath
    # that leaf.  The leaf access port is determined by the host's
    # ``interface`` field (e.g. "Ethernet1/3" -> slot 3 -> iface id "i3").
    # ------------------------------------------------------------------

    # Group hosts by parent leaf, preserving order from config
    hosts_by_leaf: Dict[str, List[Dict[str, Any]]] = {lf["name"]: [] for lf in leaves}
    unattached_hosts: List[Dict[str, Any]] = []

    for host in hosts:
        parent = host.get("connected_to", "")
        if parent in hosts_by_leaf:
            hosts_by_leaf[parent].append(host)
        else:
            logger.warning(
                "Host '%s' specifies connected_to='%s' which is not in the leaf list. "
                "It will be added as an orphan node with no fabric link.",
                host["name"],
                parent,
            )
            unattached_hosts.append(host)

    for leaf in leaves:
        leaf_name = leaf["name"]
        l_id, leaf_idx = leaf_meta[leaf_name]
        leaf_x = leaf_x_coords[leaf_idx]
        attached_hosts = hosts_by_leaf[leaf_name]

        host_x_coords = _host_x_positions(
            hosts_per_leaf=max(len(attached_hosts), 1),
            leaf_x=leaf_x,
        )

        for host_pos, host in enumerate(attached_hosts):
            h_id = _next_node_id()
            nodes.append(
                _build_alpine_node(
                    node_id=h_id,
                    host=host,
                    x=host_x_coords[host_pos],
                    y=_HOST_Y,
                )
            )

            # Determine the leaf interface slot from the host's ``interface`` field.
            # Format: "Ethernet1/N" -> slot N.  Fallback to Eth1/3 if unparseable.
            iface_str: str = host.get("interface", "Ethernet1/3")
            try:
                slot_num = int(iface_str.split("/")[-1])
            except (ValueError, IndexError):
                logger.warning(
                    "Cannot parse slot from interface '%s' for host '%s'. "
                    "Defaulting to slot 3 (Ethernet1/3).",
                    iface_str,
                    host["name"],
                )
                slot_num = 3

            # Interface id inside the N9Kv node: i0=mgmt, i1=Eth1/1, ... iN=Eth1/N
            leaf_iface_id = f"i{slot_num}"

            links.append(
                _make_link(
                    _next_link_id(),
                    l_id, leaf_iface_id,   # leaf access port
                    h_id, "i0",            # host eth0
                )
            )
            logger.debug(
                "Host link: %s %s <-> %s eth0.",
                leaf_name,
                iface_str,
                host["name"],
            )

    # Place any unattached hosts at the bottom of the canvas
    for orphan in unattached_hosts:
        h_id = _next_node_id()
        nodes.append(
            _build_alpine_node(
                node_id=h_id,
                host=orphan,
                x=0,
                y=_HOST_Y + 200,
            )
        )
        logger.warning(
            "Orphan host '%s' added as node %s with no fabric link.",
            orphan["name"],
            h_id,
        )

    # ------------------------------------------------------------------
    # Service nodes (firewalls, etc.) and their links to leaf switches
    #
    # Each service node connects N interfaces to a single leaf.
    # The leaf interface slot is parsed from the service node's
    # leaf_interface field (e.g. "Ethernet1/5" -> slot 5).
    # The interface id inside the leaf node is determined by its
    # position in the interface_map (base 5 slots + extra slot index).
    # ------------------------------------------------------------------
    for svc_idx, svc in enumerate(service_nodes):
        svc_leaf_name = svc.get("connected_to", "")
        if svc_leaf_name not in leaf_meta:
            logger.warning(
                "Service node '%s' references leaf '%s' which was not built. Skipping.",
                svc["name"],
                svc_leaf_name,
            )
            continue

        l_id, leaf_idx = leaf_meta[svc_leaf_name]
        leaf_x = leaf_x_coords[leaf_idx]

        # Place service node offset from the parent leaf
        svc_x = leaf_x + 200 + (svc_idx * 150)

        fw_id = _next_node_id()
        nodes.append(
            _build_firewall_node(
                node_id=fw_id,
                svc=svc,
                x=svc_x,
                y=_SERVICE_NODE_Y,
            )
        )
        logger.debug(
            "Added service node '%s' as %s connected to %s.",
            svc["name"],
            fw_id,
            svc_leaf_name,
        )

        # Build the leaf node's interface list to find the correct iface id
        # for each service node interface. The base N9Kv has 5 interfaces
        # (i0=mgmt0 through i4=Eth1/4). Extra slots are appended in order.
        leaf_node = next(n for n in nodes if n["id"] == l_id)
        leaf_iface_lookup = {
            iface["label"]: iface["id"]
            for iface in leaf_node["interfaces"]
        }

        for fw_iface_idx, svc_iface in enumerate(svc.get("interfaces", [])):
            leaf_iface_label = svc_iface.get("leaf_interface", "")
            leaf_iface_id = leaf_iface_lookup.get(leaf_iface_label)

            if leaf_iface_id is None:
                logger.warning(
                    "Service node '%s' interface '%s' references leaf interface '%s' "
                    "which was not found on %s. Skipping link.",
                    svc["name"],
                    svc_iface["name"],
                    leaf_iface_label,
                    svc_leaf_name,
                )
                continue

            links.append(
                _make_link(
                    _next_link_id(),
                    l_id, leaf_iface_id,           # leaf service port
                    fw_id, f"i{fw_iface_idx}",     # fw interface
                )
            )
            logger.debug(
                "Service link: %s %s <-> %s %s.",
                svc_leaf_name,
                leaf_iface_label,
                svc["name"],
                svc_iface["name"],
            )

    # ------------------------------------------------------------------
    # Assemble the final topology structure
    # ------------------------------------------------------------------
    topology: Dict[str, Any] = {
        "lab": {
            "description": "VXLAN/EVPN Fabric Lab",
            "title": lab_name,
            "version": "0.2.0",
        },
        "nodes": nodes,
        "links": links,
    }

    yaml_output: str = yaml.dump(
        topology,
        default_flow_style=False,
        allow_unicode=True,
        sort_keys=False,
    )

    logger.info(
        "Topology generated: %d nodes, %d links.",
        len(nodes),
        len(links),
    )
    return yaml_output


def save_topology(
    config: Dict[str, Any],
    output_path: Optional[str] = None,
) -> str:
    """Generate the CML topology and write it to a YAML file.

    If *output_path* is not supplied, the file is written as
    ``topology.yaml`` in the project root directory (one level above the
    ``lib/`` package).

    Args:
        config:      Validated configuration dictionary. See :func:`generate_topology`
                     for the required key structure.
        output_path: Absolute or relative path where the YAML file should be
                     written. When ``None``, defaults to
                     ``{project_dir}/topology.yaml``.

    Returns:
        The absolute path of the file that was written.

    Raises:
        OSError:    If the file cannot be created or written.
        KeyError:   If a required config key is absent.
        ValueError: If the switch list is malformed (propagated from
                    :func:`generate_topology`).
    """
    if output_path is None:
        output_path = os.path.join(_PROJECT_DIR, "topology.yaml")

    output_path = os.path.abspath(output_path)

    logger.info("Generating topology YAML for lab '%s'.", config["cml"]["lab_name"])
    yaml_content = generate_topology(config)

    os.makedirs(os.path.dirname(output_path), exist_ok=True)

    with open(output_path, "w", encoding="utf-8") as fh:
        fh.write(yaml_content)

    logger.info("Topology saved to: %s", output_path)
    return output_path
