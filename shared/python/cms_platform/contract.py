# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Loading and checking ``contract/platform-contract.json`` (spec 2026-12-17-platform-core-modules, interfaces.md)."""
from __future__ import annotations

import json
import re
from pathlib import Path

from cms_platform.errors import PlatformContextError

SUPPORTED_CONTRACT_MAJOR = 1
CONTRACT_PATH = Path(__file__).resolve().parents[2] / "contract" / "platform-contract.json"

# One lowercase kebab-case path segment (D7 item 5).
SEGMENT = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")


def load_contract(path: str | Path | None = None) -> dict:
    """Return the parsed shared contract. Raises ``PlatformContextError`` if it can't be read."""
    path = Path(path) if path is not None else CONTRACT_PATH
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise PlatformContextError(f"cannot read platform contract {path}: {exc}") from exc


def contract_major(version: object) -> int:
    """Major number of a ``MAJOR.MINOR.PATCH`` version string. Raises ``PlatformContextError`` on anything else."""
    if not isinstance(version, str) or not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise PlatformContextError(f"contract version {version!r} is not MAJOR.MINOR.PATCH")
    return int(version.split(".")[0])


def check_contract_version(contract: dict) -> None:
    """Refuse a contract whose major version this package does not support."""
    major = contract_major(contract.get("contractVersion"))
    if major != SUPPORTED_CONTRACT_MAJOR:
        raise PlatformContextError(
            f"platform contract {contract.get('contractVersion')} has major {major}; "
            f"this cms_platform supports major {SUPPORTED_CONTRACT_MAJOR}"
        )


def check_segment(value: object, what: str) -> str:
    """Return ``value`` if it is one lowercase kebab-case segment, else raise ``PlatformContextError``."""
    if not isinstance(value, str) or not SEGMENT.fullmatch(value):
        raise PlatformContextError(f"{what} {value!r} is not one lowercase kebab-case segment")
    return value


def check_module_key(contract: dict, module_id: str, area: str, name: str) -> None:
    """Validate a module-owned key ``modules/<module_id>/<area>/<name>`` against D7 item 5."""
    check_module_id(contract, module_id)
    check_segment(area, "area")
    check_segment(name, "name")
    if area in contract["registrationKeys"]:
        raise PlatformContextError(f"area {area!r} is a registration key name; pick another area")


CORE_GROUP_KINDS = ("cdk", "external")


def groups_usable_by(contract: dict, module_id: str) -> set[str]:
    """Group names a module may name on its screens: every core group plus the module's own ``module`` groups."""
    check_module_id(contract, module_id)
    usable = set()
    for group in contract["groups"]:
        if group.get("kind") in CORE_GROUP_KINDS:
            usable.add(group["name"])
        elif group.get("kind") == "module" and group.get("module") == module_id:
            usable.add(group["name"])
    return usable


def check_module_group(contract: dict, module_id: str, name: object) -> str:
    """Return ``name`` if the contract lists it as a ``module`` group owned by ``module_id`` (request R1).

    Refuses a core group (core creates those), another module's group and a name the contract doesn't list.
    """
    check_module_id(contract, module_id)
    check_segment(name, "group name")
    matches = [g for g in contract["groups"] if g.get("name") == name]
    if len(matches) != 1:
        raise PlatformContextError(f"group {name!r} is not in the contract's group registry exactly once")
    group = matches[0]
    if group.get("kind") != "module":
        raise PlatformContextError(f"group {name!r} is a core group ({group.get('kind')}); a module can't create it")
    owner = group.get("module")
    if owner not in contract.get("modules", {}):
        raise PlatformContextError(f"group {name!r} names module {owner!r}, which is not in the contract")
    if owner != module_id:
        raise PlatformContextError(f"group {name!r} belongs to module {owner!r}, not {module_id!r}")
    return name


def check_module_id(contract: dict, module_id: str) -> None:
    modules = contract.get("modules", {})
    if module_id not in modules:
        raise PlatformContextError(f"module {module_id!r} is not in the contract's modules {sorted(modules)}")
    if modules[module_id].get("prefix") != f"modules/{module_id}/":
        raise PlatformContextError(f"contract prefix for module {module_id!r} is not modules/{module_id}/")
