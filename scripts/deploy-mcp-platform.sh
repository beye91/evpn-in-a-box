#!/usr/bin/env bash
# =============================================================================
# EVPN Fabric Deployer - MCP Platform Deployment
# =============================================================================
#
# Deploys the MCP platform on VM 102 (automation host):
#   1. Nexus Dashboard MCP (SSE transport, self-contained repo)
#   2. CML MCP (Streamable HTTP transport)
#   3. LibreChat (chat UI with MCP integration)
#   4. MongoDB (LibreChat data store)
#
# Usage:
#   ./scripts/deploy-mcp-platform.sh [--skip-nd-mcp] [--skip-platform] [--check-only]
#
# Arguments:
#   --skip-nd-mcp     Skip Nexus Dashboard MCP deployment
#   --skip-platform   Skip CML MCP + LibreChat deployment
#   --check-only      Only run health checks, do not deploy
#
# Prerequisites:
#   - SSH key auth to VM 102 (cbeye@192.168.1.252)
#   - config.yaml in project root with ND and CML credentials
#   - Python 3 with yaml, cryptography modules
#   - API keys for LLM providers set in environment:
#       ANTHROPIC_API_KEY, OPENAI_API_KEY (optional)
#
# =============================================================================

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
CONFIG_FILE="${PROJECT_ROOT}/config.yaml"

# Flags
SKIP_ND_MCP=false
SKIP_PLATFORM=false
CHECK_ONLY=false

for arg in "$@"; do
    case "$arg" in
        --skip-nd-mcp)   SKIP_ND_MCP=true ;;
        --skip-platform) SKIP_PLATFORM=true ;;
        --check-only)    CHECK_ONLY=true ;;
        -h|--help)
            head -25 "$0" | tail -20
            exit 0
            ;;
        *)
            echo "ERROR: Unknown argument: $arg"
            exit 1
            ;;
    esac
done

# ---------------------------------------------------------------------------
# Read config.yaml
# ---------------------------------------------------------------------------

if [ ! -f "${CONFIG_FILE}" ]; then
    echo "ERROR: config.yaml not found at ${CONFIG_FILE}"
    exit 1
fi

cfg() {
    python3 -c "
import yaml, sys
with open('${CONFIG_FILE}') as f:
    c = yaml.safe_load(f)
try:
    val = eval('c' + sys.argv[1], {'c': c})
    print(val)
except Exception as e:
    print(f'ERROR: {e}', file=sys.stderr)
    sys.exit(1)
" "$1"
}

# Extract values from config.yaml
VM102_IP=$(cfg "['automation_host']['networks']['net0']['ip']")
VM102_USER=$(cfg "['automation_host']['ssh_user']")
ND_IP=$(cfg "['nexus_dashboard']['management_ip']")
ND_USER=$(cfg "['nexus_dashboard']['username']")
ND_PASS=$(cfg "['nexus_dashboard']['password']")
CML_IP=$(cfg "['cml']['host']")
CML_USER=$(cfg "['cml']['api_user']")
CML_PASS=$(cfg "['cml']['api_password']")

SSH_TARGET="${VM102_USER}@${VM102_IP}"
SSH_CMD="ssh -o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new ${SSH_TARGET}"

echo "============================================"
echo "MCP Platform Deployment"
echo "============================================"
echo "  Target VM:     ${VM102_IP} (${VM102_USER})"
echo "  Nexus Dashboard: ${ND_IP}"
echo "  CML:           ${CML_IP}"
echo "  Skip ND MCP:   ${SKIP_ND_MCP}"
echo "  Skip Platform: ${SKIP_PLATFORM}"
echo "  Check Only:    ${CHECK_ONLY}"
echo "============================================"
echo ""

# ---------------------------------------------------------------------------
# Generate cryptographic keys
# ---------------------------------------------------------------------------

generate_keys() {
    python3 -c "
import secrets
from cryptography.fernet import Fernet

print('ENCRYPTION_KEY=' + Fernet.generate_key().decode())
print('SESSION_SECRET_KEY=' + secrets.token_hex(32))
print('JWT_SECRET=' + secrets.token_hex(32))
print('JWT_REFRESH_SECRET=' + secrets.token_hex(32))
print('CREDS_KEY=' + secrets.token_hex(16))
print('CREDS_IV=' + secrets.token_hex(8))
print('ND_MCP_TOKEN=' + secrets.token_urlsafe(32))
"
}

