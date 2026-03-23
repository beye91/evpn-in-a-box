#!/usr/bin/env bash
# =============================================================================
# EVPN Fabric Deployer - Generate Self-Signed TLS Certificates
# =============================================================================
#
# Generates a self-signed CA and server certificate for GitLab CE and the
# Container Registry on the automation host.
#
# Usage:
#   ./scripts/generate-tls-cert.sh [MGMT_IP] [DATA_IP] [HOSTNAME]
#
# Arguments:
#   MGMT_IP    Management IP (default: from config.yaml automation_host.networks.net0.ip)
#   DATA_IP    Data plane IP (default: from config.yaml automation_host.networks.net1.ip)
#   HOSTNAME   Server hostname (default: from config.yaml automation_host.hostname)
#
# Output (in ./certs/):
#   ca.key       CA private key (4096-bit RSA)
#   ca.crt       CA certificate (10-year validity)
#   server.key   Server private key (4096-bit RSA)
#   server.crt   Server certificate (2-year validity)
#
# The server certificate includes SAN entries:
#   IP:MGMT_IP, IP:DATA_IP, DNS:HOSTNAME
# =============================================================================

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
CERTS_DIR="${PROJECT_ROOT}/certs"

# Read defaults from config.yaml if available (priority: CLI arg > config.yaml > fallback)
CFG_MGMT="" CFG_DATA="" CFG_HOST=""
if [ -f "${PROJECT_ROOT}/config.yaml" ]; then
    _cfg() { python3 -c "import yaml; c=yaml.safe_load(open('${PROJECT_ROOT}/config.yaml')); print($1)" 2>/dev/null || echo ""; }
    CFG_MGMT=$(_cfg "c['automation_host']['networks']['net0']['ip']")
    CFG_DATA=$(_cfg "c['automation_host']['networks']['net1']['ip']")
    CFG_HOST=$(_cfg "c['automation_host']['hostname']")
fi

# Defaults (override via arguments)
MGMT_IP="${1:-${CFG_MGMT:-192.168.1.252}}"
DATA_IP="${2:-${CFG_DATA:-172.16.1.10}}"
HOSTNAME="${3:-${CFG_HOST:-automation}}"
CA_DAYS="${CA_VALIDITY_DAYS:-3650}"
CERT_DAYS="${CERT_VALIDITY_DAYS:-730}"
ORG="${TLS_ORGANIZATION:-EVPN Lab}"

echo "============================================"
echo "Generating TLS Certificates"
echo "============================================"
echo "  Management IP: ${MGMT_IP}"
echo "  Data IP:       ${DATA_IP}"
echo "  Hostname:      ${HOSTNAME}"
echo "  CA validity:   ${CA_DAYS} days"
echo "  Cert validity: ${CERT_DAYS} days"
echo "  Output:        ${CERTS_DIR}/"
echo "============================================"

mkdir -p "${CERTS_DIR}"

# ---------------------------------------------------------------
# Step 1: Generate CA key + certificate
# ---------------------------------------------------------------
if [ -f "${CERTS_DIR}/ca.crt" ] && [ -f "${CERTS_DIR}/ca.key" ]; then
    echo "CA certificate already exists. Reusing."
else
    echo "Generating CA key (4096-bit RSA) ..."
    openssl genrsa -out "${CERTS_DIR}/ca.key" 4096

    echo "Generating CA certificate (${CA_DAYS} days) ..."
    openssl req -new -x509 \
        -key "${CERTS_DIR}/ca.key" \
        -out "${CERTS_DIR}/ca.crt" \
        -days "${CA_DAYS}" \
        -subj "/O=${ORG}/CN=${ORG} CA"

    echo "CA certificate created: ${CERTS_DIR}/ca.crt"
fi

# ---------------------------------------------------------------
# Step 2: Generate server key + CSR with SAN
# ---------------------------------------------------------------
echo "Generating server key (4096-bit RSA) ..."
openssl genrsa -out "${CERTS_DIR}/server.key" 4096

# Create OpenSSL config with SAN extension
OPENSSL_CNF=$(mktemp)
trap 'rm -f "${OPENSSL_CNF}"' EXIT

cat > "${OPENSSL_CNF}" <<EOF
[req]
default_bits = 4096
prompt = no
distinguished_name = dn
req_extensions = v3_req

[dn]
O = ${ORG}
CN = ${HOSTNAME}

[v3_req]
basicConstraints = CA:FALSE
keyUsage = digitalSignature, keyEncipherment
extendedKeyUsage = serverAuth
subjectAltName = @alt_names

[alt_names]
IP.1 = ${MGMT_IP}
IP.2 = ${DATA_IP}
DNS.1 = ${HOSTNAME}

[v3_ca]
basicConstraints = CA:FALSE
keyUsage = digitalSignature, keyEncipherment
extendedKeyUsage = serverAuth
subjectAltName = @alt_names
EOF

echo "Generating CSR with SAN: IP:${MGMT_IP}, IP:${DATA_IP}, DNS:${HOSTNAME} ..."
openssl req -new \
    -key "${CERTS_DIR}/server.key" \
    -out "${CERTS_DIR}/server.csr" \
    -config "${OPENSSL_CNF}"

# ---------------------------------------------------------------
# Step 3: Sign server cert with CA
# ---------------------------------------------------------------
echo "Signing server certificate with CA (${CERT_DAYS} days) ..."
openssl x509 -req \
    -in "${CERTS_DIR}/server.csr" \
    -CA "${CERTS_DIR}/ca.crt" \
    -CAkey "${CERTS_DIR}/ca.key" \
    -CAcreateserial \
    -out "${CERTS_DIR}/server.crt" \
    -days "${CERT_DAYS}" \
    -extfile "${OPENSSL_CNF}" \
    -extensions v3_ca

# Clean up CSR (not needed after signing)
rm -f "${CERTS_DIR}/server.csr" "${CERTS_DIR}/ca.srl"

echo ""
echo "============================================"
echo "Certificates generated:"
echo "  CA cert:     ${CERTS_DIR}/ca.crt"
echo "  CA key:      ${CERTS_DIR}/ca.key"
echo "  Server cert: ${CERTS_DIR}/server.crt"
echo "  Server key:  ${CERTS_DIR}/server.key"
echo "============================================"

# Verify the certificate
echo ""
echo "Certificate details:"
openssl x509 -in "${CERTS_DIR}/server.crt" -noout -text | grep -A 1 "Subject Alternative Name"
