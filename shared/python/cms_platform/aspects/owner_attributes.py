# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""``OwnerAttributeGrantAspect``: owner attributes reach only reviewed readers (spec 2026-12-17-platform-core-modules,
D12; security review p464 G2 S2 and cycle 2).

``grant_read_vehicle_attributes(include_owner_attributes=True)`` refuses a reader not listed in the contract's
``vehicleAttributes.ownerAttributeReaders``, but a statement written by hand bypasses it. This aspect fails synth on
any IAM statement whose ``dynamodb:Attributes`` condition names a top-level field holding an "about the owner"
attribute (today ``attributes`` and ``inServiceDate``) unless every principal the policy is attached to is a role
built for a listed reader.

"Built for" is decided by construction, never by a string a caller passes: a reader ``<module>/<name>`` is listed in
the contract, and the role must sit under a ``CmsModule`` whose ``module_id`` is ``<module>``, with a construct named
``<name>`` on the path from that module to the role (the role itself included). A policy attached to a user, a group,
an imported role or a role in another stack fails. The shipped reader list is empty, so today every such statement
fails, except on a core role named by its exact construct path in ``core_role_paths``.

Scope: a statement that constrains ``dynamodb:Attributes`` by name. A statement with no projection condition (or only
``Null``) reads whole items; that is a broader grant, owned by each stack's exact-statement tests, not by this aspect.

Wiring (once per app, before synth)::

    from aws_cdk import Aspects
    from cms_platform.aspects import OwnerAttributeGrantAspect
    Aspects.of(app).add(OwnerAttributeGrantAspect(contract))
