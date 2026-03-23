# MCP Platform - Architecture & Deployment Guide

## Overview

The MCP Platform provides LLM-powered interaction with the EVPN lab infrastructure
through two MCP (Model Context Protocol) servers connected via LibreChat:

- **Nexus Dashboard MCP**: Query and manage Nexus Dashboard / NDFC via SSE transport
- **CML MCP**: Query and manage Cisco Modeling Labs via Streamable HTTP transport
- **LibreChat**: Chat UI that connects to both MCP servers and LLM providers

All services run on VM 102 (192.168.1.252), the automation host.

## Architecture

```
VM 102 (192.168.1.252) - Ubuntu 24.04, 8GB RAM, Docker 29.2.1
+-----------------------------------------------------------------------+
|                                                                       |
|  ~/nexus-dashboard-mcp/  (self-contained git repo)                   |
|  +---------------------------------------------------------------+   |
|  | PostgreSQL 15         :15432  (credentials + audit)            |   |
|  | cert-init             (one-shot, generates TLS certs)          |   |
|  | MCP Server            (stdio, internal only)                   |   |
|  | Web API (FastAPI)     :8444   HTTPS + SSE at /mcp/sse          |   |
|  | Web UI (Next.js)      :7443   HTTPS management dashboard       |   |
|  +---------------------------------------------------------------+   |
|  Volume: nexus-mcp-certs, postgres_data                              |
|                                                                       |
|  ~/mcp-platform/  (CML MCP + LibreChat stack)                       |
|  +---------------------------------------------------------------+   |
|  | CML MCP              :9000   Streamable HTTP at /mcp           |   |
|  |   -> CML at 192.168.1.251 (auth via X-Authorization header)   |   |
|  |                                                                |   |
|  | LibreChat API         :3080   Chat UI + agent framework        |   |
|  |   -> CML MCP: http://:9000/mcp (Streamable HTTP, native)      |   |
|  |   -> ND MCP:  https://:8444/mcp/sse (SSE, native)             |   |
|  |   -> LLMs: Anthropic, OpenAI (API keys in .env)               |   |
|  |                                                                |   |
|  | MongoDB 7             :27018  LibreChat data store              |   |
|  +---------------------------------------------------------------+   |
|  Volumes: mongodb-data, librechat-uploads, librechat-logs            |
|                                                                       |
+-----------------------------------------------------------------------+

External connections:
  VM 102 -> 192.168.1.250 (Nexus Dashboard, HTTPS)
  VM 102 -> 192.168.1.251 (CML, HTTPS)
  User   -> :3080  (LibreChat UI)
  User   -> :7443  (ND MCP management dashboard)
```

## Port Map

```
+-------+------------------+----------+--------------------------------+
| Port  | Service          | Protocol | Purpose                        |
+-------+------------------+----------+--------------------------------+
|  3080 | LibreChat        | HTTP     | Chat UI (user-facing)          |
|  7443 | ND MCP Web UI    | HTTPS    | Management dashboard           |
|  8444 | ND MCP Web API   | HTTPS    | REST API + SSE (/mcp/sse)      |
|  9000 | CML MCP          | HTTP     | Streamable HTTP (/mcp)         |
| 15432 | PostgreSQL       | TCP      | ND MCP database                |
| 27018 | MongoDB          | TCP      | LibreChat data store           |
+-------+------------------+----------+--------------------------------+
```

## Network Flow

```
+----------+     HTTPS :3080     +------------+
|  Browser |-------------------->| LibreChat  |
+----------+                     +-----+------+
                                       |
                        +--------------+--------------+
                        |                             |
               SSE (HTTPS :8444)          Streamable HTTP (:9000)
                        |                             |
                 +------+------+              +-------+------+
                 | ND MCP API  |              |  CML MCP     |
                 +------+------+              +-------+------+
                        |                             |
               HTTPS :443                    HTTPS :443
                        |                             |
                 +------+------+              +-------+------+
                 | Nexus Dash  |              |     CML      |
                 | 192.168.1.250              | 192.168.1.251|
                 +-------------+              +--------------+
```

## Deployment

### Automated deployment

From the Pi 500 (evpn-deployer repo):

```bash
# Full deployment (both stacks)
./scripts/deploy-mcp-platform.sh

# With LLM API keys
ANTHROPIC_API_KEY=sk-ant-xxx ./scripts/deploy-mcp-platform.sh

# Skip ND MCP (only deploy platform stack)
./scripts/deploy-mcp-platform.sh --skip-nd-mcp

# Skip platform stack (only deploy ND MCP)
./scripts/deploy-mcp-platform.sh --skip-platform

# Health check only
./scripts/deploy-mcp-platform.sh --check-only
```

The script:
1. Reads credentials from config.yaml
2. Generates cryptographic keys (Fernet, JWT, session secrets)
3. Clones/updates the ND MCP repo on VM 102
4. Writes .env files with generated keys and config values
5. Builds ND MCP containers (--no-cache)
6. Pulls and starts the platform stack
7. Runs health checks on all endpoints

### Manual operations on VM 102

