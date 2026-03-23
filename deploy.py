#!/usr/bin/env python3
"""
EVPN Fabric Deployer - Main CLI

Orchestrates the full deployment of a VXLAN/EVPN fabric lab using:
  - Proxmox for VM infrastructure
  - Cisco CML for virtual N9Kv switches
  - Cisco NDFC (via NetAsCode Ansible collection) for fabric management

Workflow
--------
  Phase 0:  Infrastructure prep (Proxmox vmbr1, CML bridge1, automation VM)
  Phase 1:  CML lab deploy + serial collection + NAC YAML generation
  Phase 2:  Ansible NetAsCode fabric deployment (validate -> create -> deploy)

Usage
-----
  python deploy.py --phase 0          # Proxmox + CML bridge + automation VM
  python deploy.py --phase 1          # CML lab + serial collection + NAC YAML
  python deploy.py --phase 2          # Ansible fabric deployment
  python deploy.py --all              # All phases sequentially
  python deploy.py --remove networks  # Remove networks not in YAML from NDFC
  python deploy.py --remove vrfs      # Remove VRFs not in YAML from NDFC
  python deploy.py --remove all       # Remove all undeclared resources from NDFC
  python deploy.py --cleanup          # Stop CML lab, optionally remove fabric

Architecture
------------
  ┌──────────────┐     ┌──────────────┐     ┌──────────────────┐
  │  deploy.py   │────>│  lib/*.py    │────>│  config.yaml     │
  │  (CLI)       │     │  (modules)   │     │  (all variables) │
  └──────┬───────┘     └──────────────┘     └──────────────────┘
         │
         ├── Phase 0: proxmox_prep + cml_bridge + automation_host
         ├── Phase 1: cml_manager + nac_generator
         └── Phase 2: ansible-playbook (vxlan.yaml)
"""

from __future__ import annotations

import argparse
import logging
import os
import subprocess
import sys
import time

# ---------------------------------------------------------------------------
# Project root (where deploy.py lives)
# ---------------------------------------------------------------------------
PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))

# ---------------------------------------------------------------------------
# Logging setup
# ---------------------------------------------------------------------------
LOG_FORMAT = "%(asctime)s [%(levelname)-7s] %(name)s: %(message)s"
LOG_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"


def setup_logging(verbose: bool = False) -> None:
    """Configure root logger with console handler."""
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format=LOG_FORMAT,
        datefmt=LOG_DATE_FORMAT,
        handlers=[logging.StreamHandler(sys.stdout)],
    )
    # Reduce noise from chatty libraries
    logging.getLogger("paramiko").setLevel(logging.WARNING)
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("netmiko").setLevel(logging.WARNING)


logger = logging.getLogger("deploy")


# ---------------------------------------------------------------------------
# Phase implementations
# ---------------------------------------------------------------------------


def run_phase0(config: dict) -> None:
    """Phase 0: Infrastructure preparation.

    1. Create vmbr1 on Proxmox (internal bridge)
    2. Move ND fabric0 NIC to vmbr1
    3. Add CML second NIC on vmbr1
    4. Restart ND VM and wait for recovery
    5. Create CML bridge1 (SSH to CML sysadmin)
    6. Create automation VM 102 (Ubuntu + GitLab CE + Ansible)
    7. Push repo to GitLab on VM 102
    """
    logger.info("=" * 60)
    logger.info("PHASE 0: Infrastructure Preparation")
    logger.info("=" * 60)

    phase_start = time.time()

    # Step 1-4: Proxmox network and VM prep
    logger.info("Step 1/3: Preparing Proxmox infrastructure...")
    from lib.proxmox_prep import prepare_proxmox
    prepare_proxmox(config)

    # Step 5: CML bridge1
    logger.info("Step 2/3: Setting up CML bridge1...")
    from lib.cml_bridge import setup_cml_bridge
    setup_cml_bridge(config)

    # Step 6-7: Automation host
    logger.info("Step 3/3: Setting up automation host (VM 102)...")
    from lib.automation_host import setup_automation_host
    setup_automation_host(config)

    elapsed = time.time() - phase_start
    logger.info("Phase 0 complete in %.0f seconds", elapsed)


