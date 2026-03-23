# EVPN Fabric Deployer - Architecture

## Overview

The EVPN Fabric Deployer automates end-to-end provisioning of a VXLAN/EVPN data-center
fabric inside a virtualized lab environment. It ties together three products:

- **Cisco Modeling Labs (CML)** - spins up N9Kv virtual switches that emulate the
  physical fabric hardware
- **Cisco Nexus Dashboard (ND) + NDFC** - the SDN controller that owns the fabric
  lifecycle (underlay, overlay, VRFs, networks, policy)
- **NetAsCode (cisco.nac_dc_vxlan)** - an Ansible collection that treats NDFC
  configuration as declarative YAML, allowing the fabric state to be version-controlled
  and deployed through a CI/CD pipeline like any other piece of infrastructure code

The project removes all manual steps: clicking through the NDFC GUI, hand-crafting
NX-OS configs, or guessing switch serial numbers. The `deploy.py` orchestrator runs
three sequential phases that take you from a bare Proxmox hypervisor to a fully
operational EVPN fabric in one command.

---

## Infrastructure Layout

### Proxmox Host

All VMs run on a single Proxmox VE node. Two Linux bridges provide network segmentation:

- `vmbr0` - LAN-facing management bridge (192.168.1.0/24). Carries SSH, NDFC UI,
  GitLab, and general internet traffic.
- `vmbr1` - Internal-only data bridge (172.16.1.0/24, no physical uplink). Used
  exclusively for switch management traffic between CML switch VMs and NDFC. This
  isolation keeps the lab fabric off the production LAN.

```
┌─────────────────────────────────────────────────────────────────────────┐
│  Proxmox VE (192.168.1.158)                                             │
│                                                                         │
│  ┌──────────────────┐  ┌──────────────────┐  ┌──────────────────────┐  │
│  │   ND  (VM 100)   │  │   CML (VM 101)   │  │ Automation (VM 102)  │  │
│  │   64 GB RAM      │  │   48 GB RAM      │  │ 8 GB RAM             │  │
│  │   8 vCPU         │  │   16 vCPU        │  │ 4 vCPU               │  │
│  │                  │  │                  │  │ GitLab CE + Ansible  │  │
│  │  mgmt0  ─vmbr0─  │  │  bridge0 ─vmbr0─ │  │ net0  ──vmbr0──────  │  │
│  │  mgmt1  ─vmbr0─  │  │                  │  │ (192.168.1.252)      │  │
│  │                  │  │  bridge1 ─vmbr1─ │  │                      │  │
│  │  fabric0 ─vmbr1─ │  │                  │  │ net1  ──vmbr1──────  │  │
│  │  (172.16.1.250)  │  │                  │  │ (172.16.1.10)        │  │
│  └──────────────────┘  └──────────────────┘  └──────────────────────┘  │
│           │                     │                       │               │
│      vmbr0 (LAN)           vmbr1 (internal)        vmbr0 + vmbr1       │
│      192.168.1.0/24        172.16.1.0/24                               │
└─────────────────────────────────────────────────────────────────────────┘
                                  │
                    Physical NIC (LAN uplink on vmbr0 only)
```

### Network Segmentation

```
  Internet / Home LAN (192.168.1.0/24)
        │
        │ vmbr0 (LAN bridge - physical uplink)
        ├──────────────────────────────────────────────────────┐
        │                                                       │
   ND mgmt0/mgmt1                                   Automation net0
   (192.168.1.250)                                  (192.168.1.252)
   CML bridge0                                      GitLab UI
   (192.168.1.251)                                  SSH access


  172.16.1.0/24 (internal, vmbr1 - NO physical uplink)
        │
        ├── ND fabric0      172.16.1.250  (NDFC reachability by switches)
        ├── Automation net1 172.16.1.10   (Ansible control plane to NDFC)
        ├── CML bridge1     (L2 pass-through for switch mgmt0 interfaces)
        │     ├── Spine-1 mgmt0  172.16.1.101
        │     ├── Spine-2 mgmt0  172.16.1.102
        │     ├── Leaf-1  mgmt0  172.16.1.103
        │     └── Leaf-2  mgmt0  172.16.1.104
        └── Default gateway: 172.16.1.250 (ND acts as L3 gateway for this subnet)
```

---

## Fabric Topology

The virtual fabric mirrors a standard 2-tier spine-leaf design commonly deployed
in production data centers. Each link uses a /31 subnet for point-to-point routing.
OSPF runs on all fabric links to build the underlay reachability. BGP EVPN runs
between all switches using the spines as route reflectors.