# Generate CML base64 auth header value
CML_AUTH_B64=$(python3 -c "
import base64
creds = '${CML_USER}:${CML_PASS}'
print(base64.b64encode(creds.encode()).decode())
")

echo "Generated CML auth header (Base64)"

# ---------------------------------------------------------------------------
# Connectivity check
# ---------------------------------------------------------------------------

echo "Checking connectivity to VM 102..."
if ! ${SSH_CMD} "echo ok" >/dev/null 2>&1; then
    echo "ERROR: Cannot SSH to ${SSH_TARGET}"
    exit 1
fi
echo "  VM 102: OK"

echo "Checking connectivity from VM 102 to ND and CML..."
${SSH_CMD} "
    curl -fsk --connect-timeout 5 https://${ND_IP} -o /dev/null && echo '  Nexus Dashboard (${ND_IP}): OK' || echo '  Nexus Dashboard (${ND_IP}): UNREACHABLE'
    curl -fsk --connect-timeout 5 https://${CML_IP} -o /dev/null && echo '  CML (${CML_IP}): OK' || echo '  CML (${CML_IP}): UNREACHABLE'
"
echo ""

if [ "${CHECK_ONLY}" = true ]; then
    echo "--- Health Checks ---"
    echo ""
    ${SSH_CMD} "
        echo 'Nexus Dashboard MCP:'
        curl -fsk --connect-timeout 5 https://localhost:8444/api/health 2>/dev/null && echo '' || echo '  Web API: DOWN'
        curl -fsk --connect-timeout 5 https://localhost:7443 -o /dev/null 2>/dev/null && echo '  Web UI: OK' || echo '  Web UI: DOWN'

        echo ''
        echo 'MCP Platform:'
        curl -fs --connect-timeout 5 http://localhost:9000/mcp -X POST -H 'Content-Type: application/json' -d '{\"jsonrpc\":\"2.0\",\"method\":\"ping\",\"id\":1}' 2>/dev/null && echo '' || echo '  CML MCP (:9000): DOWN'
        curl -fs --connect-timeout 5 http://localhost:3080/api/health 2>/dev/null && echo '' || echo '  LibreChat (:3080): DOWN'

        echo ''
        echo 'Docker containers:'
        docker ps --format 'table {{.Names}}\t{{.Status}}\t{{.Ports}}'

        echo ''
        echo 'Memory usage:'
        free -h | head -2
        echo ''
        docker stats --no-stream --format 'table {{.Name}}\t{{.MemUsage}}\t{{.CPUPerc}}'
    "
    exit 0
fi

# ---------------------------------------------------------------------------
# Phase 0: Clean Docker build cache
# ---------------------------------------------------------------------------

echo "=== Phase 0: Docker cleanup ==="
${SSH_CMD} "
    echo 'Removing unused images...'
    docker image prune -f 2>/dev/null || true
    docker builder prune -f 2>/dev/null || true
    echo 'Docker cleanup complete.'
"
echo ""

# ---------------------------------------------------------------------------
# Phase 1: Deploy Nexus Dashboard MCP
# ---------------------------------------------------------------------------

if [ "${SKIP_ND_MCP}" = false ]; then
    echo "=== Phase 1: Nexus Dashboard MCP ==="

    # Generate keys for ND MCP
    KEYS=$(generate_keys)
    ND_ENCRYPTION_KEY=$(echo "${KEYS}" | grep "^ENCRYPTION_KEY=" | sed 's/^ENCRYPTION_KEY=//')
    ND_SESSION_SECRET=$(echo "${KEYS}" | grep "^SESSION_SECRET_KEY=" | sed 's/^SESSION_SECRET_KEY=//')
    ND_MCP_TOKEN=$(echo "${KEYS}" | grep "^ND_MCP_TOKEN=" | sed 's/^ND_MCP_TOKEN=//')

    ${SSH_CMD} bash -s <<REMOTE_SCRIPT
set -euo pipefail

# Clone or update repo
if [ -d ~/nexus-dashboard-mcp/.git ]; then
    echo "Updating nexus-dashboard-mcp repo..."
    cd ~/nexus-dashboard-mcp
    git pull --ff-only 2>/dev/null || echo "  (no changes or non-ff, continuing with current)"
else
    echo "Cloning nexus-dashboard-mcp repo..."
    cd ~
    rm -rf nexus-dashboard-mcp
    git clone https://github.com/beye91/nexus-dashboard-mcp.git
fi

cd ~/nexus-dashboard-mcp

# Write .env
cat > .env <<'ENVEOF'
# Nexus Dashboard MCP - Generated by deploy-mcp-platform.sh
CERT_SERVER_IP=${VM102_IP}
CERT_DAYS=365
CERT_CN=nexus-dashboard-mcp
CERT_ORG=EVPN Lab

NEXUS_CLUSTER_URL=https://${ND_IP}
NEXUS_USERNAME=${ND_USER}
NEXUS_PASSWORD=${ND_PASS}
NEXUS_VERIFY_SSL=false
EDIT_MODE_ENABLED=false

ENCRYPTION_KEY=${ND_ENCRYPTION_KEY}
SESSION_SECRET_KEY=${ND_SESSION_SECRET}
MCP_API_TOKEN=${ND_MCP_TOKEN}
LOG_LEVEL=INFO
ENVEOF

echo ".env written."

# Remove old cert volume to regenerate with correct IP
docker volume rm nexus-mcp-certs 2>/dev/null || true

# Stop existing containers if running
docker compose down 2>/dev/null || true

# Clean old images from previous builds
OLD_IMAGES=\$(docker images --filter "reference=nexus-dashboard-mcp*" -q 2>/dev/null)
if [ -n "\${OLD_IMAGES}" ]; then
    echo "Removing old ND MCP images..."
    docker rmi \${OLD_IMAGES} 2>/dev/null || true
fi

# Build and start
echo "Building ND MCP containers (--no-cache)..."
docker compose build --no-cache

echo "Starting ND MCP stack..."
docker compose up -d

echo "Waiting for services to start..."
sleep 15

# Health check
echo "Running health checks..."
if curl -fsk https://localhost:8444/api/health >/dev/null 2>&1; then
    echo "  Web API (:8444): OK"
else
    echo "  Web API (:8444): STARTING (may need more time)"
fi

if curl -fsk https://localhost:7443 -o /dev/null 2>&1; then
    echo "  Web UI (:7443): OK"
else
    echo "  Web UI (:7443): STARTING (may need more time)"
fi

# Prune dangling images
docker image prune -f 2>/dev/null || true
echo "ND MCP deployment complete."
REMOTE_SCRIPT

    echo ""
fi

# ---------------------------------------------------------------------------
# Phase 2: Deploy MCP Platform (CML MCP + LibreChat + MongoDB)
# ---------------------------------------------------------------------------

if [ "${SKIP_PLATFORM}" = false ]; then
    echo "=== Phase 2: MCP Platform Stack ==="

    # Generate keys for LibreChat
    KEYS=$(generate_keys)
    LC_JWT_SECRET=$(echo "${KEYS}" | grep "^JWT_SECRET=" | sed 's/^JWT_SECRET=//')
    LC_JWT_REFRESH=$(echo "${KEYS}" | grep "^JWT_REFRESH_SECRET=" | sed 's/^JWT_REFRESH_SECRET=//')
    LC_CREDS_KEY=$(echo "${KEYS}" | grep "^CREDS_KEY=" | sed 's/^CREDS_KEY=//')
    LC_CREDS_IV=$(echo "${KEYS}" | grep "^CREDS_IV=" | sed 's/^CREDS_IV=//')

    # Get API keys from environment (optional)
    ANTHROPIC_KEY="${ANTHROPIC_API_KEY:-}"
    OPENAI_KEY="${OPENAI_API_KEY:-}"

    # Get ND MCP token (from Phase 1 or existing deployment)
    if [ -z "${ND_MCP_TOKEN:-}" ]; then
        ND_MCP_TOKEN=$(${SSH_CMD} "grep MCP_API_TOKEN ~/nexus-dashboard-mcp/.env 2>/dev/null | cut -d= -f2" || true)
    fi
    if [ -z "${ND_MCP_TOKEN:-}" ]; then
        echo "WARNING: ND_MCP_TOKEN not available. ND MCP SSE will require manual token setup."
        ND_MCP_TOKEN=""
    fi

    ${SSH_CMD} bash -s <<REMOTE_SCRIPT
set -euo pipefail

mkdir -p ~/mcp-platform
cd ~/mcp-platform

# Stop existing stack if running
docker compose down 2>/dev/null || true

# --- Write .env ---
cat > .env <<'ENVEOF'
# MCP Platform - Generated by deploy-mcp-platform.sh

# CML MCP Server
CML_URL=https://${CML_IP}
CML_MCP_TRANSPORT=http
CML_MCP_BIND=0.0.0.0
CML_MCP_PORT=9000
CML_VERIFY_SSL=false
CML_ALLOWED_URLS=["https://${CML_IP}"]
DEBUG=false

# CML Auth (Base64 encoded user:pass for X-Authorization header)
CML_AUTH_B64=${CML_AUTH_B64}

# LibreChat
DOMAIN_CLIENT=http://${VM102_IP}:3080
DOMAIN_SERVER=http://${VM102_IP}:3080
ALLOW_REGISTRATION=true
ALLOW_SOCIAL_LOGIN=false

# LibreChat Security
JWT_SECRET=${LC_JWT_SECRET}
JWT_REFRESH_SECRET=${LC_JWT_REFRESH}
CREDS_KEY=${LC_CREDS_KEY}
CREDS_IV=${LC_CREDS_IV}

# LLM API Keys (set these to enable AI providers)
ANTHROPIC_API_KEY=${ANTHROPIC_KEY}
OPENAI_API_KEY=${OPENAI_KEY}

# ND MCP API Token (for SSE endpoint auth)
ND_MCP_TOKEN=${ND_MCP_TOKEN}

# Host
HOST_IP=${VM102_IP}
ENVEOF

echo ".env written."

# --- Write librechat.yaml ---
# Note: ND MCP (638 tools) is excluded from chat config because it
# overflows LLM context windows. CML MCP (47 tools) works fine.
# ND MCP is still accessible via its dashboard at :7443.
cat > librechat.yaml <<'YAMLEOF'
version: 1.3.4

registration:
  socialLogins: []
  allowedDomains: []

rateLimits:
  fileUploads:
    ipMax: 100
    ipWindowInMinutes: 60
    userMax: 50
    userWindowInMinutes: 60
  conversationsImport:
    ipMax: 100
    ipWindowInMinutes: 60
    userMax: 50
    userWindowInMinutes: 60

mcpSettings:
  allowedDomains:
    - "${VM102_IP}:9000"
    - "${VM102_IP}:8444"
    - "${VM102_IP}"

mcpServers:
  cml:
    type: streamable-http
    url: http://${VM102_IP}:9000/mcp
    headers:
      X-Authorization: "Basic \${CML_AUTH_B64}"
      X-CML-URL: "https://${CML_IP}"
    timeout: 30000

endpoints:
  agents:
    recursionLimit: 25
    maxRecursionLimit: 50
    capabilities:
      - "tools"
      - "actions"
      - "web_search"

  openAI:
    models:
      default:
        - "gpt-4o"
        - "gpt-4o-mini"
      fetch: true
    titleConvo: true

modelSpecs:
  enforce: false
  prioritize: true
  list:
    - name: "gpt-4o-agent"
      label: "GPT-4o (128k context)"
      default: true
      description: "GPT-4o with full context window for MCP tools"
      iconURL: "openAI"
      showIconInHeader: true
      showIconInMenu: true
      preset:
        endpoint: "agents"
        model: "gpt-4o"
        maxContextTokens: 128000
        max_tokens: 4096
        temperature: 0.7
        modelLabel: "GPT-4o Agent"

    - name: "gpt-4o-mini-agent"
      label: "GPT-4o Mini"
      description: "Faster variant for simple tasks"
      iconURL: "openAI"
      showIconInMenu: true
      preset:
        endpoint: "agents"
        model: "gpt-4o-mini"
        maxContextTokens: 128000
        max_tokens: 4096
        temperature: 0.5
        modelLabel: "GPT-4o Mini Agent"
YAMLEOF

echo "librechat.yaml written."

# --- Write docker-compose.yml ---
cat > docker-compose.yml <<'COMPEOF'
# MCP Platform Stack - CML MCP + LibreChat + MongoDB
# Generated by deploy-mcp-platform.sh

services:
  cml-mcp:
    image: xorrkaz/cml-mcp:latest
    container_name: cml-mcp
    pull_policy: always
    network_mode: host
    environment:
      CML_URL: \${CML_URL}
      CML_MCP_TRANSPORT: \${CML_MCP_TRANSPORT:-http}
      CML_MCP_BIND: \${CML_MCP_BIND:-0.0.0.0}
      CML_MCP_PORT: \${CML_MCP_PORT:-9000}
      CML_VERIFY_SSL: \${CML_VERIFY_SSL:-false}
      CML_ALLOWED_URLS: \${CML_ALLOWED_URLS}
      DEBUG: \${DEBUG:-false}
    healthcheck:
      test: ["CMD-SHELL", "curl -fs http://localhost:9000/mcp -X POST -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' -d '{\"jsonrpc\":\"2.0\",\"method\":\"ping\",\"id\":1}' -o /dev/null || exit 1"]
      interval: 30s
      timeout: 10s
      retries: 5
      start_period: 20s
    restart: unless-stopped

  mongodb:
    image: mongo:7
    container_name: mcp-mongodb
    volumes:
      - mongodb-data:/data/db
    ports:
      - "27018:27017"
    healthcheck:
      test: ["CMD", "mongosh", "--eval", "db.adminCommand('ping')"]
      interval: 10s
      timeout: 5s
      retries: 5
    restart: unless-stopped

  librechat:
    image: ghcr.io/danny-avila/librechat:latest
    container_name: librechat
    pull_policy: always
    depends_on:
      mongodb:
        condition: service_healthy
    ports:
      - "3080:3080"
    environment:
      HOST: "0.0.0.0"
      PORT: "3080"
      MONGO_URI: "mongodb://mongodb:27017/LibreChat"
      DOMAIN_CLIENT: \${DOMAIN_CLIENT}
      DOMAIN_SERVER: \${DOMAIN_SERVER}
      ALLOW_REGISTRATION: \${ALLOW_REGISTRATION:-true}
      ALLOW_SOCIAL_LOGIN: \${ALLOW_SOCIAL_LOGIN:-false}
      ANTHROPIC_API_KEY: \${ANTHROPIC_API_KEY:-}
      OPENAI_API_KEY: \${OPENAI_API_KEY:-}
      JWT_SECRET: \${JWT_SECRET}
      JWT_REFRESH_SECRET: \${JWT_REFRESH_SECRET}
      CREDS_KEY: \${CREDS_KEY}
      CREDS_IV: \${CREDS_IV}
      CML_AUTH_B64: \${CML_AUTH_B64}
      ND_MCP_TOKEN: \${ND_MCP_TOKEN}
      NODE_TLS_REJECT_UNAUTHORIZED: "0"
    volumes:
      - ./librechat.yaml:/app/librechat.yaml:ro
      - librechat-uploads:/app/client/public/uploads
      - librechat-logs:/app/api/logs
    restart: unless-stopped

volumes:
  mongodb-data:
    driver: local
  librechat-uploads:
    driver: local
  librechat-logs:
    driver: local
COMPEOF

echo "docker-compose.yml written."

# --- Pull images and start ---
echo ""
echo "Pulling images..."
docker compose pull

echo "Starting MCP platform stack..."
docker compose up -d

echo "Waiting for services to start..."
sleep 20

# Health checks
echo ""
echo "Running health checks..."

# CML MCP check
if curl -fs http://localhost:9000/mcp -X POST \
    -H "Content-Type: application/json" \
    -d '{"jsonrpc":"2.0","method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"test","version":"1.0"}},"id":1}' \
    >/dev/null 2>&1; then
    echo "  CML MCP (:9000): OK"
else
    echo "  CML MCP (:9000): STARTING (may need more time)"
fi

# LibreChat check
if curl -fs http://localhost:3080/api/health >/dev/null 2>&1; then
    echo "  LibreChat (:3080): OK"
else
    echo "  LibreChat (:3080): STARTING (may need more time)"
fi

# MongoDB check
if docker exec mcp-mongodb mongosh --eval "db.adminCommand('ping')" >/dev/null 2>&1; then
    echo "  MongoDB (:27018): OK"
else
    echo "  MongoDB (:27018): STARTING"
fi

# Prune dangling images
docker image prune -f 2>/dev/null || true
echo ""
echo "MCP platform deployment complete."
REMOTE_SCRIPT

    echo ""
fi

# ---------------------------------------------------------------------------
# Final status
# ---------------------------------------------------------------------------

echo "============================================"
echo "Deployment Summary"
echo "============================================"
echo ""
echo "Services:"
echo "  LibreChat UI:        http://${VM102_IP}:3080"
echo "  ND MCP Dashboard:    https://${VM102_IP}:7443"
echo "  ND MCP API + SSE:    https://${VM102_IP}:8444"
echo "  CML MCP (HTTP):      http://${VM102_IP}:9000"
echo ""
echo "Next steps:"
echo "  1. Browse http://${VM102_IP}:3080 and register your admin account"
echo "  2. Set ANTHROPIC_API_KEY and/or OPENAI_API_KEY in ~/mcp-platform/.env"
echo "     then: ssh ${SSH_TARGET} 'cd ~/mcp-platform && docker compose restart librechat'"
echo "  3. Create a 'Network Lab Assistant' agent in LibreChat with MCP tools"
echo ""
echo "Health check:  $0 --check-only"
echo "============================================"
