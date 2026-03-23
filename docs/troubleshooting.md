# EVPN Fabric Deployer - Troubleshooting Guide

This document covers the most common failure modes encountered during each deployment
phase, along with concrete remediation steps and diagnostic commands.

---

## Phase 0 - Infrastructure Provisioning

### vmbr1 not created on Proxmox

**Symptom:** `deploy.py --phase 0` exits with "vmbr1 not found" or CML switches
cannot reach 172.16.1.250 after Phase 1 bootstrap.

**Cause:** Proxmox does not automatically create bridges defined in
`/etc/network/interfaces`. The bridge must be committed and activated.

**Fix:**

```bash
# SSH into Proxmox host
ssh root@192.168.1.158

# Verify /etc/network/interfaces contains the vmbr1 stanza
grep -A 5 "vmbr1" /etc/network/interfaces

# Expected output:
# auto vmbr1
# iface vmbr1 inet static
#     address 172.16.1.1/24
#     bridge-ports none
#     bridge-stp off
#     bridge-fd 0
#     # No physical port - internal only

# If missing, add it and reload
ifreload -a

# Verify the bridge is up
ip link show vmbr1
bridge link show

# If ifreload fails, try the systemd path
systemctl restart networking
```

**Verify from deploy.py perspective:**
```bash
# deploy.py checks this before proceeding
python3 deploy.py --phase 0 --check-infra
```

---

### ND not reachable on fabric0 (172.16.1.250) after NIC move

**Symptom:** Phase 0 moves ND net2 from vmbr0 to vmbr1 but `ping 172.16.1.250`
fails from Automation VM.

**Cause A:** The ND VM hookscript configures the NIC at boot time. The NIC move
does not take effect until ND is rebooted.

**Cause B:** ND takes 8-12 minutes to fully start after reboot. The fabric0
interface may not have an IP yet even though the VM is running.

**Fix:**

```bash
# On Proxmox - check which bridge net2 is currently on
qm config 100 | grep net2
# Should show: net2: virtio=BC:24:11:0E:A3:EF,bridge=vmbr1

# If it still shows vmbr0, apply the change
qm set 100 -net2 virtio=BC:24:11:0E:A3:EF,bridge=vmbr1

# Reboot ND (takes 8-12 min to be fully operational)
qm reboot 100

# Wait and check from Automation VM (172.16.1.10)
# Poll until reachable - ND can take up to 15 min after reboot
for i in $(seq 1 30); do
  ping -c 1 -W 2 172.16.1.250 &>/dev/null && echo "ND reachable at attempt $i" && break
  echo "Attempt $i: not yet reachable, waiting 30s..."
  sleep 30
done

# Verify NDFC API is responding
curl -k -s -o /dev/null -w "%{http_code}" \
  https://172.16.1.250/appcenter/cisco/ndfc/api/v1/lan-fabric/rest/control/fabrics
# Expected: 401 (needs auth, but server is up)
```

**Cause C:** ND's internal routing does not know how to reach 172.16.1.10 return
traffic. Check that ND has a route for 172.16.1.0/24 on fabric0.

```bash
# Connect to ND console via Proxmox serial console or SSH
ssh admin@192.168.1.250
# Inside ND:
show ip route   # Check for 172.16.1.0/24 via fabric0
```

---

### CML bridge1 not persisting after CML reboot

**Symptom:** After rebooting the CML VM (VM 101), CML's internal bridge1 loses
its vmbr1 attachment and switches cannot reach 172.16.1.250.

**Cause:** This is expected behavior. CML recreates its Linux bridges at startup
based on the loaded lab topology. The Proxmox tap device (the physical end) survives,
but the bridge association inside CML can shift.

**Fix:**

