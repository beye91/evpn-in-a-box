#!/usr/bin/env python3
"""
Patch for cisco.dcnm collection bug: 'str' object has no attribute 'get'

The obtain_federated_fabric_associations() function in dcnm.py crashes when
the NDFC API returns a plain string error message instead of a dict. This
happens with standalone (non-federated) fabrics on certain NDFC versions.

Location: cisco/dcnm/plugins/module_utils/network/dcnm/dcnm.py
Function: obtain_federated_fabric_associations()

The patch adds an isinstance(message, str) check before calling message.get().

Usage:
    python scripts/patch_dcnm_bug.py

    # Or with a custom collections path:
    python scripts/patch_dcnm_bug.py --collections-path /path/to/collections
"""

import argparse
import os
import re
import sys


def find_dcnm_file(collections_path: str) -> str:
    """Locate the dcnm.py module utils file."""
    candidates = [
        os.path.join(
            collections_path,
            "ansible_collections/cisco/dcnm/plugins/module_utils/network/dcnm/dcnm.py",
        ),
        os.path.expanduser(
            "~/.ansible/collections/ansible_collections/cisco/dcnm/"
            "plugins/module_utils/network/dcnm/dcnm.py"
        ),
    ]

    for path in candidates:
        if os.path.exists(path):
            return path

    print("ERROR: Could not find cisco.dcnm dcnm.py at any expected location:")
    for c in candidates:
        print(f"  - {c}")
    sys.exit(1)


def is_already_patched(content: str) -> bool:
    """Check if the patch has already been applied."""
    return "isinstance(message, str)" in content


def apply_patch(filepath: str) -> bool:
    """Apply the string-message safety patch to dcnm.py.

    Returns True if patched, False if already patched or no match found.
    """
    with open(filepath, "r") as f:
        content = f.read()

    if is_already_patched(content):
        print(f"SKIP: Patch already applied to {filepath}")
        return False

    # The vulnerable pattern: message = ...get('msg') then message.get('DATA')
    # We need to insert an isinstance check between these two lines.
    old_pattern = (
        "            message = federated_fabric_associations.get('msg')\n"
        "            error_msg = message.get('DATA')"
    )
    new_pattern = (
        "            message = federated_fabric_associations.get('msg')\n"
        "            if isinstance(message, str):\n"
        "                # Handle case where msg is a plain string error\n"
        "                # Treat any string error as non-federated (standalone fabric)\n"
        "                return 'A federation manager does not exist'\n"
        "            else:\n"
        "                error_msg = message.get('DATA')"
    )

    if old_pattern not in content:
        print(f"WARNING: Could not find the vulnerable code pattern in {filepath}")
        print("         The file may have a different version or already be patched differently.")
        return False

    patched = content.replace(old_pattern, new_pattern, 1)

    with open(filepath, "w") as f:
        f.write(patched)

    print(f"PATCHED: {filepath}")
    print("         Added isinstance(message, str) check in obtain_federated_fabric_associations()")
    return True


def main():
    parser = argparse.ArgumentParser(description="Patch cisco.dcnm string message bug")
    parser.add_argument(
        "--collections-path",
        default=os.path.expanduser("~/.ansible/collections"),
        help="Path to Ansible collections directory (default: ~/.ansible/collections)",
    )
    args = parser.parse_args()

    filepath = find_dcnm_file(args.collections_path)
    print(f"Found dcnm.py: {filepath}")
    apply_patch(filepath)


if __name__ == "__main__":
    main()
