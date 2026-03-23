# Inter-VRF Routing Design

## Overview

In a VXLAN/EVPN fabric, VRFs provide Layer 3 segmentation. By design, traffic
inside VRF-Red cannot reach VRF-Blue and vice versa. This is the whole point of
VRF isolation, but it also means hosts in different VRFs cannot communicate at
all, even when they sit on the same leaf.

The solution used here is a **firewall service node with VRF-Lite static
routes**. An Alpine Linux VM (`fw-1`) acts as a routing hop between VRFs. It
has one leg in each VRF, connected to the leaf via dedicated access ports.
Static routes on the leaf (pushed through NAC overlay extensions) steer
inter-VRF traffic toward the firewall, which forwards or drops packets based on
iptables policy.

This keeps the leaf as the default gateway for all hosts. The firewall only
handles traffic that crosses VRF boundaries.

---

## Topology

```
                    +-----------+
                    |  Spine-1  |
                    +-----+-----+
                          |
                   Eth1/1 | Eth1/2
                          |
                    +-----+-----+
                    |   Leaf-1  |
                    +--+--+--+--+
                       |  |  |  |
            Eth1/3 ----+  |  |  +---- Eth1/6
            Eth1/4 -------+  +------- Eth1/5
                |         |       |         |
                |         |       |         |
        +-------+--+  +--+-------+  +------+-------+
        |host-red-1|  |host-blue-1|  |     fw-1     |
        |VRF-Red   |  |VRF-Blue   |  | eth0    eth1 |
        |10.10.10.11|  |10.20.20.11|  |10.10.10.254  10.20.20.254|
        +----------+  +-----------+  +---------------------------+
                                      VRF-Red      VRF-Blue
```

Interface mapping on Leaf-1:

| Leaf Port    | Connected To        | VRF      | Subnet        |
|--------------|---------------------|----------|---------------|
| Ethernet1/3  | host-red-1 eth0     | VRF-Red  | 10.10.10.0/24 |
| Ethernet1/4  | host-blue-1 eth0    | VRF-Blue | 10.20.20.0/24 |
| Ethernet1/5  | fw-1 eth0           | VRF-Red  | 10.10.10.0/24 |
| Ethernet1/6  | fw-1 eth1           | VRF-Blue | 10.20.20.0/24 |

---

## Traffic Flow

Packet path when host-red-1 (10.10.10.11) pings host-blue-1 (10.20.20.11):

1. **host-red-1 -> Leaf-1 (VRF-Red)**
   host-red-1 sends ICMP echo to its default gateway 10.10.10.1 (Leaf-1 anycast
   GW in VRF-Red). The destination 10.20.20.11 is not in the local subnet, so
   the host ARPs for the gateway and sends the packet out eth0.

2. **Leaf-1 VRF-Red routing lookup**
   Leaf-1 receives the packet in VRF-Red. The static route for 10.20.20.0/24
   in VRF-Red points to next-hop 10.10.10.254 (fw-1 eth0). Leaf-1 forwards the
   packet out Ethernet1/5 to the firewall.

3. **fw-1 forwards across VRFs**
   fw-1 receives the packet on eth0 (10.10.10.254). IP forwarding is enabled.
   The kernel routing table has a route for 10.20.20.0/24 via eth1. iptables
   FORWARD chain evaluates the packet. If ICMP is allowed, the packet is
   forwarded out eth1 (10.20.20.254).

4. **Leaf-1 VRF-Blue receives from fw-1**
   The packet arrives on Ethernet1/6, which is in VRF-Blue. Leaf-1 does a
   routing lookup in VRF-Blue for 10.20.20.11. The destination is a directly
   connected subnet (10.20.20.0/24), so Leaf-1 forwards to host-blue-1 on
   Ethernet1/4.

5. **host-blue-1 receives the ICMP echo**
   host-blue-1 receives the ping and generates an ICMP echo reply to
   10.10.10.11. The reply follows the same path in reverse through its default
   gateway.