```bash
# On Proxmox - verify the tap is still attached to vmbr1
qm config 101 | grep net1
# Should show: net1: virtio=...,bridge=vmbr1

# If net1 still shows vmbr1 on the Proxmox side, the issue is inside CML.
# SSH into CML
ssh sysadmin@192.168.1.251

# List bridges and check bridge1
sudo brctl show
ip addr show bridge1

# If bridge1 does not have the expected tap:
# Re-run Phase 1 with --skip-import to re-attach without reimporting the lab
python3 deploy.py --phase 1 --skip-import
```

---

### VM 102 installation stuck / serial console unresponsive

**Symptom:** `qm create 102 ...` succeeds but the Ubuntu installer hangs or
the serial console shows no output.

**Cause A:** Wrong ISO path in config.yaml. Proxmox must be able to find the ISO
at `local:iso/ubuntu-24.04.2-live-server-amd64.iso`.

**Fix:**
```bash
# On Proxmox - list available ISOs
pvesm list local | grep iso

# If the ISO is missing, upload it
# From a machine that can reach Proxmox:
scp ubuntu-24.04.2-live-server-amd64.iso root@192.168.1.158:/var/lib/vz/template/iso/

# Check the config.yaml value matches exactly
grep os_iso config.yaml
```

**Cause B:** Serial console not enabled. The Ubuntu autoinstall requires cloud-init
or a serial line for headless install.

**Fix:**
```bash
# Open serial console in Proxmox UI:
# Datacenter -> 192.168.1.158 -> VM 102 -> Console (select xterm.js)

# Or from CLI:
qm terminal 102 --iface serial0
# Press Ctrl+O to exit
```

---

### GitLab not starting on VM 102

**Symptom:** `http://192.168.1.252` returns connection refused. GitLab services
are in a crash loop.

**Cause A:** Not enough memory. GitLab CE needs at minimum 4 GB to start cleanly.
VM 102 is configured with 8 GB which should be sufficient, but verify it was set.

```bash
# On Proxmox
qm config 102 | grep memory
# Should show: memory: 8192

# On VM 102 - check actual free memory
free -h
# GitLab Unicorn/Puma workers need ~300-500 MB each
```

**Cause B:** `gitlab-ctl reconfigure` was not run after install or after a config
change.

```bash
ssh cbeye@192.168.1.252
sudo gitlab-ctl reconfigure
sudo gitlab-ctl status
```

**Cause C:** external_url mismatch. GitLab redirects based on `external_url` in
`/etc/gitlab/gitlab.rb`. If this does not match the IP you are browsing from,
you will get redirect loops.

```bash
grep external_url /etc/gitlab/gitlab.rb
# Should be: external_url 'http://192.168.1.252'

# After editing:
sudo gitlab-ctl reconfigure
sudo gitlab-ctl restart
```

---

## Phase 1 - CML Lab Bring-Up

### CML lab import fails

**Symptom:** `deploy.py --phase 1` exits with a YAML parse error or CML API
returns 400/422.

**Cause A:** YAML syntax error in the generated lab topology.

```bash
# Validate the topology file before importing
python3 -c "import yaml; yaml.safe_load(open('evpn-lab.yaml'))"
# No output = valid YAML

# Check for tab characters (YAML requires spaces)
grep -P "\t" evpn-lab.yaml
```

**Cause B:** N9Kv image not present in CML.

```bash
# List available node definitions in CML
curl -sk -u admin:CHANGE_ME \
  https://192.168.1.251/api/v0/node_definitions | \
  python3 -m json.tool | grep '"id"' | grep -i nexus

# The image nexus9300v-10.4.3.qcow2 must be uploaded to CML before import.
# CML UI: Tools -> Node and Image Definitions -> Upload
```

---

### Switches not booting in CML / staying in BOOTING state

**Symptom:** `cml_lab.get_nodes()` shows nodes stuck in BOOTING for more than
10 minutes.

**Cause A:** CML host (VM 101) does not have enough resources or nested
virtualization is not enabled on Proxmox. N9Kv requires KVM acceleration.

