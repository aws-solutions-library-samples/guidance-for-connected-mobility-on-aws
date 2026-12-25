# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""``CmsModule``: the only way a stack writes module-owned SSM keys (spec 2026-12-17-platform-core-modules, D7)."""
from __future__ import annotations

import json

from aws_cdk import RemovalPolicy
from aws_cdk import aws_cognito as cognito
from aws_cdk import aws_ssm as ssm
from constructs import Construct

from cms_platform import contract as contract_mod
from cms_platform.errors import PlatformContextError
from cms_platform.platform import CmsPlatform


def module_parameter_name(platform: CmsPlatform, module_id: str, *segments: str) -> str:
    return "/".join([f"/platform/{platform.stage}/modules/{module_id}", *segments])


def _check_value(value: object, what: str) -> str:
    if not isinstance(value, str) or not value:
        raise PlatformContextError(f"{what} must be a non-empty string")
    return value


class CmsModule(Construct):
    """A module's writer for its own keys under ``/platform/<stage>/modules/<module_id>/``."""

    def __init__(self, scope, id: str, *, platform: CmsPlatform, module_id: str):
        super().__init__(scope, id)
        contract_mod.check_module_id(platform.contract, module_id)
        self.platform = platform
        self.module_id = module_id
        self._groups: dict[str, cognito.CfnUserPoolGroup] = {}

    def put_key(self, area: str, name: str, value: str) -> ssm.StringParameter:
        """Write ``/platform/<stage>/modules/<module_id>/<area>/<name>``. Refuses any other path."""
        contract_mod.check_module_key(self.platform.contract, self.module_id, area, name)
        _check_value(value, f"value of {area}/{name}")
        # Segments are kebab-case, so "--" can't appear inside one and the id is unique per path.
        return ssm.StringParameter(
            self, f"Key-{area}--{name}",
            parameter_name=module_parameter_name(self.platform, self.module_id, area, name),
            string_value=value,
        )

    def add_group(self, name: str, *, description: str | None = None) -> cognito.CfnUserPoolGroup:
        """Create one of this module's own Cognito groups on the platform pool (request R1).

        The contract must list ``name`` as a ``module`` group owned by this module. The pool ID is the runtime key
        ``auth/user-pool-id``. Core's admin user routes can't grant module groups: membership comes from the IdP or
        the operator. The group is retained when its stack is deleted or the group moves, because a replaced group
        loses its members (spec D5). Create each group in one stack only: a second stack adding the same name
        synthesizes but fails at deploy (the group exists).
        """
        contract_mod.check_module_group(self.platform.contract, self.module_id, name)
        if name in self._groups:
            raise PlatformContextError(f"group {name!r} is already added by this module")
        if description is not None:
            _check_value(description, f"description of group {name}")
        group = cognito.CfnUserPoolGroup(
            self, f"Group-{name}",
            user_pool_id=self.platform.key("auth/user-pool-id"),
            group_name=name,
            description=description,
        )
        group.apply_removal_policy(RemovalPolicy.RETAIN)
        self._groups[name] = group
        return group

    def register(self, *, version, owner_repo, api_url, portal_screens) -> dict:
        """Write the four registration keys. ``portal_screens`` may be a string or JSON-serialisable data."""
        if not isinstance(portal_screens, str):
            portal_screens = json.dumps(portal_screens, sort_keys=True, separators=(",", ":"))
        values = {"version": version, "owner-repo": owner_repo, "api-url": api_url, "portal-screens": portal_screens}
        if set(values) != set(self.platform.contract["registrationKeys"]):
            raise PlatformContextError(f"registration keys in the contract are {self.platform.contract['registrationKeys']}")
        return {
            key: ssm.StringParameter(
                self, f"Registration-{key}",
                parameter_name=module_parameter_name(self.platform, self.module_id, key),
                string_value=_check_value(value, key),
            )
            for key, value in values.items()
        }
