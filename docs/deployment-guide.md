# EVPN Fabric Deployer - Deployment Guide

A step-by-step guide to deploying a fully automated VXLAN/EVPN data center fabric
using Cisco CML, Nexus Dashboard Fabric Controller (NDFC), and the NetAsCode
Ansible collection. This document covers the complete journey: infrastructure
setup, virtual switch provisioning, fabric deployment, and every challenge
encountered along the way with its fix.

---

## Table of Contents

1. [Overview](#overview)
2. [Infrastructure Topology](#infrastructure-topology)
3. [Fabric Topology](#fabric-topology)
4. [Prerequisites](#prerequisites)
5. [Project Structure](#project-structure)
6. [Phase 0: Infrastructure Preparation](#phase-0-infrastructure-preparation)
7. [Phase 1: CML Lab Deployment](#phase-1-cml-lab-deployment)
8. [Phase 2: Ansible NetAsCode Fabric Deployment](#phase-2-ansible-netasCode-fabric-deployment)
9. [Verification](#verification)
10. [Challenges and Fixes](#challenges-and-fixes)
11. [CI/CD Pipeline](#cicd-pipeline)
12. [Quick Reference](#quick-reference)
13. [Deploying to a New Environment](#deploying-to-a-new-environment)
14. [Current State](#current-state)

---

## Overview

This project automates the end-to-end deployment of a VXLAN/EVPN data center
fabric. Three products work together under a single Python orchestrator:

- **Cisco Modeling Labs (CML)** runs the virtual N9Kv switches
- **Cisco NDFC** (Nexus Dashboard Fabric Controller) manages the fabric lifecycle
- **NetAsCode** (`cisco.nac_dc_vxlan` Ansible collection) treats the NDFC
  configuration as declarative YAML, enabling version control and CI/CD

Everything is config-driven. A single `config.yaml` file holds every IP, VLAN,
VNI, credential, and fabric parameter. The `deploy.py` orchestrator reads this
file and executes three sequential phases that take a bare Proxmox hypervisor
to a fully operational EVPN fabric.

```
  config.yaml
      |
      v
  deploy.py
      |
      +--- Phase 0: Infrastructure (Proxmox bridges, ND NIC move, CML bridge)
      |
      +--- Phase 1: CML lab (topology import, switch boot, serial collection)
      |
      +--- Phase 2: Ansible NetAsCode (validate, create, deploy to NDFC)
      |
      v
  Working VXLAN/EVPN Fabric
```

---

## Infrastructure Topology

All VMs run on a single Proxmox VE host with two Linux bridges providing
network segmentation.

```
+===========================================================================+
|  Proxmox VE Host (192.168.1.158)                                          |
|                                                                           |
|  +------------------+  +------------------+  +------------------------+   |
|  |  ND  (VM 100)    |  |  CML (VM 101)    |  |  Automation (VM 102)   |   |
|  |  64 GB RAM        |  |  48 GB RAM        |  |  8 GB RAM              |   |
|  |  8 vCPU           |  |  16 vCPU          |  |  4 vCPU                |   |
|  |  NDFC Controller  |  |  N9Kv Switches   |  |  GitLab + Ansible      |   |
|  |                    |  |                    |  |                        |   |
|  |  mgmt0  ---vmbr0   |  |  bridge0 --vmbr0  |  |  net0  ----vmbr0      |   |
|  |  mgmt1  ---vmbr0   |  |                    |  |  (192.168.1.252)      |   |
|  |                    |  |  bridge1 --vmbr1  |  |                        |   |
|  |  fabric0 --vmbr1   |  |                    |  |  net1  ----vmbr1      |   |
|  |  (172.16.1.250)   |  |                    |  |  (172.16.1.10)        |   |
|  +------------------+  +------------------+  +------------------------+   |
|           |                     |                       |                  |
+===========================================================================+
            |                     |                       |
    --------+---------------------+-----------------------+----------
    vmbr0 (LAN bridge, physical uplink, 192.168.1.0/24)

    --------+---------------------+-----------------------+----------
    vmbr1 (internal bridge, NO physical uplink, 172.16.1.0/24)
```

### Network Design

| Bridge | Subnet | Physical Uplink | Purpose |
|--------|--------|-----------------|---------|
| vmbr0 | 192.168.1.0/24 | Yes (LAN) | Management, SSH, NDFC GUI, internet |
| vmbr1 | 172.16.1.0/24 | No | Switch mgmt plane, NDFC-to-switch comms |

The isolation of vmbr1 is intentional. Switch management traffic, NDFC
telemetry, and BGP EVPN signaling never leave the Proxmox host. This prevents
lab ARP and BGP from leaking onto the production network.

### IP Addressing

| Component | Management IP (vmbr0) | Data/Fabric IP (vmbr1) |
|-----------|----------------------|----------------------|
| Proxmox | 192.168.1.158 | 172.16.1.1 |
| Nexus Dashboard | 192.168.1.250 | 172.16.1.250 |
| CML | 192.168.1.251 | (bridge1 pass-through) |
| Automation VM | 192.168.1.252 | 172.16.1.10 |
| Spine-1 | (N/A) | 172.16.1.101 |
| Leaf-1 | (N/A) | 172.16.1.103 |
| Leaf-2 | (N/A) | 172.16.1.104 |

---

## Fabric Topology

The virtual fabric uses a standard spine-leaf design: 1 spine, 2 leaves,
and 4 Alpine Linux test hosts. OSPF runs the underlay, BGP EVPN carries the
overlay. Two VRFs demonstrate multi-tenant isolation.

```
                        +-----------------+
                        |    Spine-1      |
                        |  172.16.1.101   |
                        |  BGP ASN 65000  |
                        |  Route Reflector|
                        +----+-------+----+
                             |       |
                    Eth1/1   |       |  Eth1/2
                             |       |
                +------------+       +-------------+
                |                                   |
       +--------+--------+               +---------+-------+
       |     Leaf-1      |               |     Leaf-2      |
       |  172.16.1.103   |               |  172.16.1.104   |
       |  VTEP           |               |  VTEP           |
       +---+--------+----+               +---+---------+---+
           |        |                        |         |
      Eth1/3   Eth1/4                   Eth1/3    Eth1/4
           |        |                        |         |
    +------+--+ +---+------+         +------+---+ +---+--------+
    |host-    | |host-     |         |host-     | |host-       |
    |red-1    | |blue-1    |         |red-2     | |blue-2      |
    |         | |          |         |          | |            |
    |VRF-Red  | |VRF-Blue  |         |VRF-Red   | |VRF-Blue    |
    |10.10.   | |10.20.    |         |10.10.    | |10.20.      |
    |10.11/24 | |20.11/24  |         |10.12/24  | |20.12/24    |
    +---------+ +----------+         +----------+ +------------+
```

### Overlay Configuration

| Resource | VRF | VLAN | VNI (L2) | VNI (L3) | Gateway |
|----------|-----|------|----------|----------|---------|
| Net-Red | VRF-Red | 2301 | 130001 | 150001 | 10.10.10.1/24 |
| Net-Blue | VRF-Blue | 2302 | 130002 | 150002 | 10.20.20.1/24 |

### Host Placement

| Host | Switch | Interface | IP | VRF |
|------|--------|-----------|-----|-----|
| host-red-1 | Leaf-1 | Ethernet1/3 | 10.10.10.11/24 | VRF-Red |
| host-blue-1 | Leaf-1 | Ethernet1/4 | 10.20.20.11/24 | VRF-Blue |
| host-red-2 | Leaf-2 | Ethernet1/3 | 10.10.10.12/24 | VRF-Red |
| host-blue-2 | Leaf-2 | Ethernet1/4 | 10.20.20.12/24 | VRF-Blue |

### Management Plane Wiring (Inside CML)

```
  Proxmox vmbr1 (172.16.1.0/24)
       |
       v
  ext-connector (bridge1)
       |
       v
  mgmt-sw (unmanaged L2 switch)
       |
       +---> Spine-1  mgmt0  (172.16.1.101)
       +---> Leaf-1   mgmt0  (172.16.1.103)
       +---> Leaf-2   mgmt0  (172.16.1.104)

  Default gateway for all switches: 172.16.1.250 (NDFC fabric0)
```

### Data Plane Flow (VXLAN)

When host-red-1 (10.10.10.11, Leaf-1) pings host-red-2 (10.10.10.12, Leaf-2):

```
  host-red-1                                                   host-red-2
  10.10.10.11                                                  10.10.10.12
       |                                                            |
       | untagged frame                                untagged frame |
       v                                                            v
  [Leaf-1 Eth1/3]                                       [Leaf-2 Eth1/3]
  access VLAN 2301                                      access VLAN 2301
       |                                                            |
       | L2 lookup, dest MAC                           decap VXLAN  |
       | not local                                     deliver L2   |
       v                                                            ^
  VXLAN encap                                                       |
  VNI 130001                                                        |
  outer src: Leaf-1 VTEP IP                    outer dst: Leaf-2 VTEP IP
       |                                                            |
       +-------- underlay OSPF routed path (Spine-1) --------------+
```

---

## Prerequisites

Before running the deployer, the following must be in place:

| Requirement | Details |
|---|---|
| Proxmox VE 8.x | Running at 192.168.1.158, SSH key auth for root |
| Nexus Dashboard (ND) | VM 100, 64 GB RAM, NDFC app installed and licensed |
| Cisco Modeling Labs | VM 101, 48 GB RAM, CML licensed, at 192.168.1.251 |
| N9Kv image | `nxosv9300-10-5-3-f` uploaded to CML node definitions |
| Nested virtualization | KVM nested virt enabled on Proxmox host |
| Python 3.11+ | On the machine running deploy.py |
| SSH key auth | Deployer host has SSH key access to Proxmox (root) |

### Python dependencies

```
virl2-client>=2.9.0    # CML API client
paramiko>=3.0          # SSH library
pyyaml>=6.0            # YAML parser
netmiko>=4.0           # Multi-vendor SSH (switch commands)
requests>=2.28         # HTTP client
```

### Ansible collections

```yaml
collections:
  - name: cisco.nac_dc_vxlan
    version: "0.6.0"
  - name: cisco.dcnm
    version: "3.10.0"
  - name: ansible.netcommon
  - name: ansible.utils
```

---

## Project Structure

```
evpn-deployer/
+-- deploy.py               # Main CLI orchestrator (Phase 0, 1, 2)
+-- config.yaml              # Live config (all IPs, VLANs, VNIs, creds)
+-- config.example.yaml      # Sanitized template with CHANGE_ME placeholders
+-- ansible.cfg              # Ansible config (timeouts, broken conditionals)
+-- inventory.yaml           # Ansible inventory (ND_HOST from env)
+-- vxlan.yaml               # Ansible playbook (validate, create, deploy)
+-- requirements.txt         # Python dependencies
+-- requirements.yaml        # Ansible collection dependencies
+-- .env                     # Auto-generated NDFC credentials for Ansible
+-- .env.example             # Template for .env
+-- .gitlab-ci.yml           # CI/CD pipeline (setup, validate, deploy)
|
+-- lib/                     # Python orchestration modules
|   +-- config_loader.py     # YAML config loader + validation
|   +-- proxmox_prep.py      # Phase 0a: vmbr1, ND NIC move, CML NIC
|   +-- cml_bridge.py        # Phase 0b: CML bridge1 setup via SSH
|   +-- automation_host.py   # Phase 0c: Ubuntu VM + GitLab CE
|   +-- topology_builder.py  # CML topology YAML generator
|   +-- cml_manager.py       # Phase 1: CML API + serial collection
|   +-- nac_generator.py     # NetAsCode YAML file generator
|   +-- wait_utils.py        # Polling/retry helpers
|
+-- host_vars/evpn-lab/      # NetAsCode data model (generated by Phase 1)
|   +-- global.nac.yaml      # Fabric name, BGP ASN, anycast GW MAC, NTP
|   +-- underlay.nac.yaml    # OSPF, multicast, IP ranges, MTU
|   +-- topology.nac.yaml    # Switch inventory with serial numbers + interfaces
|   +-- vrfs.nac.yaml        # VRF definitions + leaf attach groups
|   +-- networks.nac.yaml    # L2 network/VLAN/VNI + leaf attach groups
|
+-- group_vars/ndfc/
|   +-- connection.yaml      # NDFC connection params (env var lookups)
|   +-- ndfc.yaml            # Delete mode flags for declarative removal
|
+-- scripts/
|   +-- patch_dcnm_bug.py    # Patches cisco.dcnm str/dict crash bug
|   +-- build-runner-image.sh # Build + push Ansible runner Docker image
|   +-- generate-tls-cert.sh  # Generate self-signed TLS certificates
|
+-- docker/
|   +-- ansible-runner/
|       +-- Dockerfile        # Multi-stage build for runner image
|
+-- certs/                    # Generated TLS certs (in .gitignore)
|   +-- ca.crt, ca.key        # Self-signed CA
|   +-- server.crt, server.key # Server cert with SAN
|
+-- docs/
    +-- architecture.md      # System design, diagrams, design decisions
    +-- docker-cicd.md       # Docker pipeline, registry, TLS, credentials
    +-- troubleshooting.md   # Common issues and remediation per phase
    +-- deployment-guide.md  # This file
```

---

## Phase 0: Infrastructure Preparation

Phase 0 prepares the Proxmox networking and VM configuration so that CML
switches can reach NDFC over the internal bridge.

```
python3 deploy.py --phase 0
```

### What happens

1. **Create vmbr1 on Proxmox** (if it does not exist)
   - Adds a bridge stanza to `/etc/network/interfaces`
   - No physical port attached (internal only)
   - Runs `ifreload -a` to bring it up
   - Subnet: 172.16.1.0/24

2. **Move ND fabric0 NIC (net2) to vmbr1**
   - Originally, all four ND NICs were on vmbr0
   - `qm set 100 -net2 virtio=BC:24:11:0E:A3:EF,bridge=vmbr1`
   - This gives NDFC a foot on the 172.16.1.0/24 network
   - ND must be rebooted after the NIC move (takes 8-12 minutes to recover)

3. **Add CML second NIC on vmbr1**
   - CML bridge1 inside the CML appliance maps to this Proxmox tap device
   - N9Kv switch mgmt0 interfaces connect through bridge1 to vmbr1
   - This is how switches reach 172.16.1.250 (NDFC)

4. **Create Automation VM 102**
   - Ubuntu 24.04, GitLab CE (HTTPS), Docker CE, Container Registry
   - Self-signed TLS with SAN for both IPs
   - Custom ansible-runner Docker image in registry
   - Docker executor GitLab Runner (host networking)
   - Ansible + collections installed locally and in runner image
   - Dual-homed: vmbr0 (192.168.1.252) + vmbr1 (172.16.1.10)

### Proxmox bridge layout after Phase 0

```
  /etc/network/interfaces on Proxmox:

  auto vmbr0
  iface vmbr0 inet static
      address 192.168.1.158/24
      gateway 192.168.1.1
      bridge-ports enp0s31f6     <-- physical NIC
      bridge-stp off
      bridge-fd 0

  auto vmbr1
  iface vmbr1 inet static
      address 172.16.1.1/24
      bridge-ports none           <-- NO physical NIC
      bridge-stp off
      bridge-fd 0
```

### Verifying Phase 0

```bash
# On Proxmox
ip addr show vmbr1                            # Should show 172.16.1.1/24
qm config 100 | grep net2                     # Should show bridge=vmbr1
qm config 101 | grep net1                     # Should show bridge=vmbr1
ping -c 3 172.16.1.250                        # ND fabric0 reachable from Proxmox

# From the deployer host
ssh root@192.168.1.158 "brctl show"           # vmbr0 and vmbr1 both listed
```

---

## Phase 1: CML Lab Deployment

Phase 1 creates the virtual lab inside CML, boots the switches, and collects
their serial numbers for NDFC onboarding.

```
python3 deploy.py --phase 1
```

### What happens

```
Step 1/5: Generate CML topology YAML from config.yaml
         |
         +--- ext-connector (bridge1) + mgmt-sw + N9Kv nodes + Alpine hosts
         +--- Bootstrap configs embedded in each node definition
         |
Step 2/5: Remove any existing lab with the same name
         |
Step 3/5: Import topology YAML into CML and start the lab
         |
Step 4/5: Wait for all N9Kv switches to reach BOOTED state
         (polls every 30s, timeout 15 minutes)
         |
Step 5/5: SSH to each switch via Proxmox jump host
         Run "show version", parse "Processor Board ID" for serial number
         |
         v
Output: serial_numbers dict, e.g.:
  { "Spine-1": "95J0UMZIIC1", "Leaf-1": "9YM9WYKT6R8", "Leaf-2": "92RMGBFDSXD" }
```

### N9Kv Bootstrap Configuration

Each switch gets a day-0 config embedded in the CML topology YAML. This is
the config that NX-OS applies at first boot:

```
no password strength-check
hostname Spine-1
username admin role network-admin
username admin password CHANGE_ME role network-admin
username ndfc password CHANGE_ME role network-admin
snmp-server user ndfc network-admin auth md5 CHANGE_ME priv aes-128 CHANGE_ME
boot nxos bootflash:nxos64-cs.10.5.3.F.bin
interface mgmt0
  ip address 172.16.1.101/24
  no shutdown
vrf context management
  ip route 0.0.0.0/0 172.16.1.250
```

The `boot nxos bootflash:...` line is critical. See [Challenge #2](#2-n9kv-boot-variable-for-ndfc)
for why.

### Alpine Host Configuration (NOT cloud-init)

CML Alpine nodes do NOT use cloud-init. The configuration field is sourced as
a plain shell script. Each host gets:

```
hostname host-red-1
ip address add 10.10.10.11/24 dev eth0
ip link set dev eth0 up
ip route add default via 10.10.10.1
```

See [Challenge #1](#1-cml-alpine-host-config-format) for the full story on this.

### SSH Jump Host for Serial Collection

The deployer runs on a Raspberry Pi that only has a route to the 192.168.1.0/24
management network. The switches live on 172.16.1.0/24 (vmbr1, no physical
uplink). The code uses Proxmox as an SSH jump host:

```
  Deployer (Pi)                Proxmox                    Switch
  192.168.1.x                  192.168.1.158              172.16.1.101
       |                            |                          |
       | SSH (key auth)             |                          |
       +--------------------------->|                          |
       |                            | direct-tcpip channel     |
       |                            +------------------------->|
       |                            |  "show version"          |
       |                            |<-------------------------+
       |<---------------------------+                          |
       | serial: 95J0UMZIIC1        |                          |
```

### NAC YAML Generation

After serial collection, the nac_generator module produces five files under
`host_vars/evpn-lab/`:

**global.nac.yaml** (fabric identity)
```yaml
vxlan:
  fabric:
    name: evpn-lab
    type: VXLAN_EVPN
  global:
    ibgp:
      bgp_asn: '65000'
      route_reflectors: 2
      anycast_gateway_mac: 20:20:00:00:00:aa
      ntp_servers:
      - ip_address: 192.168.1.1
        vrf: management
```

**underlay.nac.yaml** (OSPF, IP pools)
```yaml
vxlan:
  underlay:
    general:
      routing_protocol: ospf
      replication_mode: multicast
      intra_fabric_interface_mtu: 9216
      manual_underlay_allocation: false     # <-- critical, see Challenge #7
    ipv4:
      underlay_routing_loopback_ip_range: 10.0.0.0/22
      underlay_vtep_loopback_ip_range: 10.100.100.0/22
      underlay_rp_loopback_ip_range: 10.250.250.0/24
      underlay_subnet_ip_range: 10.1.0.0/16
      subnet_mask: 31
    ospf:
      area_id: 0.0.0.0
```

**topology.nac.yaml** (switch inventory with serial numbers and access interfaces)
```yaml
vxlan:
  topology:
    switches:
    - name: Spine-1
      serial_number: 95J0UMZIIC1
      role: spine
      management:
        default_gateway_v4: 172.16.1.250
        management_ipv4_address: 172.16.1.101
    - name: Leaf-1
      serial_number: 9YM9WYKT6R8
      role: leaf
      management:
        default_gateway_v4: 172.16.1.250
        management_ipv4_address: 172.16.1.103
      interfaces:
        - name: Ethernet1/3
          mode: access
          description: "host-red-1 access port"
          access_vlan: 2301
          spanning_tree_portfast: true
          enable_bpdu_guard: true
        - name: Ethernet1/4
          mode: access
          description: "host-blue-1 access port"
          access_vlan: 2302
          spanning_tree_portfast: true
          enable_bpdu_guard: true
    - name: Leaf-2
      serial_number: 92RMGBFDSXD
      role: leaf
      # ... same structure as Leaf-1
```

**networks.nac.yaml** (L2 segments, no ports in attach groups)
```yaml
vxlan:
  overlay:
    networks:
    - name: Net-Red
      vrf_name: VRF-Red
      net_id: 130001
      vlan_id: 2301
      vlan_name: Net-Red_vlan2301
      gw_ip_address: 10.10.10.1/24
      network_attach_group: net-red_attach
    - name: Net-Blue
      vrf_name: VRF-Blue
      net_id: 130002
      vlan_id: 2302
      vlan_name: Net-Blue_vlan2302
      gw_ip_address: 10.20.20.1/24
      network_attach_group: net-blue_attach
    network_attach_groups:
    - name: net-red_attach
      switches:
      - hostname: Leaf-1        # <-- NO ports field, see Challenge #4
      - hostname: Leaf-2
    - name: net-blue_attach
      switches:
      - hostname: Leaf-1
      - hostname: Leaf-2
```

### .env File

Also generated automatically:

```bash
export ND_HOST=192.168.1.250
export ND_DOMAIN=local
export ND_USERNAME=admin
export ND_PASSWORD=CHANGE_ME
export NDFC_SW_USERNAME=ndfc
export NDFC_SW_PASSWORD=CHANGE_ME
```

### Verifying Phase 1

```bash
# Check CML lab state
python3 -c "
from virl2_client import ClientLibrary
cml = ClientLibrary('https://192.168.1.251', 'admin', 'CHANGE_ME', ssl_verify=False)
lab = cml.find_labs_by_title('evpn-lab')[0]
print(f'Lab: {lab.title} | State: {lab.state()}')
for n in lab.nodes():
    print(f'  {n.label:20s} {n.state}')
"

# Verify serial numbers were collected
cat host_vars/evpn-lab/topology.nac.yaml | grep serial_number

# Verify switches are SSH-reachable (via Proxmox jump)
ssh root@192.168.1.158 "ssh ndfc@172.16.1.101 'show version | inc Processor'"
```

---

## Phase 2: Ansible NetAsCode Fabric Deployment

Phase 2 runs the Ansible playbook that pushes the entire fabric configuration
to NDFC, which in turn configures the switches.

```
python3 deploy.py --phase 2
```

Or directly via Ansible:

```bash
source .env
ansible-playbook -i inventory.yaml vxlan.yaml
```

### What happens

The playbook `vxlan.yaml` runs three roles in sequence:

```yaml
roles:
  - role: cisco.nac_dc_vxlan.validate    # Schema + semantic checks
  - role: cisco.nac_dc_vxlan.dtc.create  # Create fabric state in NDFC
  - role: cisco.nac_dc_vxlan.dtc.deploy  # Push config to switches
```

Note the role paths: `cisco.nac_dc_vxlan.dtc.create` and `.dtc.deploy`, not
the older `cisco.nac_dc_vxlan.create`. See [Challenge #5](#5-nac-collection-role-paths).

### Step-by-step deployment flow

```
  1. VALIDATE
     +-- Read all host_vars/evpn-lab/*.nac.yaml
     +-- Validate against JSON schema (types, required fields, ranges)
     +-- Connect to NDFC and diff current state vs desired state
     +-- If errors: fail fast, no changes made

  2. CREATE (dtc.create)
     +-- Create fabric "evpn-lab" in NDFC (if not exists)
     +-- Add switches by serial number + role
     +-- Configure underlay (OSPF, loopbacks, P2P links)
     +-- Configure overlay VRFs (VRF-Red, VRF-Blue)
     +-- Configure overlay networks (Net-Red, Net-Blue)
     +-- Configure interface policies (access ports on leaves)
     +-- Attach networks to leaves

  3. DEPLOY (dtc.deploy)
     +-- NDFC computes the config delta for each switch
     +-- Pushes NX-OS config to all switches via NXAPI
     +-- Verifies deployment status (all switches "In-Sync")
```

### Ansible Configuration

`ansible.cfg` has two settings worth noting:

```ini
[defaults]
collections_paths = ./collections:~/.ansible/collections
allow_broken_conditionals = true    # Required for NAC's Jinja2 templates

[persistent_connection]
connect_timeout = 120
command_timeout = 120
```

The `allow_broken_conditionals = true` is required because ansible-core 2.19+
is stricter about Jinja2 conditionals, and the NAC collection's templates hit
this. See [Challenge #6](#6-ansible-compatibility-with-broken-conditionals).

### What NDFC pushes to the switches

After Phase 2, each leaf has configuration like:

```
! VRF configuration
vrf context VRF-Red
  vni 150001
  rd auto
  address-family ipv4 unicast
    route-target import 65000:150001 evpn
    route-target export 65000:150001 evpn

! L2 network
vlan 2301
interface Vlan2301
  vrf member VRF-Red
  ip address 10.10.10.1/24        ! anycast gateway, same on all leaves
  fabric forwarding mode anycast-gateway

! VXLAN mapping
interface nve1
  member vni 130001
    mcast-group 239.1.1.1
  member vni 150001 associate-vrf

! Access port
interface Ethernet1/3
  switchport mode access
  switchport access vlan 2301
  spanning-tree port type edge
  spanning-tree bpduguard enable
```

### Verifying Phase 2

```bash
# Check NDFC fabric status via API
TOKEN=$(curl -sk -X POST https://192.168.1.250/login \
  -H "Content-Type: application/json" \
  -d '{"userName":"admin","userPasswd":"CHANGE_ME","domain":"local"}' | \
  python3 -c "import sys,json; print(json.load(sys.stdin)['token'])")

curl -sk -H "Authorization: Bearer $TOKEN" \
  "https://192.168.1.250/appcenter/cisco/ndfc/api/v1/lan-fabric/rest/control/fabrics" | \
  python3 -m json.tool | grep -E '"fabricName"|"operStatus"'

# Check switch inventory
curl -sk -H "Authorization: Bearer $TOKEN" \
  "https://192.168.1.250/appcenter/cisco/ndfc/api/v1/lan-fabric/rest/control/fabrics/evpn-lab/inventory/switchesByFabric" | \
  python3 -m json.tool | grep -E '"hostName"|"manageable"|"operStatus"'
```

---

## Verification

After all three phases complete, run these tests to confirm the fabric works.

### Test Matrix

| Test | Source | Destination | Expected | Result |
|------|--------|-------------|----------|--------|
| Intra-VRF Red | host-red-1 (10.10.10.11) | host-red-2 (10.10.10.12) | 0% loss | PASS (5/5 packets) |
| Intra-VRF Blue | host-blue-1 (10.20.20.11) | host-blue-2 (10.20.20.12) | 0% loss | PASS (5/5 packets) |
| Cross-VRF isolation | host-red-1 (10.10.10.11) | host-blue-2 (10.20.20.12) | 100% loss | PASS (isolated) |
| Cross-VRF isolation | host-blue-1 (10.20.20.11) | host-red-2 (10.10.10.12) | 100% loss | PASS (isolated) |

### Running verification from CML console

Connect to host consoles through CML (either the GUI or via the CML API
console endpoint) and run pings:

```bash
# On host-red-1 (CML console)
ping -c 5 10.10.10.12
# Expected: 5 packets transmitted, 5 received, 0% packet loss

# On host-blue-1 (CML console)
ping -c 5 10.20.20.12
# Expected: 5 packets transmitted, 5 received, 0% packet loss

# Cross-VRF (should fail)
# On host-red-1
ping -c 5 10.20.20.12
# Expected: 5 packets transmitted, 0 received, 100% packet loss
```

### Switch-level verification

```bash
# SSH to Leaf-1 (via Proxmox jump)
ssh root@192.168.1.158 "ssh ndfc@172.16.1.103"

# OSPF underlay
show ip ospf neighbor
# Should see Spine-1 as FULL neighbor

# BGP EVPN peers
show bgp l2vpn evpn summary
# Should see Spine-1 as established

# VTEP peers
show nve peers
# Should see Leaf-2's VTEP IP

# VXLAN VNI table
show nve vni
# Should show VNI 130001, 130002, 150001, 150002

# MAC table for VXLAN-learned MACs
show mac address-table vlan 2301
# Should show host-red-2's MAC learned via VXLAN (type: dynamic, with VTEP IP)
```

---

## Challenges and Fixes

These are all the issues encountered during the deployment, documented in the
order of pain they caused. Every single one of these cost real debugging time.

### 1. CML Alpine host config format

**The biggest time sink of the entire project.**

CML Alpine Linux nodes do NOT use cloud-init. The `configuration` field in the
CML topology YAML is sourced as a plain shell script at boot time. Multiple
cloud-init formats were tried before this was discovered:

What was tried and failed:

```yaml
# ATTEMPT 1: cloud-init YAML (WRONG)
configuration: |
  #cloud-config
  hostname: host-red-1
  runcmd:
    - ip address add 10.10.10.11/24 dev eth0

# ATTEMPT 2: cloud-init with write_files (WRONG)
configuration: |
  #cloud-config
  write_files:
    - path: /etc/network/interfaces
      content: |
        auto eth0
        iface eth0 inet static
          address 10.10.10.11/24

# ATTEMPT 3: cloud-init bootcmd (WRONG)
configuration: |
  #cloud-config
  bootcmd:
    - ip addr add 10.10.10.11/24 dev eth0
```

None of these worked. Hosts booted with no IP address and no connectivity.

**The fix:** The CML Alpine node definition documentation states: "Shell
commands in the configuration field of the node are just sourced as user root
when the node starts up." The correct format is plain shell commands:

```
hostname host-red-1
ip address add 10.10.10.11/24 dev eth0
ip link set dev eth0 up
ip route add default via 10.10.10.1
```

No `#cloud-config` header, no YAML, no indentation tricks. Just shell commands,
one per line, executed by the init system as root.

**How to verify:** After the lab starts, open the Alpine host console in CML
and run `ip addr show eth0`. The configured IP should be visible.

---

### 2. N9Kv boot variable for NDFC

**Symptom:** After adding switches to the NDFC fabric, they remained stuck in
"Migration" mode indefinitely. NDFC showed them as discovered but never
progressed to "Manageable". The NDFC logs showed: `Boot variables are not set.`

**Root cause:** NDFC checks that the switch has a persistent boot variable
configured. Without `boot nxos bootflash:<image>`, NX-OS does not store the
boot image path in the startup configuration. NDFC interprets this as the
switch being in a migration/upgrade state and refuses to proceed.

**The fix:** Add the boot variable to every N9Kv bootstrap configuration:

```
boot nxos bootflash:nxos64-cs.10.5.3.F.bin
```

This line is now part of the `_n9kv_bootstrap()` template in
`lib/topology_builder.py`.

**Important:** The filename must match the actual NX-OS binary on the switch's
bootflash. For the N9Kv 10.5.3.F image, this is `nxos64-cs.10.5.3.F.bin`.

---

### 3. cisco.dcnm collection bug (str vs dict crash)

**Symptom:** During Phase 2, Ansible crashed with:

```
AttributeError: 'str' object has no attribute 'get'
```

The traceback pointed to `obtain_federated_fabric_associations()` in
`cisco/dcnm/plugins/module_utils/network/dcnm/dcnm.py`.

**Root cause:** The function calls `msg = response.get('msg')` and then
immediately does `msg.get('DATA')`. When NDFC returns a plain string error
message (which happens with standalone, non-federated fabrics on certain NDFC
versions), `msg` is a string, not a dict. Calling `.get()` on a string raises
`AttributeError`.

**The fix:** A patch script at `scripts/patch_dcnm_bug.py` adds an
`isinstance(message, str)` check:

```python
message = federated_fabric_associations.get('msg')
if isinstance(message, str):
    # Treat any string error as non-federated (standalone fabric)
    return 'A federation manager does not exist'
else:
    error_msg = message.get('DATA')
```

Run the patch before Phase 2:

```bash
python scripts/patch_dcnm_bug.py
# Or with a custom collections path:
python scripts/patch_dcnm_bug.py --collections-path ./collections
```

The patch is idempotent (it checks if already applied before modifying).

---

### 4. Access vs trunk port conflict

**Symptom:** After NDFC deployed the fabric, hosts had no connectivity. Pings
from hosts to the gateway failed. Looking at the switch interface config showed
the host-facing ports were in trunk mode.

**Root cause:** When `ports` are specified in `network_attach_groups`, NDFC
creates trunk interfaces on those ports. Alpine hosts send untagged traffic.
With trunk mode on the switch, untagged frames hit native VLAN 1, not the
configured VLAN 2301/2302.

The initial (broken) configuration:

```yaml
# WRONG: ports in network_attach_groups creates trunk interfaces
network_attach_groups:
- name: net-red_attach
  switches:
  - hostname: Leaf-1
    ports:
    - Ethernet1/3        # <-- This triggers trunk mode
  - hostname: Leaf-2
    ports:
    - Ethernet1/3
```

**The fix (two-part):**

1. **Define access interfaces in topology.nac.yaml** with explicit `mode: access`
   and `access_vlan`:

```yaml
# topology.nac.yaml
- name: Leaf-1
  serial_number: 9YM9WYKT6R8
  role: leaf
  interfaces:
    - name: Ethernet1/3
      mode: access
      access_vlan: 2301
      spanning_tree_portfast: true
      enable_bpdu_guard: true
```

2. **Remove `ports` from network_attach_groups in networks.nac.yaml**. Just
   list the switch hostnames without specifying ports:

```yaml
# networks.nac.yaml
network_attach_groups:
- name: net-red_attach
  switches:
  - hostname: Leaf-1      # <-- No ports field
  - hostname: Leaf-2
```

This way, NDFC creates the VLAN and SVI on the leaf (via the network attach),
and the interface policy (from topology.nac.yaml) configures the physical port
as an access port on that VLAN.

---

### 5. NAC collection role paths

**Symptom:** Ansible playbook failed with "role not found" when using
`cisco.nac_dc_vxlan.create`.

**Root cause:** Version 0.6.0 of the cisco.nac_dc_vxlan collection restructured
its roles. The create and deploy roles moved under a `dtc` namespace.

**The fix:** Use the correct role names:

```yaml
# WRONG (old path, pre-0.6.0)
roles:
  - role: cisco.nac_dc_vxlan.create
  - role: cisco.nac_dc_vxlan.deploy

# CORRECT (0.6.0+)
roles:
  - role: cisco.nac_dc_vxlan.dtc.create
  - role: cisco.nac_dc_vxlan.dtc.deploy
```

The validate role path did NOT change:

```yaml
  - role: cisco.nac_dc_vxlan.validate    # Same as before
```

---

### 6. Ansible compatibility with broken conditionals

**Symptom:** ansible-core 2.19+ failed with errors about Jinja2 conditional
expressions in the NAC collection's templates.

**Root cause:** Newer Ansible versions enforce stricter Jinja2 conditional
evaluation. The NAC collection has templates that use patterns considered
"broken" by the stricter parser.

**The fix:** Add this to `ansible.cfg`:

```ini
[defaults]
allow_broken_conditionals = true
```

This tells Ansible to be lenient with the conditional syntax, matching the
behavior of older ansible-core versions.

---

### 7. Underlay allocation must be automatic

**Symptom:** After NDFC created the fabric, switches showed no underlay
configuration. OSPF neighbors did not form. NDFC displayed messages about
missing IP assignments for loopbacks and P2P links.

**Root cause:** Without `manual_underlay_allocation: false` in the underlay
config, NDFC defaults to expecting the operator to manually assign every
loopback IP and P2P subnet. Since we provided IP ranges (10.0.0.0/22 for
loopbacks, 10.1.0.0/16 for P2P), we need NDFC to allocate from those pools
automatically.

**The fix:** Set this explicitly in `underlay.nac.yaml`:

```yaml
vxlan:
  underlay:
    general:
      manual_underlay_allocation: false
```

---

### 8. SSH jump host for serial collection

**Symptom:** Direct SSH from the deployer host (Raspberry Pi on
192.168.1.0/24) to switch management IPs (172.16.1.0/24) timed out. The
switches were reachable from Proxmox but not from the deployer.

**Root cause:** vmbr1 has no physical uplink. The 172.16.1.0/24 subnet only
exists inside Proxmox. The deployer host has no L3 route to it.

**The fix:** Use Proxmox as an SSH jump host. Proxmox owns vmbr1 and can route
directly to 172.16.1.x. The `cml_manager.py` module opens a Paramiko SSH
connection to Proxmox (key-based auth), then tunnels a `direct-tcpip` channel
through to the switch management IP. Netmiko connects through this tunnel via
the `sock` parameter.

```python
# Simplified flow in cml_manager.py
jump_ssh = paramiko.SSHClient()
jump_ssh.connect(hostname="192.168.1.158", username="root")

jump_transport = jump_ssh.get_transport()
jump_channel = jump_transport.open_channel(
    "direct-tcpip", ("172.16.1.101", 22), ("127.0.0.1", 0)
)

with ConnectHandler(device_type="cisco_nxos", sock=jump_channel, ...) as conn:
    output = conn.send_command("show version")
```

---

### 9. Anycast gateway cross-leaf ping behavior

**Symptom:** Pinging from a switch SVI (e.g., Leaf-1's Vlan2301 interface at
10.10.10.1) to a host on the remote leaf (host-red-2 at 10.10.10.12 on
Leaf-2) failed. But host-to-host pings across leaves worked perfectly.

**Root cause:** This is expected EVPN anycast gateway behavior. Both Leaf-1
and Leaf-2 share the same anycast gateway IP (10.10.10.1) and MAC
(20:20:00:00:00:aa). When Leaf-1 sends an ICMP echo request to host-red-2:

```
  Leaf-1 SVI (10.10.10.1) --ping--> host-red-2 (10.10.10.12)

  host-red-2 receives the ping and sends reply to 10.10.10.1
  But 10.10.10.1 exists locally on Leaf-2 (anycast gateway)
  So the reply goes to Leaf-2's SVI, not back through VXLAN to Leaf-1
  Leaf-1 never receives the reply.
```

**Not a bug.** This is the correct behavior for EVPN distributed anycast
gateways. The important test is host-to-host ping, which works correctly
because host source IPs are unique and EVPN knows which leaf each host sits
behind.

---

## CI/CD Pipeline (Docker-Based)

The `.gitlab-ci.yml` implements a Docker-based pipeline with a custom runner
image that has all dependencies pre-installed. No setup stage needed.

```
  git push (HTTPS, self-signed TLS)
     |
     v
  Docker Runner pulls ansible-runner:latest
  from local Container Registry (192.168.1.252:5050)
     |
     v
  +-- validate ------+
  |  NAC schema check|     Automatic. Fails fast on errors.
  |  NDFC diff       |     Container uses host networking.
  +--------+---------+     Direct access to NDFC at 172.16.1.250.
           |
           v
  +-- deploy --------+
  |  NAC create      |     MANUAL gate. Human must click Run.
  |  NAC deploy      |     Pushes config to NDFC and switches.
  +---------+--------+
            |
            v
  Fabric state matches host_vars/ YAML

  +-- build-image ---+
  |  Rebuild runner  |     MANUAL. Only when deps change.
  |  Push to registry|
  +---------+--------+
```

### Required CI/CD Variables

Set in GitLab: Settings > CI/CD > Variables (mark passwords as Masked):

| Variable | Value | Masked |
|----------|-------|--------|
| ND_HOST | 172.16.1.250 | No |
| ND_USERNAME | admin | No |
| ND_PASSWORD | (your password) | Yes |
| ND_DOMAIN | local | No |
| NDFC_SW_USERNAME | ndfc | No |
| NDFC_SW_PASSWORD | (your password) | Yes |
| ANSIBLE_VAULT_PASSWORD | (vault password) | Yes |

### Credential Flow

```
CI Pipeline:  GitLab CI/CD masked variables -> env vars in container
Local dev:    source .env -> env vars in shell
Fallback:     Ansible Vault encrypted vault.yml -> decrypted at runtime
```

See [docker-cicd.md](docker-cicd.md) for full details.

---

## Quick Reference

### Running the deployer

```bash
# Full deployment (all three phases)
python3 deploy.py --all

# Individual phases
python3 deploy.py --phase 0          # Infrastructure
python3 deploy.py --phase 1          # CML lab + serials
python3 deploy.py --phase 2          # Ansible fabric deploy

# Verbose mode
python3 deploy.py --all -v

# Cleanup (stop and remove CML lab)
python3 deploy.py --cleanup

# Custom config file
python3 deploy.py --all --config /path/to/config.yaml
```

### Running Ansible directly

```bash
source .env

# Validate only (read-only, no changes)
ansible-playbook -i inventory.yaml vxlan.yaml --tags role_validate

# Create + deploy
ansible-playbook -i inventory.yaml vxlan.yaml --tags role_create,role_deploy

# Full run (validate + create + deploy)
ansible-playbook -i inventory.yaml vxlan.yaml

# With debug output
ansible-playbook -i inventory.yaml vxlan.yaml -vvv
```

### Patching the dcnm bug

```bash
python scripts/patch_dcnm_bug.py
```

### NX-OS switch diagnostics

```
show version | include Processor Board ID     # Serial number
show ip ospf neighbor                         # Underlay OSPF
show bgp l2vpn evpn summary                  # EVPN BGP peers
show nve peers                                # VTEP peers
show nve vni                                  # VNI table
show vlan                                     # VLAN database
show mac address-table                        # MAC table
show ip route vrf VRF-Red                     # VRF routing table
show running-config interface Ethernet1/3     # Access port config
show running-config | section "interface nve" # VXLAN NVE config
```

### Proxmox commands

```bash
qm list                              # All VMs
qm config 100                        # ND VM hardware config
qm config 101                        # CML VM hardware config
brctl show                           # Linux bridges
ip addr show vmbr1                   # vmbr1 state
```

---

## Current State

### Completed

- Phase 0: vmbr1 created on Proxmox, ND net2 moved to vmbr1, CML bridge1 active
- Phase 1: Lab running with 3 switches and 4 hosts, serials collected, NAC YAML generated
- Phase 2: Fabric deployed via NetAsCode (validate + create + deploy all passed)
- All 4 verification tests pass (intra-VRF ping + cross-VRF isolation)

### Switch Serial Numbers (current lab instance)

| Switch | Serial Number | Management IP |
|--------|--------------|---------------|
| Spine-1 | 95J0UMZIIC1 | 172.16.1.101 |
| Leaf-1 | 9YM9WYKT6R8 | 172.16.1.103 |
| Leaf-2 | 92RMGBFDSXD | 172.16.1.104 |

Note: N9Kv serial numbers are randomized at each boot. If the lab is
destroyed and recreated, new serials will be generated and Phase 1 will
collect them automatically.

### Phase 0c: Docker-Based CI/CD (Completed)

- Automation VM 102 (Ubuntu 24.04) with HTTPS GitLab CE + Container Registry
- Docker CE with custom ansible-runner image (all deps pre-installed)
- Self-signed TLS (CA + server cert with SAN for both IPs)
- Docker executor with host networking (direct NDFC/switch access)
- Ansible Vault integration for encrypted credential storage
- Pipeline: validate (auto) -> deploy (manual) -> build-image (manual)

### Pending

- Additional topology sizes (2-spine, 4-leaf)

---

## Deploying to a New Environment

The project is fully portable. All environment-specific values live in `config.yaml`.
To replicate on a different Proxmox host, copy `config.example.yaml` to `config.yaml`
and update these sections:

### Proxmox Host

```yaml
proxmox:
  host: "<your-proxmox-ip>"     # Proxmox API/SSH address
  user: "root@pam"
  ssh_user: "root"
  bridges:
    management: "vmbr0"         # bridge with physical uplink to your LAN
    data: "vmbr1"               # internal bridge (no uplink), created if missing
```

### Nexus Dashboard

- `nexus_dashboard.management_ip` / `data_ip`: pick free IPs on your subnets
- `nexus_dashboard.interfaces.*.mac`: get these from your ND OVA after importing it into Proxmox (`qm config <vmid>`)

### CML

- `cml.host`: management IP for the CML VM
- `cml.bridges.net1.bridge`: must match `proxmox.bridges.data` so switches reach NDFC

### Automation Host

- `automation_host.networks.net0.ip/gateway`: management subnet
- `automation_host.networks.net0.nameservers`: DNS resolvers for the VM
- `automation_host.networks.net1.ip`: data plane IP (must be on the same L2 as switch mgmt)
- `automation_host.os_iso`: Proxmox storage path to the Ubuntu ISO

### Fabric and Switches

- `fabric.ntp_server`: NTP server reachable from switch management VRF
- `switches.image`: CML image filename (must be uploaded to CML first)
- `switches.nodes[*].mgmt_ip`: unique IPs in the data subnet (172.16.1.0/24 by default)

### Scripts Auto-Read from config.yaml

The shell scripts `build-runner-image.sh` and `generate-tls-cert.sh` automatically
read IPs and ports from `config.yaml`. You do not need to pass arguments unless you
want to override for a one-off run.

Priority order: CLI argument > environment variable > config.yaml > hardcoded fallback.

### Generated Files

The following files are generated by Phase 1 and are not tracked in git:

```
host_vars/evpn-lab/global.nac.yaml
host_vars/evpn-lab/underlay.nac.yaml
host_vars/evpn-lab/vrfs.nac.yaml
host_vars/evpn-lab/networks.nac.yaml
host_vars/evpn-lab/topology.nac.yaml
```

Run `python deploy.py phase1` to regenerate them from your config.yaml.

### CI/CD Variables

The `.gitlab-ci.yml` uses `CI_REGISTRY_IMAGE` to resolve the runner image path
automatically. No project-specific paths are hardcoded. Set these CI/CD variables
in GitLab (Settings > CI/CD > Variables):

| Variable | Purpose |
|----------|---------|
| ND_HOST | NDFC data plane IP |
| ND_USERNAME | NDFC admin user |
| ND_PASSWORD | NDFC admin password |
| ND_DOMAIN | NDFC login domain |
| NDFC_SW_USERNAME | Switch NDFC user |
| NDFC_SW_PASSWORD | Switch NDFC password |
| ANSIBLE_VAULT_PASSWORD | Vault decryption key |

---

*Document generated 2026-02-26. Reflects the state of the evpn-deployer project
at the time of writing. For troubleshooting specific errors, see
[troubleshooting.md](troubleshooting.md). For design rationale, see
[architecture.md](architecture.md).*