```bash
# Check container status
cd ~/nexus-dashboard-mcp && docker compose ps
cd ~/mcp-platform && docker compose ps

# View logs
docker logs nexus-mcp-web-api --tail 50
docker logs cml-mcp --tail 50
docker logs librechat --tail 50

# Restart a specific service
cd ~/mcp-platform && docker compose restart librechat

# Full restart of platform stack
cd ~/mcp-platform && docker compose down && docker compose up -d

# Update CML MCP to latest
cd ~/mcp-platform && docker compose pull cml-mcp && docker compose up -d cml-mcp
```

## Configuration

### LLM API keys

After initial deployment, set your API keys:

```bash
ssh cbeye@192.168.1.252
cd ~/mcp-platform

# Edit .env and set ANTHROPIC_API_KEY and/or OPENAI_API_KEY
nano .env

# Restart LibreChat to pick up changes
docker compose restart librechat
```

### LibreChat first login

1. Browse to http://192.168.1.252:3080
2. Register the first user (becomes admin): admin@evpn-lab.local / CHANGE_ME
3. Select an AI model (Claude or GPT) from the sidebar
4. Create an agent with MCP tools enabled

### MCP server configuration

MCP servers are configured in `~/mcp-platform/librechat.yaml` (version 1.3.4):

```yaml
mcpServers:
  cml:
    type: streamable-http
    url: http://192.168.1.252:9000/mcp
    headers:
      X-Authorization: "Basic ${CML_AUTH_B64}"
      X-CML-URL: "https://192.168.1.251"
    timeout: 30000
```

**Important**: Only the CML MCP (47 tools) is included in the LibreChat config.
The ND MCP (638 tools) is excluded because its tool definitions exceed any current
LLM context window (685 total tools = ~200k+ tokens, more than GPT-4o's 128k limit).
The ND MCP is still accessible via its dashboard at `https://192.168.1.252:7443`.

LibreChat connects natively to Streamable HTTP transport. No MCPO proxy is needed.

### Creating a Network Lab Assistant agent

In LibreChat:
1. Click the agents icon in the sidebar
2. Create new agent named "Network Lab Assistant"
3. Select GPT-4o as the model (128k context, configured via modelSpecs)
4. Enable CML MCP tools
5. Set system prompt:

```
You are a network lab assistant with access to:
- Cisco Modeling Labs (CML) via MCP tools: manage labs, nodes, links, and configurations

When asked about the lab, use the appropriate MCP tools to query real data.
For CML operations: list labs, get lab details, start/stop nodes, check connectivity.
```

## Troubleshooting

### LibreChat can't reach MCP servers

Check that MCP containers are running:
```bash
docker ps | grep -E "cml-mcp|nexus-mcp-web-api"
```

Test MCP endpoints directly:
```bash
# CML MCP (Streamable HTTP)
curl -s http://192.168.1.252:9000/mcp -X POST \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"test","version":"1.0"}},"id":1}'

# ND MCP (SSE)
curl -sk https://192.168.1.252:8444/mcp/sse \
  -H "Accept: text/event-stream" --max-time 3
```

### Self-signed certificate errors

LibreChat has `NODE_TLS_REJECT_UNAUTHORIZED=0` set for the ND MCP's self-signed
cert. If you see TLS errors, verify this is set in the environment.

### VM 102 CPU type (AVX for MongoDB)

MongoDB 5+ requires AVX CPU instructions. VM 102 must use CPU type `host` (passthrough)
in Proxmox, not the default `kvm64`. This was set during initial deployment:

```bash
ssh root@192.168.1.158 "qm set 102 --cpu host"
# Requires VM reboot
```

### Memory pressure

VM 102 has 8GB RAM with GitLab CE using ~5GB. The MCP platform adds ~1.5-2GB.
Monitor with:

```bash
free -h
docker stats --no-stream
```

If memory is tight:
- Reduce GitLab Puma workers: edit `/etc/gitlab/gitlab.rb`, set `puma['worker_processes'] = 2`
- Increase VM RAM: `qm set 102 --memory 16384` on Proxmox (192.168.1.158)

### CML MCP authentication failures

Verify the base64 auth value:
```bash
echo -n "admin:CHANGE_ME" | base64
# Should match CML_AUTH_B64 in .env
```

Check CML MCP logs for auth errors:
```bash
docker logs cml-mcp --tail 50
```

### Rebuilding from scratch

```bash
# ND MCP - full rebuild
cd ~/nexus-dashboard-mcp
docker compose down -v
docker volume rm nexus-mcp-certs 2>/dev/null || true
docker compose build --no-cache
docker compose up -d

# Platform stack - full rebuild
cd ~/mcp-platform
docker compose down -v
docker compose pull
docker compose up -d
```

## Two docker-compose files

The ND MCP and platform stack use separate docker-compose files because:

1. ND MCP is a self-contained git repo with its own Dockerfiles and build contexts.
   Merging would break its repo structure.
2. Independent lifecycles: restart one stack without touching the other.
3. Both use host networking where needed, so cross-compose communication
   works via host ports (localhost or host IP).

## Memory budget

```
+-------------------+--------+
| Service           | ~RAM   |
+-------------------+--------+
| GitLab CE         | 5.0 GB |
| ND MCP (all)      | 0.5 GB |
| CML MCP           | 0.2 GB |
| LibreChat         | 0.4 GB |
| MongoDB           | 0.3 GB |
+-------------------+--------+
| Total             | 6.4 GB |
| Available (8GB)   | 1.6 GB |
| Swap              | 4.0 GB |
+-------------------+--------+
```