def run_phase1(config: dict) -> dict:
    """Phase 1: CML lab deployment and serial number collection.

    1. Clean up any existing lab with the same name
    2. Generate CML topology YAML from config
    3. Import and start lab in CML
    4. Wait for N9Kv switches to boot
    5. SSH to each switch and collect serial numbers
    6. Generate NetAsCode YAML files (host_vars/evpn-lab/*.nac.yaml)
    7. Generate .env file with NDFC credentials

    Returns:
        dict: Collected serial numbers {switch_name: serial_number}
    """
    logger.info("=" * 60)
    logger.info("PHASE 1: CML Lab Deploy + Serial Collection")
    logger.info("=" * 60)

    phase_start = time.time()

    # Step 1-5: CML lab lifecycle + serial collection
    from lib.cml_manager import run_phase1 as cml_phase1
    serial_numbers = cml_phase1(config)

    if not serial_numbers:
        logger.error("No serial numbers collected. Cannot generate NAC files.")
        sys.exit(1)

    expected = len(config["switches"]["nodes"])
    collected = len(serial_numbers)
    if collected < expected:
        logger.warning(
            "Only collected %d/%d serial numbers. "
            "Missing switches will have '<pending>' in topology.nac.yaml",
            collected,
            expected,
        )

    # Step 6-7: Generate NAC YAML files and .env
    logger.info("Generating NetAsCode data model files...")
    from lib.nac_generator import generate_env_file, generate_nac_files

    output_dir = os.path.join(PROJECT_ROOT, "host_vars", "evpn-lab")
    nac_files = generate_nac_files(config, serial_numbers, output_dir)
    for f in nac_files:
        logger.info("  Generated: %s", os.path.relpath(f, PROJECT_ROOT))

    env_path = generate_env_file(config, PROJECT_ROOT)
    logger.info("  Generated: %s", os.path.relpath(env_path, PROJECT_ROOT))

    elapsed = time.time() - phase_start
    logger.info("Phase 1 complete in %.0f seconds", elapsed)
    logger.info("Serial numbers collected:")
    for name, serial in serial_numbers.items():
        logger.info("  %s: %s", name, serial)

    return serial_numbers


def run_phase2(config: dict) -> None:
    """Phase 2: Ansible NetAsCode fabric deployment.

    Runs ansible-playbook with the vxlan.yaml playbook that invokes:
      1. cisco.nac_dc_vxlan.validate - schema + semantic checks
      2. cisco.nac_dc_vxlan.create   - create fabric state in NDFC
      3. cisco.nac_dc_vxlan.deploy   - push config to switches via NDFC
    """
    logger.info("=" * 60)
    logger.info("PHASE 2: Ansible NetAsCode Fabric Deployment")
    logger.info("=" * 60)

    phase_start = time.time()

    # Source .env file and build environment
    env_file = os.path.join(PROJECT_ROOT, ".env")
    if not os.path.exists(env_file):
        logger.error(
            ".env file not found at %s. Run Phase 1 first to generate it.",
            env_file,
        )
        sys.exit(1)

    # Parse .env file into environment variables
    env = os.environ.copy()
    with open(env_file) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#"):
                # Handle "export KEY=VALUE" and "KEY=VALUE"
                if line.startswith("export "):
                    line = line[7:]
                if "=" in line:
                    key, value = line.split("=", 1)
                    env[key.strip()] = value.strip()

    # Verify required env vars
    required_vars = [
        "ND_HOST",
        "ND_DOMAIN",
        "ND_USERNAME",
        "ND_PASSWORD",
        "NDFC_SW_USERNAME",
        "NDFC_SW_PASSWORD",
    ]
    missing = [v for v in required_vars if v not in env]
    if missing:
        logger.error("Missing environment variables: %s", ", ".join(missing))
        sys.exit(1)

    # Verify playbook and inventory exist
    playbook = os.path.join(PROJECT_ROOT, "vxlan.yaml")
    inventory = os.path.join(PROJECT_ROOT, "inventory.yaml")
    for path in [playbook, inventory]:
        if not os.path.exists(path):
            logger.error("Required file not found: %s", path)
            sys.exit(1)

    # Run ansible-playbook
    cmd = [
        "ansible-playbook",
        "-i", inventory,
        playbook,
    ]

    logger.info("Running: %s", " ".join(cmd))
    logger.info("This may take several minutes...")

    result = subprocess.run(
        cmd,
        cwd=PROJECT_ROOT,
        env=env,
        capture_output=False,
    )

    if result.returncode != 0:
        logger.error("Ansible playbook failed with exit code %d", result.returncode)
        sys.exit(result.returncode)

    elapsed = time.time() - phase_start
    logger.info("Phase 2 complete in %.0f seconds", elapsed)
    logger.info("Fabric deployment successful!")
    logger.info(
        "Verify in NDFC UI: https://%s",
        config["nexus_dashboard"]["management_ip"],
    )


