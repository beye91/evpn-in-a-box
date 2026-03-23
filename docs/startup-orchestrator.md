# EVPN Lab Lifecycle Orchestrator

Automated startup, shutdown, backup, and update management for the EVPN
fabric lab running on Proxmox.

## Architecture

The orchestrator runs on VM 102 (automation host) and manages:
- VM 100: Nexus Dashboard (ND)
- VM 101: Cisco Modeling Labs (CML)
- CML lab nodes: switches and hosts
- MCP platform: Docker containers for CML MCP, ND MCP, and LibreChat

```
  PROXMOX HOST (192.168.1.158)
  +----------------------------------------------------------+
  |                                                          |
  |   VM 100 (ND)              VM 101 (CML)                 |
  |   192.168.1.250            192.168.1.251                 |
  |                                                          |
  |   VM 102 (Automation)  <-- orchestrator.py               |
  |   192.168.1.252                                          |
  |     +------------------------------------------------+   |
  |     |  Docker containers                             |   |
  |     |  nexus-mcp-web-api --> ND (192.168.1.250)      |   |
  |     |  cml-mcp           --> CML (192.168.1.251)     |   |
  |     |  librechat (:3080) --> cml-mcp, nexus-mcp      |   |
  |     +------------------------------------------------+   |
  |                                                          |
  +----------------------------------------------------------+
```

## Startup Flow

```
  orchestrator.py startup
         |
         v
  [1] Wait for Proxmox SSH
         |
         v
  [2] qm start 100 (ND)
         |
         v
  [3] GATE: wait_for_https(192.168.1.250)
         |          |
         |     TIMEOUT --> retry/fail
         |
         v
  [4] GATE: wait_for_nd_login(192.168.1.250)
         |          |
         |     ND nginx up but app not ready
         |     --> retry every 15s until login API responds
         |
         v
  [5] qm start 101 (CML)
         |
         v
  [6] GATE: wait_for_https(192.168.1.251)
         |          |
         |     TIMEOUT --> retry/fail
         |
         v
  [7] Check Proxmox resources
         |          |
         |     LOW  --> wait until thresholds met
         |
         v
  [8] Start CML lab + nodes
         |          |
         |     CML API 502? --> retry get_cml_client
         |     every 15s until API backend ready
         |
         +-- sync lab topology
         +-- check lab state
         |     +-- STOPPED/DEFINED_ON_CORE? --> lab.start()
         |     +-- wait 10s for transitions
         |     +-- sync node states
         +-- infrastructure (ext-conn, mgmt-sw)
         +-- spines (Spine-1)
         |     +-- resource check
         |     +-- skip start if already STARTED (transitioning)
         |     +-- wait for BOOTED
         |     +-- settle 30s
         +-- leaves (Leaf-1, Leaf-2)
         |     +-- resource check per node
         |     +-- skip start if already STARTED
         |     +-- wait for BOOTED per node
         |     +-- settle 30s per node
         +-- hosts (Alpine nodes)
         |
         v
  [9] Restart MCP platform containers
         |
         +-- docker restart nexus-mcp-web-api
         +-- docker restart cml-mcp
         +-- docker restart librechat (last)
         +-- wait 15s for LibreChat MCP init
         |
         v
  [10] Write status.json
```

Strict gating: CML does NOT start until ND login API is validated.
Nodes do NOT start until CML API is validated (retries on 502).
MCP containers restart after all nodes are BOOTED so backends are available.

## Shutdown Flow

```
  orchestrator.py shutdown [--backup]
         |
         v
  [1] Connect to Proxmox SSH + CML API
         |
         v
  [2] Stop CML nodes (reverse order)
         |
         +-- hosts (Alpine)
         +-- leaves (Leaf-2, Leaf-1)
         +-- spines (Spine-1)
         +-- infrastructure (mgmt-sw, ext-conn)
         |
         v
  [3] Stop CML lab
         |
         v
  [4] qm shutdown 101 (CML)
         |     +-- fallback: qm stop after timeout
         |
         v
  [5] qm shutdown 100 (ND)
         |     +-- fallback: qm stop after timeout
         |
         v
  [6] --backup flag?
         |
    no --+--> skip
         |
    yes --+--> vzdump 100 (stop mode, to qnap-pbs)
          +--> vzdump 101 (stop mode, to qnap-pbs)
          +--> schedule VM 102 self-backup + shutdown
               (detached on Proxmox)
         |
         v
  [7] --host flag?
         |
    no --+--> done (VM 102 stays up)
         |
    yes --+--> shutdown -h +1 on Proxmox
               (powers off hypervisor + all VMs)
```