6. **Return path through fw-1**
   host-blue-1 sends the reply to 10.20.20.1 (Leaf-1 anycast GW in VRF-Blue).
   Leaf-1 VRF-Blue has a static route for 10.10.10.0/24 via 10.20.20.254
   (fw-1 eth1). The packet goes to fw-1, which forwards it back to eth0
   (VRF-Red), and Leaf-1 delivers it to host-red-1 on Ethernet1/3.

---

## Configuration Reference

### config.yaml: service_nodes

The `service_nodes` section in `config.yaml` defines firewall VMs that provide
inter-VRF routing. The deployer uses this to:

- Create the Alpine Linux VM in CML (`topology_builder.py`)
- Wire the VM interfaces to the correct leaf ports
- Generate VRF-Lite static routes via NAC (`nac_generator.py`)

```yaml
service_nodes:
  - name: "fw-1"
    type: "firewall"
    image: "alpine"
    ram_mb: 512
    connected_to: "Leaf-1"
    interfaces:
      - name: "eth0"
        leaf_interface: "Ethernet1/5"
        ip: "10.10.10.254/24"
        gateway: "10.10.10.1"
        vrf: "VRF-Red"
      - name: "eth1"
        leaf_interface: "Ethernet1/6"
        ip: "10.20.20.254/24"
        vrf: "VRF-Blue"
    forwarding: true
    firewall_rules:
      - protocol: "icmp"
        action: "accept"
```

Key fields:

- `connected_to`: the leaf switch this service node attaches to
- `interfaces[].leaf_interface`: the Ethernet port on the leaf (must not overlap with host ports)
- `interfaces[].vrf`: determines which VRF the leaf port belongs to
- `forwarding: true`: enables `net.ipv4.ip_forward=1` on the Alpine VM
- `firewall_rules`: translated to iptables FORWARD rules on the VM

---

## NAC Data Model: overlay_extensions.nac.yaml

The `generate_overlay_extensions()` function in `nac_generator.py` reads the
`service_nodes` config and produces VRF-Lite static routes. These routes tell
the leaf to forward cross-VRF traffic to the firewall instead of dropping it.

For the config above, the generated `overlay_extensions.nac.yaml` looks like:

```yaml
vxlan:
  overlay_extensions:
    vrf_lites:
      - name: fw-1_vrf_red_static
        vrf: VRF-Red
        switches:
          - name: Leaf-1
            static_routes:
              static_ipv4:
                - prefix: 10.20.20.0/24
                  next_hops:
                    - ip: 10.10.10.254

      - name: fw-1_vrf_blue_static
        vrf: VRF-Blue
        switches:
          - name: Leaf-1
            static_routes:
              static_ipv4:
                - prefix: 10.10.10.0/24
                  next_hops:
                    - ip: 10.20.20.254
```

The logic:

