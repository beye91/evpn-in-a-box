"""
EVPN Fabric Deployer - Configuration Loader

Handles YAML config loading, structural validation, and provides
typed helper accessors. Uses a module-level singleton so the file
is read only once per process.

Usage
-----
    from lib.config_loader import get_config, get_leaf_switches, get_spine_switches

    cfg = get_config()                      # uses default path
    cfg = get_config("/custom/path.yaml")   # explicit path (only honoured on first call)
    leaves = get_leaf_switches()
    spine  = get_spine_switches()
    sw     = get_switch_by_name("Leaf-1")
"""

from __future__ import annotations

import logging
import os
from typing import Any, Dict, List, Optional

import yaml

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Public exception
# ---------------------------------------------------------------------------

class ConfigError(Exception):
    """Raised when the configuration file is missing, unreadable, or invalid."""


# ---------------------------------------------------------------------------
# Module-level singleton state
# ---------------------------------------------------------------------------

_config_cache: Optional[Dict[str, Any]] = None
_config_path_used: Optional[str] = None

# Top-level keys that MUST be present in config.yaml
_REQUIRED_TOP_LEVEL_KEYS: List[str] = [
    "proxmox",
    "nexus_dashboard",
    "cml",
    "automation_host",
    "fabric",
    "underlay",
    "switches",
    "hosts",
    "overlay",
]

# Default config path relative to this file's location (project root/config.yaml)
_DEFAULT_CONFIG_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "config.yaml",
)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _load_yaml(path: str) -> Dict[str, Any]:
    """Read and parse a YAML file, raising ConfigError on any failure."""
    if not os.path.isfile(path):
        raise ConfigError(f"Configuration file not found: {path}")

    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
    except yaml.YAMLError as exc:
        raise ConfigError(f"YAML parse error in '{path}': {exc}") from exc
    except OSError as exc:
        raise ConfigError(f"Cannot read configuration file '{path}': {exc}") from exc

    if not isinstance(data, dict):
        raise ConfigError(
            f"Configuration file '{path}' must be a YAML mapping at the top level, "
            f"got {type(data).__name__}."
        )

    return data


def _validate(data: Dict[str, Any], path: str) -> None:
    """
    Validate structural integrity of the parsed config dict.

    Raises ConfigError with a descriptive message on any violation.
    """
    # 1. Required top-level keys
    missing_top = [k for k in _REQUIRED_TOP_LEVEL_KEYS if k not in data]
    if missing_top:
        raise ConfigError(
            f"Configuration '{path}' is missing required top-level keys: "
            f"{missing_top}. All of {_REQUIRED_TOP_LEVEL_KEYS} must be present."
        )

    # 2. switches.nodes must be a list with at least 2 entries
    switches = data["switches"]
    if not isinstance(switches, dict):
        raise ConfigError(
            f"'switches' must be a mapping, got {type(switches).__name__}."
        )

    nodes = switches.get("nodes")
    if not isinstance(nodes, list):
        raise ConfigError(
            "'switches.nodes' must be a YAML sequence (list), "
            f"got {type(nodes).__name__ if nodes is not None else 'None'}."
        )

    if len(nodes) < 2:
        raise ConfigError(
            f"'switches.nodes' must contain at least 2 switch entries, "
            f"found {len(nodes)}."
        )

    # 3. Each switch node must have name, role, mgmt_ip
    required_node_keys = {"name", "role", "mgmt_ip"}
    for idx, node in enumerate(nodes):
        if not isinstance(node, dict):
            raise ConfigError(
                f"switches.nodes[{idx}] must be a mapping, "
                f"got {type(node).__name__}."
            )
        missing_node_keys = required_node_keys - node.keys()
        if missing_node_keys:
            node_id = node.get("name", f"index {idx}")
            raise ConfigError(
                f"Switch node '{node_id}' is missing required fields: "
                f"{sorted(missing_node_keys)}. Each node must have: "
                f"{sorted(required_node_keys)}."
            )
        # role must be a non-empty string
        role = node.get("role")
        if not isinstance(role, str) or not role.strip():
            raise ConfigError(
                f"Switch node '{node.get('name', idx)}' has an invalid 'role' value: "
                f"{role!r}. Expected a non-empty string (e.g. 'spine' or 'leaf')."
            )

    # 4. overlay.vrfs and overlay.networks must exist and be non-empty lists
    overlay = data["overlay"]
    if not isinstance(overlay, dict):
        raise ConfigError(
            f"'overlay' must be a mapping, got {type(overlay).__name__}."
        )

    for overlay_key in ("vrfs", "networks"):
        value = overlay.get(overlay_key)
        if not isinstance(value, list):
            raise ConfigError(
                f"'overlay.{overlay_key}' must be a YAML sequence (list), "
                f"got {type(value).__name__ if value is not None else 'None'}."
            )
        if len(value) == 0:
            raise ConfigError(
                f"'overlay.{overlay_key}' must contain at least one entry."
            )

    # 5. Optional: validate service_nodes if present
    service_nodes = data.get("service_nodes")
    if service_nodes is not None:
        if not isinstance(service_nodes, list):
            raise ConfigError(
                f"'service_nodes' must be a YAML sequence (list), "
                f"got {type(service_nodes).__name__}."
            )

        # Build set of known leaf names for cross-reference
        known_leaves = {
            n["name"] for n in nodes
            if n.get("role", "").lower() == "leaf"
        }

        required_svc_keys = {"name", "type", "connected_to", "interfaces"}
        required_iface_keys = {"name", "leaf_interface", "ip", "vrf"}

        for svc_idx, svc in enumerate(service_nodes):
            if not isinstance(svc, dict):
                raise ConfigError(
                    f"service_nodes[{svc_idx}] must be a mapping, "
                    f"got {type(svc).__name__}."
                )

            missing_svc = required_svc_keys - svc.keys()
            if missing_svc:
                svc_id = svc.get("name", f"index {svc_idx}")
                raise ConfigError(
                    f"Service node '{svc_id}' is missing required fields: "
                    f"{sorted(missing_svc)}. Required: {sorted(required_svc_keys)}."
                )

            # connected_to must reference an existing leaf
            leaf_ref = svc["connected_to"]
            if leaf_ref not in known_leaves:
                raise ConfigError(
                    f"Service node '{svc['name']}' references connected_to='{leaf_ref}' "
                    f"which is not a leaf switch. Known leaves: {sorted(known_leaves)}."
                )

            # interfaces must be a list with at least 2 entries
            ifaces = svc["interfaces"]
            if not isinstance(ifaces, list) or len(ifaces) < 2:
                raise ConfigError(
                    f"Service node '{svc['name']}' must have at least 2 interfaces, "
                    f"got {len(ifaces) if isinstance(ifaces, list) else type(ifaces).__name__}."
                )

            for if_idx, iface in enumerate(ifaces):
                if not isinstance(iface, dict):
                    raise ConfigError(
                        f"service_nodes[{svc_idx}].interfaces[{if_idx}] must be a mapping."
                    )
                missing_if = required_iface_keys - iface.keys()
                if missing_if:
                    raise ConfigError(
                        f"Service node '{svc['name']}' interface '{iface.get('name', if_idx)}' "
                        f"is missing required fields: {sorted(missing_if)}."
                    )

    logger.debug("Configuration validation passed: %d switches, %d VRFs, %d networks.",
                 len(nodes),
                 len(overlay.get("vrfs", [])),
                 len(overlay.get("networks", [])))


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def get_config(config_path: Optional[str] = None) -> Dict[str, Any]:
    """
    Return the parsed and validated configuration dictionary.

    Implements a module-level singleton: the YAML file is read and validated
    exactly once. Subsequent calls return the cached dict regardless of
    ``config_path`` (the path is only honoured on the first call).

    Parameters
    ----------
    config_path:
        Absolute or relative path to ``config.yaml``. When omitted the
        loader looks for ``config.yaml`` in the project root directory
        (one level above this file).

    Returns
    -------
    dict
        Fully validated configuration mapping.

    Raises
    ------
    ConfigError
        If the file cannot be found/read, fails to parse, or is structurally
        invalid.
    """
    global _config_cache, _config_path_used  # noqa: PLW0603

    if _config_cache is not None:
        logger.debug(
            "Returning cached configuration (loaded from '%s').", _config_path_used
        )
        return _config_cache

    resolved_path = os.path.abspath(config_path or _DEFAULT_CONFIG_PATH)
    logger.info("Loading configuration from: %s", resolved_path)

    data = _load_yaml(resolved_path)
    _validate(data, resolved_path)

    _config_cache = data
    _config_path_used = resolved_path
    logger.info(
        "Configuration loaded successfully. "
        "Switches: %d | VRFs: %d | Networks: %d",
        len(data["switches"]["nodes"]),
        len(data["overlay"]["vrfs"]),
        len(data["overlay"]["networks"]),
    )
    return _config_cache