"""
from __future__ import annotations

import fnmatch

import jsii
from aws_cdk import IAspect, Stack
from aws_cdk import aws_iam as iam
from constructs import IConstruct

from cms_platform.errors import PlatformContextError

_OWNER_PERSONAL = "about-owner"
_ATTRIBUTES_KEY = "dynamodb:attributes"


def owner_fields(contract: dict) -> frozenset:
    """Top-level item fields that hold an "about the owner" attribute."""
    section = contract["vehicleAttributes"]
    fields = set()
    for spec in [*section["attributes"], *section.get("families", [])]:
        if spec.get("personal") == _OWNER_PERSONAL:
            fields.add(spec["stored"]["field"].split(".", 1)[0])
    if not fields:
        raise PlatformContextError("the contract's catalogue has no about-owner attribute; the aspect would check nothing")
    return frozenset(fields)


def _as_list(value) -> list:
    if value is None:
        return []
    return list(value) if isinstance(value, list) else [value]


def _statements(document) -> list:
    if not isinstance(document, dict):
        return []
    return [s for s in _as_list(document.get("Statement")) if isinstance(s, dict)]


def _names_owner_field(statement: dict, owner: frozenset) -> list:
    """Owner fields a statement's ``dynamodb:Attributes`` condition may allow, under any operator. Fails closed: an
    unresolvable value (a token, an intrinsic), a wildcard value that matches an owner field (``*``, ``inService*``),
    and any negated operator (``StringNotEquals``: everything not listed is allowed) all count."""
    found = []
    lowered = {f.lower() for f in owner}
    for operator, operator_block in (statement.get("Condition") or {}).items():
        if not isinstance(operator_block, dict):
            continue
        for key, values in operator_block.items():
            if not isinstance(key, str) or key.lower() != _ATTRIBUTES_KEY:
                continue
            if isinstance(operator, str) and "not" in operator.lower():
                found.append(f"<{operator}>")
                continue
            for value in _as_list(values):
                # Case-folded: StringEqualsIgnoreCase/StringLike-style matches must not slip past (review B c2 W5).
                if not isinstance(value, str):
                    found.append("<unresolved>")
                elif value.lower() in lowered:
                    found.append(value)
                elif any(ch in value for ch in "*?[") and any(fnmatch.fnmatchcase(f, value.lower()) for f in lowered):
                    found.append(value)
    return found


@jsii.implements(IAspect)
class OwnerAttributeGrantAspect:
    """Fail synth on an owner-attribute statement attached to anything but a role built for a listed reader."""

    def __init__(self, contract: dict, *, core_role_paths=()):
        """``core_role_paths``: exact construct paths of core roles that read owner attributes by design (CMS: the
        daily coverage job, spec Design § 10, which counts ``inServiceDate`` and ``ownerType`` coverage and logs
        ambiguous owner values). The path is fixed by core code that builds the role, not by a grant call."""
        self._owner = owner_fields(contract)
        paths = list(core_role_paths)
        if not all(isinstance(p, str) and p and not p.endswith("/") for p in paths):
            raise PlatformContextError("core_role_paths must be construct paths")
        self._core_paths = frozenset(paths)
        readers = contract["vehicleAttributes"].get("ownerAttributeReaders", [])
        if not isinstance(readers, list) or not all(isinstance(r, str) and r.count("/") == 1 for r in readers):
            raise PlatformContextError("vehicleAttributes.ownerAttributeReaders must be a list of '<module>/<name>'")
        self._readers = [tuple(r.split("/", 1)) for r in readers]

    def visit(self, node: IConstruct) -> None:  # noqa: D401 (IAspect)
        if isinstance(node, iam.CfnPolicy):
            self._check(node, node.policy_document, roles=node.roles, others=[node.users, node.groups])
        elif isinstance(node, iam.CfnManagedPolicy):
            self._check(node, node.policy_document, roles=node.roles, others=[node.users, node.groups])
        elif isinstance(node, iam.CfnRolePolicy):
            self._check(node, node.policy_document, roles=[node.role_name], others=[])
        elif isinstance(node, (iam.CfnUserPolicy, iam.CfnGroupPolicy)):
            if any(_names_owner_field(s, self._owner) for s in _statements(Stack.of(node).resolve(node.policy_document))):
                raise PlatformContextError(
                    f"{node.node.path}: a policy naming owner attributes is attached to a user or group")
        elif isinstance(node, iam.CfnRole):
            stack = Stack.of(node)
            for policy in _as_list(stack.resolve(node.policies)):
                if isinstance(policy, dict):
                    # The L1 property resolves with camelCase keys; the template uses PolicyDocument.
                    document = policy.get("policyDocument", policy.get("PolicyDocument"))
                    self._check_document(node, document, [node])

    def _check(self, node, document, *, roles, others) -> None:
        stack = Stack.of(node)
        resolved_doc = stack.resolve(document)
        if not any(_names_owner_field(s, self._owner) for s in _statements(resolved_doc)):
            return
        if any(_as_list(stack.resolve(o)) for o in others):
            raise PlatformContextError(
                f"{node.node.path}: a policy naming owner attributes is attached to a user or group")
        targets = []
        by_id = {stack.get_logical_id(r): r for r in stack.node.find_all() if isinstance(r, iam.CfnRole)}
        for ref in _as_list(stack.resolve(roles)):
            role = by_id.get(ref.get("Ref")) if isinstance(ref, dict) and set(ref) == {"Ref"} else None
            if role is None:
                raise PlatformContextError(
                    f"{node.node.path}: a policy naming owner attributes is attached to {ref!r}, not a role built in "
                    "this stack")
            targets.append(role)
        self._check_document(node, resolved_doc, targets)

    def _check_document(self, node, document, roles) -> None:
        named = sorted({f for s in _statements(Stack.of(node).resolve(document)) for f in _names_owner_field(s, self._owner)})
        if not named:
            return
        if not roles:
            raise PlatformContextError(f"{node.node.path}: a policy naming owner attributes {named} has no role")
        for role in roles:
            if role.node.path in self._core_paths or (role.node.scope is not None
                                                       and role.node.scope.node.path in self._core_paths):
                continue
            if not self._built_for_reader(role):
                raise PlatformContextError(
                    f"{node.node.path}: grants owner attributes {named} to {role.node.path}, which is not built for a "
                    "reader in vehicleAttributes.ownerAttributeReaders (spec D12)")

    def _built_for_reader(self, role) -> bool:
        from cms_platform.module import CmsModule  # noqa: PLC0415 (module imports platform, which imports aws_cdk)

        chain = []
        current = role
        while current is not None:
            chain.append(current)
            current = current.node.scope
        for depth, scope in enumerate(chain):
            if isinstance(scope, CmsModule):
                below = {c.node.id for c in chain[:depth]}
                return any(module == scope.module_id and name in below for module, name in self._readers)
        return False