def run_remove(config: dict, scope: str) -> None:
    """Remove fabric resources from NDFC using NAC declarative removal.

    NAC remove works by diffing the YAML data model against live NDFC state.
    Resources that are no longer defined in YAML get removed from NDFC.

    Workflow:
      1. Remove/comment out resources from host_vars YAML files
      2. Run this command with the matching scope
      3. The collection removes the diff from NDFC

    Args:
        config: Loaded configuration dict
        scope: What to remove - "networks", "vrfs", or "all"
    """
    logger.info("=" * 60)
    logger.info("REMOVE: Declarative removal of fabric resources (scope: %s)", scope)
    logger.info("=" * 60)

    phase_start = time.time()

    # Source .env file
    env_file = os.path.join(PROJECT_ROOT, ".env")
    if not os.path.exists(env_file):
        logger.error(".env file not found at %s. Run Phase 1 first.", env_file)
        sys.exit(1)

    env = os.environ.copy()
    with open(env_file) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#"):
                if line.startswith("export "):
                    line = line[7:]
                if "=" in line:
                    key, value = line.split("=", 1)
                    env[key.strip()] = value.strip()

    required_vars = ["ND_HOST", "ND_USERNAME", "ND_PASSWORD"]
    missing = [v for v in required_vars if v not in env]
    if missing:
        logger.error("Missing environment variables: %s", ", ".join(missing))
        sys.exit(1)

    playbook = os.path.join(PROJECT_ROOT, "vxlan.yaml")
    inventory = os.path.join(PROJECT_ROOT, "inventory.yaml")

    # Build the delete mode flags based on scope
    delete_flags = {}
    if scope == "networks":
        delete_flags["network_delete_mode"] = "true"
    elif scope == "vrfs":
        delete_flags["vrf_delete_mode"] = "true"
    elif scope == "all":
        delete_flags["network_delete_mode"] = "true"
        delete_flags["vrf_delete_mode"] = "true"
        delete_flags["interface_delete_mode"] = "true"

    cmd = [
        "ansible-playbook",
        "-i", inventory,
        playbook,
        "--tags", "role_remove",
    ]
    for key, value in delete_flags.items():
        cmd.extend(["-e", f"{key}={value}"])

    logger.info("Running: %s", " ".join(cmd))
    logger.warning(
        "This will REMOVE resources from NDFC that are not defined in YAML."
    )

    result = subprocess.run(cmd, cwd=PROJECT_ROOT, env=env, capture_output=False)

    if result.returncode != 0:
        logger.error("Remove playbook failed with exit code %d", result.returncode)
        sys.exit(result.returncode)

    elapsed = time.time() - phase_start
    logger.info("Remove complete in %.0f seconds (scope: %s)", elapsed, scope)



    """Stop and remove the CML lab.

    Optionally, the NDFC fabric can be removed by setting delete mode flags
    in group_vars/ndfc/ndfc.yaml and running the playbook with remove role.
    """
    logger.info("=" * 60)
    logger.info("CLEANUP: Removing CML Lab")
    logger.info("=" * 60)

    from lib.cml_manager import cleanup_existing_lab
    cleanup_existing_lab(config)

    logger.info("CML lab cleaned up.")
    logger.info(
        "To remove the NDFC fabric, set delete mode flags in "
        "group_vars/ndfc/ndfc.yaml and run the remove role."
    )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser."""
    parser = argparse.ArgumentParser(
        prog="deploy.py",
        description="EVPN Fabric Deployer - Automated VXLAN/EVPN lab deployment",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
examples:
  %(prog)s --phase 0          Infrastructure prep (Proxmox, CML bridge, automation VM)
  %(prog)s --phase 1          Deploy CML lab, collect serials, generate NAC YAML
  %(prog)s --phase 2          Run Ansible NetAsCode fabric deployment
  %(prog)s --all              Run all phases sequentially
  %(prog)s --remove networks   Remove undeclared networks from NDFC
  %(prog)s --remove vrfs      Remove undeclared VRFs from NDFC
  %(prog)s --remove all       Remove all undeclared resources from NDFC
  %(prog)s --cleanup          Stop and remove CML lab
  %(prog)s --phase 1 -v       Phase 1 with debug logging
        """,
    )

    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument(
        "--phase",
        type=int,
        choices=[0, 1, 2],
        help="Run a specific phase (0=infra, 1=CML+serials, 2=Ansible)",
    )
    action.add_argument(
        "--all",
        action="store_true",
        help="Run all phases (0 + 1 + 2) sequentially",
    )
    action.add_argument(
        "--remove",
        type=str,
        choices=["networks", "vrfs", "all"],
        help="Remove fabric resources from NDFC (networks, vrfs, or all)",
    )
    action.add_argument(
        "--cleanup",
        action="store_true",
        help="Stop CML lab and clean up",
    )

    parser.add_argument(
        "--config",
        type=str,
        default=os.path.join(PROJECT_ROOT, "config.yaml"),
        help="Path to config.yaml (default: %(default)s)",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable debug logging",
    )

    return parser


