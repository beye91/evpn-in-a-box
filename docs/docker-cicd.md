# Docker-Based CI/CD Pipeline

## Overview

Phase 0c upgrades the automation host from a shell-based GitLab Runner to a
Docker-based pipeline with a custom Ansible runner image stored in GitLab's
Container Registry. This eliminates per-pipeline dependency installation and
adds proper credential management via Ansible Vault.

## Architecture

```
Proxmox Host (192.168.1.158)
+-- VM 102 "automation" (Ubuntu 24.04)
     +-- ens18 -> vmbr0 -> 192.168.1.252/24
     +-- ens19 -> vmbr1 -> 172.16.1.10/24
     +-- GitLab CE         https://192.168.1.252 (self-signed TLS)
     +-- Container Registry https://192.168.1.252:5050 (same TLS cert)
     +-- Docker CE          hosts runner containers
     +-- GitLab Runner      Docker executor (host networking)
     +-- Runner Image       ansible-runner:latest in registry
```

## Pipeline Flow

```
  git push to GitLab
       |
       v
  GitLab CI triggers pipeline
       |
       v
  Docker Runner pulls ansible-runner:latest
  from local Container Registry (192.168.1.252:5050)
       |
       +--- validate stage (automatic)
       |    Runs ansible-playbook --tags role_validate
       |    Container uses host networking -> reaches NDFC at 172.16.1.250
       |
       +--- deploy stage (manual gate)
       |    Human reviews validate diff, clicks Run
       |    Runs ansible-playbook --tags role_create,role_deploy
       |
       +--- remove stage (manual gate, three options)
       |    +--- remove-networks  (network_delete_mode=true)
       |    +--- remove-vrfs      (vrf_delete_mode=true)
       |    +--- remove-all       (all delete modes enabled)
       |    Removes resources no longer defined in YAML from NDFC
       |
       +--- build-image stage (manual, on dependency changes)
            Rebuilds the runner image when requirements change
```

## Runner Image

The custom `ansible-runner:latest` image contains:

| Component | Purpose |
|-----------|---------|
| Python 3.11 | Runtime |
| ansible-core | Playbook engine |
| cisco.nac_dc_vxlan 0.6.0 | NetAsCode collection |
| cisco.dcnm 3.10.0 | NDFC modules |
| ansible.netcommon | Network plugins |
| ansible.utils | Utility modules |
| paramiko, netmiko | SSH libraries |
| pyyaml, requests | Helper libraries |
| dcnm bug patch | Pre-applied |
| openssh-client, git, sshpass | System tools |
| Self-signed CA cert | Registry trust |

This "fat image" approach eliminates the setup stage entirely, saving 2-4
minutes per pipeline run.

### Building the Image

```bash
# From the project root
./scripts/build-runner-image.sh [REGISTRY_URL]

# Or with credentials for push
REGISTRY_PASS="CHANGE_ME" ./scripts/build-runner-image.sh 192.168.1.252:5050
```

The build script:
1. Creates a temporary build context
2. Copies Dockerfile, requirements, patch script, CA cert
3. Runs `docker build --no-cache`
4. Pushes to the local registry
5. Prunes dangling images

## TLS Certificate Chain

```
Self-signed CA (10-year validity)
  |
  +-- Server cert (2-year validity)
       SAN: IP:192.168.1.252, IP:172.16.1.10, DNS:automation

Trusted by:
  +-- Docker daemon (/etc/docker/certs.d/192.168.1.252:5050/ca.crt)
  +-- GitLab Runner (/etc/gitlab-runner/certs/ca.crt)
  +-- System trust store (/usr/local/share/ca-certificates/)
  +-- Runner image (baked in during build)
  +-- git client (GIT_SSL_NO_VERIFY for push)
```

### Generating Certificates

```bash
# Using the helper script
./scripts/generate-tls-cert.sh [MGMT_IP] [DATA_IP] [HOSTNAME]

# Default values from config.yaml
./scripts/generate-tls-cert.sh 192.168.1.252 172.16.1.10 automation
```

Output in `certs/`:
- `ca.key` + `ca.crt` (CA)
- `server.key` + `server.crt` (server, signed by CA)

These files are in .gitignore because they contain private keys.

## Credential Management

```
+-------------------+     +--------------------+     +----------------+
|   config.yaml     | --> | nac_generator.py   | --> | .env           |
| (all credentials) |     | (generates both)   |     | (shell export) |
+-------------------+     +--------------------+     +----------------+
                               |
                               v
                          +--------------------+
                          | vault.yml          |
                          | (ansible-vault     |
                          |  encrypted)        |
                          +--------------------+

Pipeline resolution order:
  1. GitLab CI/CD masked variables (env vars)
  2. Ansible Vault encrypted values (vault.yml fallback)
```

### connection.yaml Resolution

```yaml
# Environment variable takes priority, vault value as fallback
ansible_password: "{{ lookup('env', 'ND_PASSWORD') | default(vault_nd_password, true) }}"
ndfc_switch_password: "{{ lookup('env', 'NDFC_SW_PASSWORD') | default(vault_ndfc_sw_password, true) }}"
```

### Local Development

```bash
# Create vault password file
echo "CHANGE_ME" > .vault_pass
chmod 600 .vault_pass

# Generate .env + vault.yml
python deploy.py --phase 1  # generates both as part of NAC YAML generation

# Run playbook locally (uses .env for creds)
source .env
ansible-playbook -i inventory.yaml vxlan.yaml
```