```bash
# On Proxmox - verify nested virt is enabled
cat /sys/module/kvm_intel/parameters/nested
# Must return: 1

# If 0, enable it:
echo "options kvm-intel nested=1" > /etc/modprobe.d/kvm-intel.conf
modprobe -r kvm_intel && modprobe kvm_intel
# Or reboot Proxmox

# Verify CML VM 101 has cpu=host or at least cpu=kvm64
qm config 101 | grep cpu
```

**Cause B:** CML has reached its node license limit.

```bash
# CML UI: Tools -> System Status -> License
# Or via API:
curl -sk -u admin:CHANGE_ME \
  https://192.168.1.251/api/v0/system_information | python3 -m json.tool | grep -i license
```

---

### SSH to switches fails during bootstrap

**Symptom:** Phase 1 bootstrap fails with `paramiko.ssh_exception.NoValidConnectionsError`
or times out waiting for switches.

**Cause A:** Not enough wait time. N9Kv boots slowly, typically 5-8 minutes. The
mgmt0 interface may not be configured until NX-OS finishes its full boot sequence.

```bash
# Check actual node state in CML
python3 - <<'EOF'
from virl2_client import ClientLibrary
cml = ClientLibrary("https://192.168.1.251", "admin", "CHANGE_ME", ssl_verify=False)
lab = cml.find_labs_by_title("evpn-lab")[0]
for node in lab.nodes():
    print(f"{node.label}: {node.state}")
EOF
```

**Cause B:** bridge1 inside CML is not attached to vmbr1. Switches have no path
to 172.16.1.0/24.

```bash
# On CML VM (SSH to sysadmin@192.168.1.251)
sudo brctl show bridge1
# Should show the tap device for Proxmox net1

# If missing, verify Proxmox side
qm config 101 | grep net1   # Should show bridge=vmbr1

# Force CML to reassociate by stopping/starting the lab
python3 - <<'EOF'
from virl2_client import ClientLibrary
cml = ClientLibrary("https://192.168.1.251", "admin", "CHANGE_ME", ssl_verify=False)
lab = cml.find_labs_by_title("evpn-lab")[0]
lab.stop()
import time; time.sleep(30)
lab.start()
EOF
```

**Cause C:** mgmt0 bootstrap config was not applied. Connect via CML serial console.

```bash
# CML UI: Open lab -> click on switch node -> Console tab
# Or use the CML API to open a console session:
curl -sk -u admin:CHANGE_ME \
  https://192.168.1.251/api/v0/labs/<lab-id>/nodes/<node-id>/console_log
```

---

### Serial number parsing fails

**Symptom:** `deploy.py --phase 1` exits with "could not parse serial number
from show version output".

**Cause:** `show version` output format changed between NX-OS versions. The regex
in `lib/cml_manager.py` may need updating for the installed N9Kv image version.

```bash
# Manually SSH to a switch and check the exact output
ssh admin@172.16.1.101
> show version | include Processor Board ID

# N9Kv 10.x output:
#   Processor Board ID FDO12345678
# N9Kv 9.x output:
#   Processor Board ID: FDO12345678

# The serial number field in N9Kv virtual switches is randomized at each boot.
# Verify the serial NDFC recorded matches what the switch reports:
> show version | include Processor
```

---

## Phase 2 - NDFC NetAsCode Deployment

### Ansible validate fails with schema errors

**Symptom:** `ansible-playbook vxlan.yaml --tags role_validate` exits with
"jsonschema.exceptions.ValidationError" or similar schema mismatch.

**Cause:** The `host_vars/evpn-lab/*.yaml` structure does not match the schema
expected by `cisco.nac_dc_vxlan` version 0.6.0.

```bash
# Check collection version installed
ansible-galaxy collection list | grep nac_dc_vxlan

# Run with verbose to see exactly which key failed
ansible-playbook -i inventory.yaml vxlan.yaml --tags role_validate -vvv 2>&1 | \
  grep -A 10 "ValidationError"

# Check the collection's own schema files for reference
find ~/.ansible/collections -path "*/nac_dc_vxlan/plugins/module_utils/schemas*" -name "*.json"
```

Common schema mistakes:

| Error | Fix |
|---|---|
| `vrf_id` is string not int | Change `vrf_id: "150001"` to `vrf_id: 150001` |
| `net_id` out of allowed range | NDFC allows 1-16777214 for L2 VNIs |
| Missing required key `attach` | Each network needs an `attach` list per leaf |
| Wrong key name `access_port` | Collection 0.6.0 uses `port` not `access_port` |

---

### NDFC unreachable from Ansible

**Symptom:** Playbook exits with `connection refused` or `HTTPSConnectionPool`
timeout at the start of `role_validate`.

**Cause A:** `ND_HOST` environment variable not set, or set to the wrong IP.

```bash
# Verify the variable is exported
echo $ND_HOST
# Expected: 172.16.1.250

# From Automation VM, test NDFC API directly
curl -sk -o /dev/null -w "%{http_code}" \
  https://172.16.1.250/appcenter/cisco/ndfc/api/v1/lan-fabric/rest/control/fabrics
# 401 = NDFC is up, credentials not sent yet (correct)
# 000 = Cannot connect

# Test basic reachability
ping -c 4 172.16.1.250
```

**Cause B:** ND is still starting up after a reboot. Wait for all ND services to
be healthy before running Ansible.

```bash
# ND health check
curl -sk https://172.16.1.250/appcenter/cisco/ndfc/api/v1/fm/about | python3 -m json.tool
```

---

### Switch discovery fails in NDFC

**Symptom:** Switches added via NetAsCode appear in NDFC inventory as
"Unreachable" or "Discovery Failed".

**Cause A:** SNMPv3 not configured on the switch. NDFC uses SNMPv3 for initial
discovery.

```bash
# SSH to a switch and verify
ssh admin@172.16.1.101
> show snmp user
# Should show: ndfc    3  md5 priv aes-128
# If missing:
> conf t
> snmp-server user ndfc network-operator auth md5 CHANGE_ME priv aes-128 CHANGE_ME
> end
```

**Cause B:** NDFC cannot reach the switch management IP. NDFC (172.16.1.250) and
switches (172.16.1.101-104) must be on the same subnet or have a routed path.

```bash
# From NDFC, ping the switch (ND internal shell)
ssh admin@192.168.1.250
bash  # Drop to bash shell inside ND container
ping -c 4 172.16.1.101
```

**Cause C:** Wrong serial number in `host_vars/evpn-lab/switches.yaml`. The serial
in the YAML must exactly match what `show version` returns on the physical (virtual)
switch.

```bash
# On the switch:
ssh admin@172.16.1.101
> show version | include Processor Board ID

# Compare with what is in host_vars
grep -A 2 "Spine-1" host_vars/evpn-lab/switches.yaml
```

---

### Deploy times out before config is applied

**Symptom:** Playbook times out with "command timeout" or "persistent connection
command_timeout" errors during `role_deploy`.

**Cause:** NX-OS config push for a full fabric (underlay OSPF, BGP EVPN, multiple
VRFs and networks) takes significant time. The default 120-second timeouts in
`ansible.cfg` may not be enough for first-time fabric bring-up.

**Fix:**
```bash
# Edit ansible.cfg to extend timeouts for the deploy run
# (revert after deployment completes)
cat >> ansible.cfg <<'EOF'
[persistent_connection]
connect_timeout = 300
command_timeout = 300
EOF

# Or pass as extra vars
ansible-playbook -i inventory.yaml vxlan.yaml --tags role_deploy \
  -e "ansible_command_timeout=300"
```

---

## General Diagnostics

### Check CML lab status