- In **VRF-Red**, a static route for **10.20.20.0/24** (VRF-Blue's subnet) points
  to **10.10.10.254** (fw-1's eth0 in VRF-Red).
- In **VRF-Blue**, a static route for **10.10.10.0/24** (VRF-Red's subnet) points
  to **10.20.20.254** (fw-1's eth1 in VRF-Blue).

This creates a symmetric routing path through the firewall for both directions.

The generator computes subnets from the overlay network gateway addresses (e.g.,
gateway `10.10.10.1/24` becomes subnet `10.10.10.0/24`) and iterates over all
interface pairs on each service node to produce the cross-VRF route entries.

---

## Firewall Policy (iptables on fw-1)

The firewall VM runs Alpine Linux with iptables. The default policy is
restrictive: drop everything in the FORWARD chain, then allow specific traffic.

### Rule set

```
# Default policy: drop forwarded traffic
iptables -P FORWARD DROP

# Allow established and related connections (return traffic)
iptables -A FORWARD -m state --state ESTABLISHED,RELATED -j ACCEPT

# Allow ICMP (ping) between VRFs
iptables -A FORWARD -p icmp -j ACCEPT
```

### What this does

- `FORWARD DROP`: no traffic crosses VRF boundaries unless explicitly permitted.
  This is the security control point. Without the firewall, VRFs are fully
  isolated. With the firewall but default DROP, they remain isolated until rules
  are added.

- `ESTABLISHED,RELATED`: once a permitted flow is initiated (e.g., an ICMP echo
  from VRF-Red to VRF-Blue), the return traffic (echo reply) is automatically
  allowed. This avoids needing separate rules for each direction.

- `ICMP ACCEPT`: allows ping between VRFs. This is the only explicitly permitted
  protocol in the current lab configuration. Additional rules can be added to
  the `firewall_rules` list in `config.yaml` for TCP/UDP services.

### Extending the policy

To allow SSH (TCP/22) between VRFs, add to `config.yaml`:

```yaml
firewall_rules:
  - protocol: "icmp"
    action: "accept"
  - protocol: "tcp"
    port: 22
    action: "accept"
```

---

## Verification

### Ping from leaf VRF contexts

SSH into Leaf-1 and verify reachability to the firewall from each VRF:

```
Leaf-1# ping 10.10.10.254 vrf VRF-Red
Leaf-1# ping 10.20.20.254 vrf VRF-Blue
```

Both should succeed. If either fails, the firewall interface or VLAN
configuration on the leaf port is incorrect.

### Cross-VRF ping from hosts

From host-red-1, ping host-blue-1:

```
host-red-1:~# ping -c 4 10.20.20.11
```

From host-blue-1, ping host-red-1:

```
host-blue-1:~# ping -c 4 10.10.10.11
```

If these fail but the leaf-to-firewall pings above succeed, check the static
routes on Leaf-1:

```
Leaf-1# show ip route vrf VRF-Red
Leaf-1# show ip route vrf VRF-Blue
```

Look for the static routes pointing to 10.10.10.254 and 10.20.20.254.

### Firewall rule verification

On fw-1, inspect the iptables counters:

```
fw-1:~# iptables -L -v -n
```

Expected output (after successful pings):

```
Chain FORWARD (policy DROP)
 pkts bytes target     prot opt in     out     source       destination
    4   336 ACCEPT     all  --  *      *       0.0.0.0/0    0.0.0.0/0    state RELATED,ESTABLISHED
    4   336 ACCEPT     icmp --  *      *       0.0.0.0/0    0.0.0.0/0
```

The `pkts` column should be non-zero after running ping tests. If the FORWARD
policy shows `ACCEPT` instead of `DROP`, the firewall is not enforcing policy
and all inter-VRF traffic will pass without filtering.

### Verify IP forwarding on fw-1

```
fw-1:~# sysctl net.ipv4.ip_forward
net.ipv4.ip_forward = 1
```

If this returns 0, the firewall will silently drop all forwarded packets
regardless of iptables rules.

---

## Important Notes

### Lab rebuild required when adding interfaces

CML allocates N9Kv interfaces at VM creation time. If you add new interfaces to
an existing switch (e.g., adding Ethernet1/5 and Ethernet1/6 for the firewall),
you must **destroy and recreate the lab**. Adding interfaces to a running N9Kv
node in CML is not supported. The deployer handles this: it wipes and rebuilds
the CML lab on every run.

### N9Kv interface limits

The N9Kv virtual switch in CML supports up to **64 Ethernet data interfaces**
(Ethernet1/1 through Ethernet1/64) plus the mgmt0 interface. The current
topology uses 6 data interfaces per leaf (2 spine uplinks, 2 host ports, 2
firewall ports), well within the limit.

### NAC VRF-Lite validation

The `cisco.nac_dc_vxlan` Ansible collection includes built-in validation for
VRF-Lite configurations. The validation rule
`502_policy_vrf_lite_cross_reference.py` checks that:

- Every VRF referenced in a `vrf_lites` entry exists in the VRF definitions
- Switch names in `vrf_lites[].switches[].name` match entries in the topology
- Static route next-hops fall within the expected subnet ranges

If NAC validation fails during `ansible-playbook vxlan.yaml`, check the error
output for the specific validation rule that triggered. Common causes:

- VRF name mismatch between `overlay.vrfs` and `service_nodes.interfaces[].vrf`
- Switch name in `connected_to` does not match `switches.nodes[].name` exactly
- Subnet calculation error if the overlay network gateway is not a standard /24