### CI Pipeline

In CI, credentials come from GitLab protected/masked CI variables:
- `ND_PASSWORD`, `NDFC_SW_PASSWORD` (masked in job logs)
- `ANSIBLE_VAULT_PASSWORD` (for vault decryption if vault.yml is used)

## Docker Executor Configuration

The runner uses Docker executor with these key settings:

| Setting | Value | Reason |
|---------|-------|--------|
| executor | docker | Container isolation |
| default image | ansible-runner:latest | Pre-built with all deps |
| network_mode | host | Direct access to 172.16.1.0/24 |
| pull_policy | if-not-present | Avoid pulling on every job |
| volumes | /etc/gitlab/ssl (read-only) | TLS cert access |

Host networking is essential because the runner containers need direct
L3 access to NDFC at 172.16.1.250 and switches on the 172.16.1.0/24
subnet, which is only reachable from VM 102's ens19 interface.

## Verification

### TLS

```bash
# GitLab HTTPS
curl --cacert certs/ca.crt https://192.168.1.252

# Container Registry
curl --cacert certs/ca.crt https://192.168.1.252:5050/v2/

# Docker pull (no insecure-registries needed)
docker pull 192.168.1.252:5050/root/evpn-deployer/ansible-runner:latest
```

### Pipeline

1. Push a commit to GitLab
2. Verify validate stage runs successfully (no setup stage needed)
3. Review diff output in validate job log
4. Click Run on deploy stage in GitLab UI

## Remove / Deletion

NAC uses declarative removal. Instead of `state: absent`, you remove
resources from the YAML data model and run `role_remove`. The collection
diffs the YAML against live NDFC state and deletes anything no longer defined.

### Delete Mode Flags

Defined in `group_vars/ndfc/ndfc.yaml` (default: all false):

| Flag | What it removes |
|------|----------------|
| `network_delete_mode` | Networks not in YAML |
| `vrf_delete_mode` | VRFs not in YAML |
| `interface_delete_mode` | Interface configs not in YAML |
| `inventory_delete_mode` | Switches not in YAML |

Flags default to false to prevent accidental deletions. The pipeline and
CLI pass them as extra vars at runtime.

### Removal Workflow

```
1. Edit host_vars YAML - remove or comment out the resource
   (e.g. remove Net-Blue from networks.nac.yaml)

2. Choose your method:

   CLI:     python deploy.py --remove networks
   Pipeline: push commit, click "remove-networks" in GitLab UI

3. NAC diffs YAML vs NDFC, removes Net-Blue from switches
```

### CLI Usage

```bash
# Remove networks no longer in YAML
python deploy.py --remove networks

# Remove VRFs no longer in YAML
python deploy.py --remove vrfs

# Remove all undeclared resources (networks + VRFs + interfaces)
python deploy.py --remove all
```

### Pipeline Jobs

The `remove` stage has three manual jobs:

| Job | Flags enabled | Use case |
|-----|---------------|----------|
| `remove-networks` | `network_delete_mode=true` | Remove specific networks |
| `remove-vrfs` | `vrf_delete_mode=true` | Remove specific VRFs |
| `remove-all` | All delete modes | Full cleanup |

All three are manual gates. They appear after every push but won't
run until you click them.

### Order of Operations

When removing both networks and VRFs, order matters:

```
1. Remove networks first  (detach from switches)
2. Remove VRFs second     (can't delete a VRF with active networks)
```

The `remove-all` job handles this internally. If running separately,
trigger `remove-networks` first, wait for it to complete, then
`remove-vrfs`.

## Resource Budget

| Resource | Usage |
|----------|-------|
| Docker daemon | ~300MB RAM |
| Runner image | ~1GB disk |
| Registry storage | ~2GB disk |
| VM 102 total | ~5.5GB RAM used (2.5GB headroom) |
| Docker disk | ~8GB (42GB free) |

## Provisioning Order

```
Phase 0c-1:   create_vm()             Create VM 102 on Proxmox
Phase 0c-2:   wait_for_vm_ready()     Wait for Ubuntu autoinstall
Phase 0c-2b:  generate_tls_certs()    Generate + deploy TLS certs
Phase 0c-3:   install_gitlab()        HTTPS + Container Registry with TLS
Phase 0c-3b:  install_docker()        Docker CE + registry TLS trust
Phase 0c-4:   install_ansible()       Ansible on VM (for local runs)
Phase 0c-4b:  build_runner_image()    Build + push to registry
Phase 0c-5:   setup_gitlab_project()  CI/CD vars + Docker runner registration
Phase 0c-6:   push_repo_to_gitlab()   Push repo via HTTPS
```

All phases are idempotent and can be re-run safely.

## Verified Status (2026-02-26)

Pipeline #4 on GitLab CE at https://192.168.1.252:
- validate stage: PASSED (21s) - schema validation against NDFC
- deploy stage: PASSED (62s) - full fabric configuration pushed
  - ok=250, changed=33, failed=0
  - VRF-Red: DEPLOYED, VRF-Blue: DEPLOYED
  - Net-Red: DEPLOYED, Net-Blue: DEPLOYED

Key fixes applied during live testing:
- ansible-core pinned to >=2.15.0,<2.19.0 (cisco.nac_dc_vxlan 0.6.0 requirement)
- mgmt_ip_address included in VRF/network attach groups (prep plugin workaround)
- sudo bash -c wrapping for piped SSH commands
- GitLab masked variable fallback for special characters
- Branch unprotect/re-protect for git push