```
                    ┌─────────────────────────────────┐
                    │        UNDERLAY (OSPF Area 0)   │
                    │    BGP EVPN Route Reflectors     │
                    └─────────────────────────────────┘

          ┌──────────────────┐        ┌──────────────────┐
          │    Spine-1       │        │    Spine-2       │
          │  172.16.1.101    │        │  172.16.1.102    │
          │  Lo0: 10.0.0.1   │        │  Lo0: 10.0.0.2   │
          │  VTEP: 10.100.   │        │  VTEP: 10.100.   │
          │        100.1     │        │        100.2     │
          └────────┬─────────┘        └──────┬───────────┘
                   │                         │
          Eth1/1   │    Eth1/2    Eth1/1  │    Eth1/2
                   │                         │
          ┌────────┴──────────────────────────┴──────────┐
          │                                               │
┌─────────┴────────┐                          ┌──────────┴────────┐
│     Leaf-1       │                          │     Leaf-2        │
│  172.16.1.103    │                          │  172.16.1.104     │
│  Lo0: 10.0.0.3   │                          │  Lo0: 10.0.0.4    │
│  VTEP: 10.100.   │                          │  VTEP: 10.100.    │
│        100.3     │                          │        100.4      │
└─┬──┬──┬──┬──────┘                          └──────┬────┬───────┘
  │  │  │  │                                        │    │
  │  │  │  Eth1/6                              Eth1/3   Eth1/4
  │  │  │  │                                        │    │
  │  │  Eth1/5  Eth1/4                              │    │
  │  │  │  │    │     OVERLAY (VXLAN/EVPN)          │    │
  │  │  │  │    │                             ┌─────┴─┐ ┌┴──────────┐
  │  │  │  │    │                             │host-  │ │ host-     │
  │  │  │  │    │                             │red-2  │ │ blue-2    │
  │  │  │  │    └──────────┐                  │VRF-Red│ │ VRF-Blue  │
  │  │  │  └────┐          │                  │10.10. │ │ 10.20.    │
  │  │  │       │          │                  │10.12  │ │ 20.12     │
  │  │  │  ┌────┴────────┐ │                  └───────┘ └───────────┘
  │  │  │  │    fw-1     │ │
  │  │  │  │  (Alpine)   │ │
  │  │  │  │ eth0   eth1 │ │
  │  │  └──┤10.10. 10.20.├─┘
  │  │     │10.254 20.254│
  │  │     │ VRF-R VRF-B │
  │  │     │iptables FWD │
  │  │     └─────────────┘
  │  │
  │  Eth1/3
  │  │
┌─┴──┴──┐ ┌──────────┐
│host-  │ │host-     │
│red-1  │ │blue-1    │
│VRF-Red│ │VRF-Blue  │
│10.10. │ │10.20.    │
│10.11  │ │20.11     │
└───────┘ └──────────┘

  VLAN 2301 / VNI 130001 (Net-Red,  GW 10.10.10.1)   -> VRF-Red  / VNI 150001
  VLAN 2302 / VNI 130002 (Net-Blue, GW 10.20.20.1)   -> VRF-Blue / VNI 150002

  Inter-VRF routing: fw-1 on Eth1/5 (VRF-Red) + Eth1/6 (VRF-Blue)
  VRF-Lite static routes on Leaf-1 forward cross-VRF traffic through fw-1
  See: docs/inter-vrf-routing.md
```

---

## Deployment Workflow

The `deploy.py` orchestrator runs three sequential phases. Each phase is idempotent
and can be re-run in isolation using `--phase` flags.