```bash
# List all labs and their states
python3 - <<'EOF'
from virl2_client import ClientLibrary
cml = ClientLibrary("https://192.168.1.251", "admin", "CHANGE_ME", ssl_verify=False)
for lab in cml.all_labs():
    print(f"Lab: {lab.title} | State: {lab.state()}")
    for node in lab.nodes():
        print(f"  Node: {node.label:20s} | State: {node.state}")
EOF

# Check a specific lab
python3 - <<'EOF'
from virl2_client import ClientLibrary
cml = ClientLibrary("https://192.168.1.251", "admin", "CHANGE_ME", ssl_verify=False)
lab = cml.find_labs_by_title("evpn-lab")[0]
print(f"Lab state: {lab.state()}")
for node in lab.nodes():
    ifaces = [i.label for i in node.interfaces()]
    print(f"  {node.label}: {node.state} - interfaces: {ifaces}")
EOF
```

---

### Check NDFC fabric state

```bash
# Get auth token first
TOKEN=$(curl -sk -X POST https://172.16.1.250/login \
  -H "Content-Type: application/json" \
  -d '{"userName":"admin","userPasswd":"CHANGE_ME","domain":"local"}' | \
  python3 -c "import sys,json; print(json.load(sys.stdin)['token'])")

# List all fabrics
curl -sk -H "Authorization: Bearer $TOKEN" \
  "https://172.16.1.250/appcenter/cisco/ndfc/api/v1/lan-fabric/rest/control/fabrics" | \
  python3 -m json.tool | grep -E '"fabricName"|"fabricType"|"operStatus"'

# List switches in the fabric
curl -sk -H "Authorization: Bearer $TOKEN" \
  "https://172.16.1.250/appcenter/cisco/ndfc/api/v1/lan-fabric/rest/control/fabrics/evpn-lab/inventory/switchesByFabric" | \
  python3 -m json.tool | grep -E '"hostName"|"ipAddress"|"manageable"|"serialNumber"'
```

---

### Re-run specific phases

```bash
# Re-run only Phase 0 (infrastructure check/create)
python3 deploy.py --phase 0

# Re-run only Phase 1 (CML lab, skip import if lab already exists)
python3 deploy.py --phase 1

# Re-run only Phase 1 switch bootstrap (skip lab import and start)
python3 deploy.py --phase 1 --skip-import --skip-start

# Re-run only Phase 2 (Ansible validate only)
ansible-playbook -i inventory.yaml vxlan.yaml --tags role_validate

# Re-run Phase 2 full deploy
ansible-playbook -i inventory.yaml vxlan.yaml --tags role_create,role_deploy

# Run all phases in sequence
python3 deploy.py --all
```

---

### Useful commands reference

**Proxmox (SSH to 192.168.1.158):**
```bash
qm list                          # List all VMs and status
qm config <vmid>                 # Show VM hardware config
qm start/stop/reboot <vmid>      # VM power control
qm terminal <vmid>               # Serial console access
qm monitor <vmid>                # QEMU monitor
pvesm list local                 # List local storage items
brctl show                       # Show all Linux bridges
ip addr show vmbr1               # Check vmbr1 IP
```

**CML (SSH to 192.168.1.251 as sysadmin):**
```bash
sudo systemctl status cml        # CML service status
sudo journalctl -u cml -f        # CML service logs
sudo brctl show                  # Show CML bridges
cat /var/log/virl2/              # CML application logs
```

**NX-OS (SSH to 172.16.1.10x):**
```bash
show version | include Processor Board ID   # Serial number
show ip interface brief                     # Interface status
show ip ospf neighbor                       # Underlay OSPF
show bgp l2vpn evpn summary                 # EVPN BGP peers
show nve peers                              # VTEP peers
show vxlan interface                        # NVE interface
show vpc                                    # vPC status (if configured)
show fabric multicast                       # Multicast RP info
show nv overlay evpn                        # EVPN overlay state
```

**Ansible (on Automation VM 192.168.1.252):**
```bash
# Test NDFC connectivity
ansible -i inventory.yaml evpn-lab -m ping

# Run playbook with full debug
ansible-playbook -i inventory.yaml vxlan.yaml --tags role_validate -vvv

# List all available tags
ansible-playbook -i inventory.yaml vxlan.yaml --list-tags

# Check collection version
ansible-galaxy collection list | grep -E "nac_dc|dcnm"
```
