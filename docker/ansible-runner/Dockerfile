# EVPN Fabric Deployer - Ansible Runner Image
# ==============================================
# Fat runner image with all dependencies pre-installed.
# Eliminates the setup stage entirely (saves 2-4 min per pipeline run).
#
# Build:
#   docker build --no-cache -t ansible-runner:latest .
#
# Contents:
#   - Python 3.11 + ansible-core
#   - cisco.nac_dc_vxlan, cisco.dcnm, ansible.netcommon, ansible.utils
#   - pip deps: paramiko, pyyaml, netmiko, requests, virl2-client
#   - dcnm bug patch pre-applied
#   - openssh-client, git, sshpass
#   - Self-signed CA cert for registry trust

# ---------------------------------------------------------------
# Stage 1: Builder - install all pip packages and Galaxy collections
# ---------------------------------------------------------------
FROM python:3.11-slim AS builder

RUN apt-get update -qq && \
    apt-get install -y --no-install-recommends \
        git \
        openssh-client \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /build

# Install pip dependencies
COPY requirements.txt /build/requirements.txt
RUN pip install --no-cache-dir --prefix=/install \
    -r requirements.txt \
    "ansible-core>=2.15.0,<2.19.0"

# Install Galaxy collections
COPY requirements.yaml /build/requirements.yaml
RUN pip install --no-cache-dir "ansible-core>=2.15.0,<2.19.0" && \
    ansible-galaxy collection install \
        -r requirements.yaml \
        --force \
        -p /install/share/ansible/collections

# Apply the cisco.dcnm bug patch
COPY scripts/patch_dcnm_bug.py /build/patch_dcnm_bug.py
RUN python /build/patch_dcnm_bug.py \
    --collections-path /install/share/ansible/collections

# ---------------------------------------------------------------
# Stage 2: Runtime - slim image with only what we need
# ---------------------------------------------------------------
FROM python:3.11-slim

LABEL maintainer="christopher@beye-networks.de"
LABEL description="EVPN Fabric Deployer Ansible Runner"

RUN apt-get update -qq && \
    apt-get install -y --no-install-recommends \
        openssh-client \
        git \
        sshpass \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Copy installed pip packages from builder
COPY --from=builder /install /usr/local

# Copy installed Galaxy collections from builder
COPY --from=builder /install/share/ansible/collections /usr/share/ansible/collections

# Install CA cert for self-signed registry trust (if provided)
COPY certs/ca.crt /usr/local/share/ca-certificates/evpn-lab-ca.crt
RUN update-ca-certificates

# Ansible environment configuration
ENV ANSIBLE_FORCE_COLOR=true \
    ANSIBLE_HOST_KEY_CHECKING=False \
    ANSIBLE_CONFIG=./ansible.cfg \
    ANSIBLE_COLLECTIONS_PATH=/usr/share/ansible/collections \
    PYTHONUNBUFFERED=1

WORKDIR /builds

# Smoke test: verify ansible and collections are available
RUN ansible --version && \
    ansible-galaxy collection list --collections-path /usr/share/ansible/collections