```
  ┌───────────────────────────────────────────────────────────────────────┐
  │                        deploy.py Orchestration                        │
  └───────────────────────────────────────────────────────────────────────┘

  Phase 0: Infrastructure Provisioning
  ─────────────────────────────────────
  Input: config.yaml
        │
        ├─[1] Create vmbr1 on Proxmox if it does not exist
        │     (edit /etc/network/interfaces, ifreload -a)
        │
        ├─[2] Attach ND VM net2 (fabric0) to vmbr1
        │     (move from vmbr0, configure 172.16.1.250 inside ND)
        │
        ├─[3] Add CML VM NIC for bridge1 (vmbr1)
        │     (CML recreates bridge1 at each boot, this adds the Proxmox tap)
        │
        └─[4] Create Automation VM 102
              (Ubuntu 24.04, 4 vCPU, 8 GB, 50 GB, two NICs)
              then: install GitLab CE, install Ansible + collections

  Phase 1: CML Lab Bring-Up
  ──────────────────────────
  Input: config.yaml + N9Kv image already loaded into CML
        │
        ├─[1] Import EVPN lab topology YAML into CML
        │     (2x Spine, 2x Leaf, 4x host nodes, links)
        │
        ├─[2] Start all nodes, wait for SSH readiness
        │
        ├─[3] SSH into each switch, configure:
        │       - hostname, mgmt0 IP + default route
        │       - feature ssh, feature nxapi, SNMPv3 user (ndfc/CHANGE_ME)
        │       - NTP, boot mode
        │
        └─[4] Collect switch serial numbers via "show version"
              and write to host_vars/<switch>/serial.yaml

  Phase 2: NDFC NetAsCode Deployment
  ─────────────────────────────────────
  Input: host_vars/ (NetAsCode data model)
        │
        ├─[1] (via GitLab CI: validate stage)
        │     ansible-playbook vxlan.yaml --tags role_validate
        │     Validates host_vars schema, diffs against live NDFC
        │
        ├─[2] (via GitLab CI: deploy stage - manual approval)
        │     ansible-playbook vxlan.yaml --tags role_create,role_deploy
        │     Creates fabric, adds switches, pushes underlay + overlay config
        │
        └─[3] (via GitLab CI: remove stage - manual, or deploy.py --remove)
              ansible-playbook vxlan.yaml --tags role_remove -e "..._delete_mode=true"
              Removes resources no longer defined in YAML from NDFC
```

---

## NetAsCode Data Model

NetAsCode (`cisco.nac_dc_vxlan`) reads all fabric intent from YAML files under
`host_vars/<fabric-name>/`. Each file maps to a specific NDFC API domain. The
collection validates the schema before touching NDFC, making schema errors safe
and auditable.

```
host_vars/
└── evpn-lab/                        # Must match inventory hostname
    ├── fabric.yaml                  # Fabric-level settings
    │     bgp_as, anycast_gw_mac,
    │     underlay routing, MTU,
    │     NTP, replication mode
    │
    ├── switches.yaml                # Switch inventory for NDFC
    │     Each entry: serial_number,
    │     role (spine/leaf),
    │     hostname, mgmt IP
    │
    ├── interfaces.yaml              # Fabric-facing interfaces (P2P links)
    │     Per-switch interface config,
    │     IP addressing for underlay
    │
    ├── vrfs.yaml                    # L3 VRF definitions
    │     name, vrf_id (L3 VNI),
    │     vlan_id (SVI vlan)
    │
    ├── networks.yaml                # L2 network / segment definitions
    │     name, net_id (L2 VNI),
    │     vlan_id, gateway IP,
    │     VRF association,
    │     per-leaf attach config
    │
    └── overlay_extensions.yaml      # VRF-Lite static routes (inter-VRF)
          vrf_lites: per-VRF static
          routes for cross-VRF traffic
          via service nodes (firewalls)
```

### How a network reaches the fabric

```
  networks.yaml defines:
    Net-Red -> VRF-Red -> VLAN 2301 -> VNI 130001 -> GW 10.10.10.1/24

  NDFC pushes to all attached leafs:
    vlan 2301
    interface Vlan2301
      vrf member VRF-Red
      ip address 10.10.10.1/24  (anycast, same on all leafs)
    evpn
      vni 130001 l2
        rd auto
        route-target import auto
        route-target export auto

  VRF-Red carries the L3 VNI:
    vrf context VRF-Red
      vni 150001
      rd auto
      address-family ipv4 unicast
        route-target import 65000:150001 evpn
        route-target export 65000:150001 evpn
```

---

## CI/CD Pipeline Flow (Docker-Based)

