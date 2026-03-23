#!/usr/bin/env bash
# install-orchestrator.sh - Install EVPN orchestrator systemd units
#
# Usage: sudo ./install-orchestrator.sh
#
# Creates required directories, copies systemd units, and enables services.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
SERVICE_DIR="/etc/systemd/system"
LOG_DIR="/var/log/evpn-orchestrator"
RUN_DIR="/var/run/evpn-orchestrator"

echo "=== EVPN Orchestrator Installer ==="

# Check root
if [[ $EUID -ne 0 ]]; then
    echo "ERROR: This script must be run as root (use sudo)"
    exit 1
fi

# Create directories
echo "Creating directories..."
mkdir -p "$LOG_DIR"
mkdir -p "$RUN_DIR"
chown cbeye:cbeye "$LOG_DIR"
chown cbeye:cbeye "$RUN_DIR"

# Make run dir persistent across reboots via tmpfiles.d
cat > /etc/tmpfiles.d/evpn-orchestrator.conf << 'EOF'
d /var/run/evpn-orchestrator 0755 cbeye cbeye -
EOF

# Copy service files
echo "Installing systemd units..."
cp "$SCRIPT_DIR/evpn-orchestrator.service" "$SERVICE_DIR/"
cp "$SCRIPT_DIR/evpn-orchestrator-update.service" "$SERVICE_DIR/"
cp "$SCRIPT_DIR/evpn-orchestrator-update.timer" "$SERVICE_DIR/"

# Reload systemd
echo "Reloading systemd daemon..."
systemctl daemon-reload

# Enable services
echo "Enabling services..."
systemctl enable evpn-orchestrator.service
systemctl enable evpn-orchestrator-update.timer

# Start the update timer
echo "Starting update timer..."
systemctl start evpn-orchestrator-update.timer

echo ""
echo "=== Installation Complete ==="
echo ""
echo "Installed units:"
echo "  evpn-orchestrator.service        - Startup on boot (oneshot)"
echo "  evpn-orchestrator-update.service - Update task (oneshot)"
echo "  evpn-orchestrator-update.timer   - Weekly update (Sun 03:00)"
echo ""
echo "Useful commands:"
echo "  systemctl status evpn-orchestrator"
echo "  systemctl list-timers evpn-orchestrator-update.timer"
echo "  journalctl -u evpn-orchestrator"
echo "  journalctl -u evpn-orchestrator-update"
echo ""
echo "NOTE: Configure Proxmox VM 102 autostart:"
echo "  ssh root@<proxmox-host> qm set 102 --onboot 1 --startup order=1"
echo "  ssh root@<proxmox-host> qm set 100 --onboot 0"
echo "  ssh root@<proxmox-host> qm set 101 --onboot 0"