## Installation

### Prerequisites

- VM 102 running with SSH access to Proxmox host
- Python 3 with paramiko, virl2_client installed
- SSH key auth configured for Proxmox root

### Install systemd units

```bash
cd /home/cbeye/evpn-deployer
sudo ./scripts/install-orchestrator.sh
```

This creates:
- `/etc/systemd/system/evpn-orchestrator.service` (startup on boot)
- `/etc/systemd/system/evpn-orchestrator-update.service` (update task)
- `/etc/systemd/system/evpn-orchestrator-update.timer` (weekly timer)
- `/var/log/evpn-orchestrator/` (log directory)
- `/var/run/evpn-orchestrator/` (status file directory)

### Configure Proxmox VM autostart

On the Proxmox host, set VM 102 to auto-start and disable auto-start
for VMs 100 and 101 (the orchestrator handles them):

```bash
ssh root@192.168.1.158 "qm set 102 --onboot 1 --startup order=1"
ssh root@192.168.1.158 "qm set 100 --onboot 0"
ssh root@192.168.1.158 "qm set 101 --onboot 0"
```

## Usage

### Startup

```bash
# Full startup (resource-aware, sequential)
python orchestrator.py startup

# Preview what would happen
python orchestrator.py startup --dry-run

# Skip resource threshold checks
python orchestrator.py startup --force

# With debug logging
python orchestrator.py startup -v
```

### Shutdown

```bash
# Graceful shutdown (VM 102 stays up)
python orchestrator.py shutdown

# Shutdown + backup all VMs to PBS
python orchestrator.py shutdown --backup

# Shutdown everything and power off the Proxmox host
python orchestrator.py shutdown --host

# Full shutdown: backup all VMs, then power off host
python orchestrator.py shutdown --backup --host

# Preview shutdown plan
python orchestrator.py shutdown --dry-run
python orchestrator.py shutdown --host --dry-run
```

### Update

```bash
# Backup VM 102 + apt upgrade + reboot if needed
python orchestrator.py update

# Preview update plan
python orchestrator.py update --dry-run
```

### Status

```bash
# Show current orchestrator status
python orchestrator.py status
```

## Configuration

Add the `orchestrator` section to `config.yaml`:

```yaml
orchestrator:
  enabled: true
  log_dir: "/var/log/evpn-orchestrator"
  status_file: "/var/run/evpn-orchestrator/status.json"
  resource_thresholds:
    min_available_memory_gb: 8
    max_cpu_load_ratio: 0.85
    node_settle_seconds: 30
    resource_check_interval: 10
  timeouts:
    proxmox_ssh_timeout: 120
    nd_boot_timeout: 600
    cml_boot_timeout: 300
    node_boot_timeout: 600
    resource_wait_timeout: 300
    vm_shutdown_timeout: 120
    backup_timeout: 3600
  backup:
    storage: "qnap-pbs"
    mode: "snapshot"
    compress: "zstd"
    vms:
      - 100
      - 101
      - 102
  update:
    schedule: "Sun 03:00"
    auto_reboot: true
    backup_before_update: true

mcp_platform:
  restart_containers:
    - "nexus-mcp-web-api"
    - "cml-mcp"
    - "librechat"
```

### Resource Thresholds

| Key | Default | Description |
|-----|---------|-------------|
| min_available_memory_gb | 8 | Minimum free RAM (GB) before starting next node |
| max_cpu_load_ratio | 0.85 | Max CPU load/cores ratio |
| node_settle_seconds | 30 | Wait between N9Kv node starts |
| resource_check_interval | 10 | Seconds between resource polls |

### Timeouts