```
  Developer pushes to GitLab (https://192.168.1.252)
        |
        v
  +-------------------------------------------------------------+
  |  GitLab CI/CD Pipeline (.gitlab-ci.yml)                     |
  |                                                             |
  |  Docker Runner pulls ansible-runner:latest                  |
  |  from local Container Registry (192.168.1.252:5050)         |
  |  All deps pre-installed (no setup stage needed)             |
  |                                                             |
  |  Stage 1: validate (automatic)                              |
  |  -----------------------------------------------------------+
  |  Container runs on host network (direct NDFC access)        |
  |  ansible-playbook vxlan.yaml --tags role_validate           |
  |  Schema check + config diff output in CI log                |
  |                                        v pass               |
  |  Stage 2: deploy (manual gate)                              |
  |  -----------------------------------------------------------+
  |  Human reviews diff in validate log                         |
  |  Clicks "Run" in GitLab UI                                  |
  |  ansible-playbook vxlan.yaml --tags role_create,role_deploy |
  |  NDFC applies config to switches                            |
  |                                                             |
  |  Stage 3: remove (manual gate, three options)               |
  |  -----------------------------------------------------------+
  |  remove-networks: network_delete_mode=true                  |
  |  remove-vrfs:     vrf_delete_mode=true                      |
  |  remove-all:      all delete modes enabled                  |
  |  ansible-playbook vxlan.yaml --tags role_remove             |
  |  Removes resources absent from YAML from NDFC               |
  |                                                             |
  |  Stage 4: build-image (manual, on dependency changes)       |
  |  -----------------------------------------------------------+
  |  Rebuilds ansible-runner Docker image                       |
  |  Pushes to local Container Registry                         |
  +-------------------------------------------------------------+
        |
        v
  Fabric state is live and matches host_vars/ YAML
```

The pipeline uses:
- GitLab protected/masked CI variables for credentials (env vars)
- Ansible Vault encrypted `vault.yml` as fallback for local runs
- Custom Docker runner image with all dependencies baked in
- Host networking for direct NDFC/switch access on 172.16.1.0/24

No secrets are stored in the repository. See [docker-cicd.md](docker-cicd.md)
for details.

---

## Technology Stack

| Layer | Technology | Version | Purpose |
|---|---|---|---|
| Hypervisor | Proxmox VE | 8.x | Host for all VMs |
| SDN Controller | Cisco Nexus Dashboard + NDFC | 3.x | Fabric lifecycle manager |
| Virtual Lab | Cisco Modeling Labs | 2.7+ | N9Kv switch emulation |
| Switch Image | N9Kv (NX-OS) | 10.4.3 | Virtual Nexus 9300v |
| Orchestrator | Python 3.11 | 3.11+ | deploy.py Phase 0/1/2 driver |
| Config Framework | Ansible | 2.15+ | NetAsCode playbook runner |
| Ansible Collection | cisco.nac_dc_vxlan | 0.6.0 | NDFC declarative config |
| Ansible Collection | cisco.dcnm | 3.10.0 | NDFC API modules |
| CI/CD | GitLab CE | 17.x | Pipeline host (VM 102, HTTPS + Registry) |
| Containers | Docker CE | 24.x | Runner image host |
| Registry | GitLab Container Registry | - | Custom runner image storage |
| CML Client | virl2-client | 2.9+ | CML lab management |
| SSH Library | Paramiko / Netmiko | 3.x / 4.x | Switch bootstrap |
| Data Format | YAML | - | All config and host_vars |

---

## Design Decisions

**Why vmbr1 has no physical uplink**

The internal bridge (172.16.1.0/24) is intentionally isolated from the LAN. Switch
management traffic, NDFC telemetry, and BGP EVPN signaling never leave Proxmox.
This eliminates the risk of lab ARP/BGP leaking onto the production network and keeps
all fabric traffic at memory speed inside the hypervisor.

**Why ND sits on both bridges**

ND needs LAN access (vmbr0) so you can reach the NDFC GUI from your workstation.
It needs vmbr1 access (fabric0/172.16.1.250) so the virtual switches can reach
NDFC for discovery, telemetry, and config push. Putting NDFC on two bridges is
the standard split-management pattern that mirrors real ND deployments.

**Why CML bridge1 is ephemeral**

CML manages its own internal bridges at the application layer. When CML restarts, it
recreates bridge1 based on its lab topology, but the Proxmox tap attachment to vmbr1
survives because it is defined in the VM hardware config. Phase 1 of deploy.py
handles this by re-attaching bridge1 to vmbr1 each time if needed.

**Why serial numbers are harvested via SSH and not SNMP**

At bootstrap time the switches are brand-new and have only the minimal mgmt0 config
applied. NDFC needs serial numbers to add switches to the fabric inventory. SSH to
`show version` is the most reliable method at this stage because SNMPv3 may not be
fully configured yet. After full bootstrap the switches expose full SNMP.

**Why deploy is a manual gate in CI**

The validate stage produces a human-readable diff of what NDFC will change. Fabric
config errors (wrong VNI, wrong subnet) can affect reachability for all attached
hosts. Requiring a human to review the diff before approving the deploy prevents
automated accidents in a shared lab.
