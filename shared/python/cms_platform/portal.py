# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""``CmsPortalModule``: a module's CS portal screens (spec 2026-12-17-platform-core-modules, D7 item 4).

The value is written as the module's ``portal-screens`` registration key through ``CmsModule.register``. The CS
portal builds its runtime config from it at deploy and hides a screen whose required API key is absent.
"""
import json
import re
from dataclasses import dataclass, field

from cms_platform import contract as contract_mod
from cms_platform.errors import PlatformContextError
from cms_platform.module import CmsModule

# A portal route: absolute, lowercase kebab-case segments, ``:param`` segments allowed, no trailing slash.
_PATH = re.compile(r"^(/([a-z0-9]+(-[a-z0-9]+)*|:[a-zA-Z][a-zA-Z0-9]*))+$")
_NAV_SECTION = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")


@dataclass(frozen=True)
class PortalScreen:
    """One screen. ``required_groups``: a user in any of them sees it. ``required_api_keys``: all must be present."""
    path: str
    nav_section: str
    required_groups: tuple[str, ...] = field(default_factory=tuple)
    required_api_keys: tuple[str, ...] = field(default_factory=tuple)

    def as_json(self) -> dict:
        return {"path": self.path, "navSection": self.nav_section,
                "requiredGroups": sorted(self.required_groups), "requiredApiKeys": sorted(self.required_api_keys)}


class CmsPortalModule:
    """The screens one module contributes. Validates them against the platform contract when built."""

    def __init__(self, module: CmsModule, screens):
        if not isinstance(module, CmsModule):
            raise PlatformContextError("CmsPortalModule needs a CmsModule")
        self.module = module
        self.screens = tuple(screens)
        self._check(module.platform.contract)

    def _check(self, contract: dict) -> None:
        if not self.screens:
            raise PlatformContextError("a portal module needs at least one screen")
        groups = contract_mod.groups_usable_by(contract, self.module.module_id)
        keys = {k["name"] for k in contract["keys"]}
        seen = set()
        for screen in self.screens:
            if not isinstance(screen, PortalScreen):
                raise PlatformContextError(f"{screen!r} is not a PortalScreen")
            if not isinstance(screen.path, str) or not _PATH.fullmatch(screen.path):
                raise PlatformContextError(f"screen path {screen.path!r} is not an absolute kebab-case route")
            if screen.path in seen:
                raise PlatformContextError(f"screen path {screen.path!r} is listed twice")
            seen.add(screen.path)
            if not isinstance(screen.nav_section, str) or not _NAV_SECTION.fullmatch(screen.nav_section):
                raise PlatformContextError(f"nav section {screen.nav_section!r} is not one kebab-case segment")
            if isinstance(screen.required_groups, str) or isinstance(screen.required_api_keys, str):
                raise PlatformContextError("required_groups and required_api_keys are sequences, not strings")
            if not screen.required_groups:
                raise PlatformContextError(f"screen {screen.path!r} names no required group")
            unknown_groups = sorted(set(screen.required_groups) - groups)
            if unknown_groups:
                raise PlatformContextError(
                    f"screen {screen.path!r} names groups that are neither core groups nor module "
                    f"{self.module.module_id!r}'s own: {unknown_groups}")
            unknown_keys = sorted(set(screen.required_api_keys) - keys)
            if unknown_keys:
                raise PlatformContextError(f"screen {screen.path!r} names keys not in the contract: {unknown_keys}")

    def value(self) -> str:
        """The ``portal-screens`` value: compact JSON ``{"screens": [...]}`` sorted by path."""
        screens = [s.as_json() for s in sorted(self.screens, key=lambda s: s.path)]
        return json.dumps({"screens": screens}, sort_keys=True, separators=(",", ":"))

    def register(self, *, version: str, owner_repo: str, api_url: str) -> dict:
        """Write the module's four registration keys with this value as ``portal-screens``."""
        return self.module.register(version=version, owner_repo=owner_repo, api_url=api_url,
                                    portal_screens=self.value())
