#!/usr/bin/env bash
# =============================================================================
# EVPN Fabric Deployer - Build and Push Ansible Runner Image
# =============================================================================
#
# Builds the custom Ansible runner Docker image and pushes it to the
# GitLab Container Registry on the automation host.
#
# Usage:
#   ./scripts/build-runner-image.sh [REGISTRY_URL]
#
# Arguments:
#   REGISTRY_URL   Registry host:port (default: from config.yaml)
#
# Environment:
#   REGISTRY_USER        Registry username (default: root)
#   REGISTRY_PASS        Registry password (required for push)
#   GITLAB_PROJECT_PATH  Registry project path (default: from config.yaml)
#
# The script:
#   1. Prepares a build context with Dockerfile + dependencies
#   2. Builds the image with --no-cache
#   3. Logs into the registry and pushes the image
#   4. Prunes dangling images after push
# =============================================================================

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

# Read defaults from config.yaml if available (priority: CLI arg > env var > config.yaml > fallback)
CFG_IP="" CFG_PORT="" CFG_PROJ=""
if [ -f "${PROJECT_ROOT}/config.yaml" ]; then
    _cfg() { python3 -c "import yaml; c=yaml.safe_load(open('${PROJECT_ROOT}/config.yaml')); print($1)" 2>/dev/null || echo ""; }
    CFG_IP=$(_cfg "c['automation_host']['networks']['net0']['ip']")
    CFG_PORT=$(_cfg "c['automation_host']['docker']['registry_port']")
    CFG_PROJ=$(_cfg "c['automation_host']['gitlab']['project_name']")
fi

# Configuration (can be overridden via arguments/env)
REGISTRY_URL="${1:-${CFG_IP:-192.168.1.252}:${CFG_PORT:-5050}}"
REGISTRY_USER="${REGISTRY_USER:-root}"
PROJECT_PATH="${GITLAB_PROJECT_PATH:-root/${CFG_PROJ:-evpn-deployer}}"
IMAGE_NAME="ansible-runner"
IMAGE_TAG="latest"
FULL_IMAGE="${REGISTRY_URL}/${PROJECT_PATH}/${IMAGE_NAME}:${IMAGE_TAG}"

echo "============================================"
echo "Building Ansible Runner Image"
echo "============================================"
echo "  Registry:  ${REGISTRY_URL}"
echo "  Image:     ${FULL_IMAGE}"
echo "  Context:   ${PROJECT_ROOT}"
echo "============================================"

# Create a temporary build context
BUILD_CTX=$(mktemp -d)
trap 'rm -rf "${BUILD_CTX}"' EXIT

echo "Preparing build context in ${BUILD_CTX} ..."

# Copy files needed for the Docker build
cp "${PROJECT_ROOT}/docker/ansible-runner/Dockerfile" "${BUILD_CTX}/Dockerfile"
cp "${PROJECT_ROOT}/requirements.txt" "${BUILD_CTX}/requirements.txt"
cp "${PROJECT_ROOT}/requirements.yaml" "${BUILD_CTX}/requirements.yaml"

mkdir -p "${BUILD_CTX}/scripts"
cp "${PROJECT_ROOT}/scripts/patch_dcnm_bug.py" "${BUILD_CTX}/scripts/patch_dcnm_bug.py"

mkdir -p "${BUILD_CTX}/certs"
if [ -f "${PROJECT_ROOT}/certs/ca.crt" ]; then
    cp "${PROJECT_ROOT}/certs/ca.crt" "${BUILD_CTX}/certs/ca.crt"
else
    echo "WARNING: certs/ca.crt not found. Creating placeholder."
    echo "# placeholder - no CA cert available at build time" > "${BUILD_CTX}/certs/ca.crt"
fi

# Build the image
echo ""
echo "Building Docker image (--no-cache) ..."
docker build --no-cache -t "${FULL_IMAGE}" "${BUILD_CTX}"
echo "Image built: ${FULL_IMAGE}"

# Login and push to registry
if [ -n "${REGISTRY_PASS:-}" ]; then
    echo ""
    echo "Logging into registry ${REGISTRY_URL} ..."
    echo "${REGISTRY_PASS}" | docker login "${REGISTRY_URL}" \
        --username "${REGISTRY_USER}" --password-stdin

    echo "Pushing image to registry ..."
    docker push "${FULL_IMAGE}"
    echo "Image pushed: ${FULL_IMAGE}"

    docker logout "${REGISTRY_URL}" 2>/dev/null || true
else
    echo ""
    echo "WARNING: REGISTRY_PASS not set. Skipping push."
    echo "  To push: REGISTRY_PASS=<password> $0 ${REGISTRY_URL}"
fi

# Prune dangling images
echo ""
echo "Pruning dangling images ..."
docker image prune -f 2>/dev/null || true

echo ""
echo "============================================"
echo "Build complete: ${FULL_IMAGE}"
echo "============================================"