def reset_config_cache() -> None:
    """
    Clear the module-level cache so that the next ``get_config()`` call
    re-reads and re-validates the YAML file.

    Primarily useful in test suites that need to load different configs
    within the same process.
    """
    global _config_cache, _config_path_used  # noqa: PLW0603
    _config_cache = None
    _config_path_used = None
    logger.debug("Configuration cache cleared.")


def get_switch_by_name(name: str) -> Dict[str, Any]:
    """
    Look up a switch node by its ``name`` field.

    Parameters
    ----------
    name:
        The exact switch name as defined under ``switches.nodes[].name``.

    Returns
    -------
    dict
        The switch node mapping (contains at minimum: name, role, mgmt_ip).

    Raises
    ------
    ConfigError
        If no switch with the given name exists in the configuration.
    """
    cfg = get_config()
    nodes = cfg["switches"]["nodes"]

    for node in nodes:
        if node.get("name") == name:
            return node

    available = [n.get("name") for n in nodes]
    raise ConfigError(
        f"Switch '{name}' not found in configuration. "
        f"Available switch names: {available}"
    )


def get_leaf_switches() -> List[Dict[str, Any]]:
    """
    Return all switch nodes whose ``role`` is ``'leaf'`` (case-insensitive).

    Returns
    -------
    list[dict]
        Possibly empty list of leaf switch node mappings.
    """
    cfg = get_config()
    leaves = [
        node
        for node in cfg["switches"]["nodes"]
        if node.get("role", "").lower() == "leaf"
    ]
    logger.debug("Found %d leaf switch(es): %s", len(leaves), [n["name"] for n in leaves])
    return leaves


def get_spine_switches() -> List[Dict[str, Any]]:
    """
    Return all switch nodes whose ``role`` is ``'spine'`` (case-insensitive).

    Returns
    -------
    list[dict]
        Possibly empty list of spine switch node mappings.
    """
    cfg = get_config()
    spines = [
        node
        for node in cfg["switches"]["nodes"]
        if node.get("role", "").lower() == "spine"
    ]
    logger.debug("Found %d spine switch(es): %s", len(spines), [n["name"] for n in spines])
    return spines