| Key | Default | Description |
|-----|---------|-------------|
| proxmox_ssh_timeout | 120 | Wait for Proxmox SSH after boot |
| nd_boot_timeout | 600 | Wait for ND HTTPS + login API (10 min) |
| cml_boot_timeout | 300 | Wait for CML HTTPS (5 min) |
| cml_api_timeout | 300 | Wait for CML API backend after HTTPS (5 min) |
| node_boot_timeout | 600 | Wait per node to reach BOOTED |
| resource_wait_timeout | 300 | Max wait for resource thresholds |
| vm_shutdown_timeout | 120 | Graceful shutdown before forced stop |
| backup_timeout | 3600 | Max backup duration per VM |

## Backup

The `--backup` flag triggers vzdump after shutting down VMs.

PBS storage details (configured on Proxmox):
- Storage ID: `qnap-pbs`
- PBS server: `172.25.25.104`
- Datastore: `qnap-backups`

Backup uses `stop` mode since VMs are already shut down (most consistent).

For VM 102 (self), the backup is scheduled as a detached process on
Proxmox that handles vzdump + shutdown independently.

## Weekly Auto-Update

The systemd timer runs every Sunday at 03:00:

```
systemctl list-timers evpn-orchestrator-update.timer
```

Update sequence:
1. Snapshot backup of VM 102 (while running)
2. apt update + apt upgrade
3. Reboot if /var/run/reboot-required exists

## MCP Platform

The MCP platform runs as Docker containers on VM 102. LibreChat, CML MCP,
and ND MCP only connect to their backends at container startup. If ND or
CML is down when the containers start (e.g. after a VM reboot or power
cycle), the MCP servers fail to initialize and LibreChat shows 0 tools.

The orchestrator handles this by restarting the MCP containers as the
final startup step, after all VMs and CML nodes are confirmed up.

Restart order matters:
1. `nexus-mcp-web-api` and `cml-mcp` restart first (reconnect to ND/CML)
2. `librechat` restarts last (discovers MCP tools on init)
3. 15s settle time for LibreChat to complete MCP initialization

The container list defaults to `nexus-mcp-web-api`, `cml-mcp`, `librechat`
and can be overridden via `mcp_platform.restart_containers` in config.yaml.

## Idempotency

All operations are idempotent:
- Startup: if VM already running, skip start, still validate readiness
- Startup: if lab already STARTED, skip lab.start()
- Startup: if node already BOOTED, skip
- Startup: if node already STARTED (transitioning), skip node.start(), wait for BOOTED
- Startup: MCP containers always restart (cheap, ensures clean connections)
- Shutdown: if VM already stopped, skip
- Shutdown: if node already stopped, skip

## Error Handling

- Single node failure: logged, continues with remaining nodes
- VM won't start/stop: logged, written to status.json
- Proxmox unreachable: fatal, exit 1
- CML auth failure: fatal for node phases, VM operations still work
- Lab in STOPPED state: orchestrator calls lab.start() before individual nodes
- MCP container restart failure: logged, non-fatal, startup still completes
- Backup failure: logged, shutdown still proceeds
- Update failure: logged, no reboot if apt fails

## Troubleshooting

```bash
# View startup logs
journalctl -u evpn-orchestrator -f

# View update logs
journalctl -u evpn-orchestrator-update

# Check status file
cat /var/run/evpn-orchestrator/status.json | python3 -m json.tool

# Check orchestrator log
tail -f /var/log/evpn-orchestrator/orchestrator.log

# Manual startup test
python orchestrator.py startup --dry-run -v

# Check timer status
systemctl list-timers --all | grep evpn
```

## Status File

Located at `/var/run/evpn-orchestrator/status.json`:

```json
{
  "phase": "running",
  "action": "startup",
  "started_at": "2026-02-26T10:00:00+00:00",
  "completed_at": "2026-02-26T10:25:00+00:00",
  "components": {
    "proxmox_ssh": {"status": "ready"},
    "vm_100": {"status": "running"},
    "vm_101": {"status": "running"},
    "cml_lab": {"status": "started"},
    "node_Spine-1": {"status": "running"},
    "node_Leaf-1": {"status": "running"},
    "node_Leaf-2": {"status": "running"},
    "mcp_nexus-mcp-web-api": {"status": "running"},
    "mcp_cml-mcp": {"status": "running"},
    "mcp_librechat": {"status": "running"}
  },
  "proxmox_resources": {
    "available_memory_gb": 32.5,
    "total_memory_gb": 94.2,
    "cpu_load_ratio": 0.45
  }
}
```