def main() -> None:
    """Main entry point."""
    parser = build_parser()
    args = parser.parse_args()

    setup_logging(verbose=args.verbose)

    logger.info("EVPN Fabric Deployer")
    logger.info("Config: %s", args.config)

    # Load configuration
    from lib.config_loader import ConfigError, get_config

    try:
        config = get_config(args.config)
    except ConfigError as e:
        logger.error("Configuration error: %s", e)
        sys.exit(1)
    except FileNotFoundError:
        logger.error("Config file not found: %s", args.config)
        logger.info("Copy config.example.yaml to config.yaml and edit it.")
        sys.exit(1)

    total_start = time.time()

    if args.remove:
        run_remove(config, args.remove)
    elif args.cleanup:
        run_cleanup(config)
    elif args.all:
        logger.info("Running all phases (0 -> 1 -> 2)")
        run_phase0(config)
        run_phase1(config)
        run_phase2(config)
        total_elapsed = time.time() - total_start
        logger.info("=" * 60)
        logger.info(
            "ALL PHASES COMPLETE in %.0f seconds (%.1f minutes)",
            total_elapsed,
            total_elapsed / 60,
        )
        logger.info("=" * 60)
    elif args.phase == 0:
        run_phase0(config)
    elif args.phase == 1:
        run_phase1(config)
    elif args.phase == 2:
        run_phase2(config)


if __name__ == "__main__":
    main()
