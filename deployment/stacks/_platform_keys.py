# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Write the platform runtime contract keys a core stack owns (spec 2026-12-17-platform-core-modules, D7,
Design § 1, Group 3 T1).

Each writer stack calls ``write_platform_keys`` once with every key the contract assigns to it (``interimWriter``
when set, else ``writer``, for keys whose milestone is reached, plus its synth-time core keys). A missing or extra
name refuses synthesis, so a stack can't publish half its keys or a key it doesn't own. Parameters are named
``/platform/<stage>/<name>`` with the contract's SSM type.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from aws_cdk import Aws, Fn, Token
from aws_cdk import aws_ssm as ssm
from constructs import Construct

REACHED_MILESTONES = frozenset({"M1"})
CONTRACT_PATH = Path(__file__).resolve().parents[2] / "shared" / "contract" / "platform-contract.json"
_SEGMENT = re.compile(r"[a-z0-9]+")


class PlatformKeyError(ValueError):
    """A writer stack's key set or a value doesn't match the platform contract."""


def load_contract(path: str | Path | None = None) -> dict:
    target = Path(path) if path else CONTRACT_PATH
    try:
        return json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PlatformKeyError(f"cannot read the platform contract at {target}: {exc}. Fix: run `make init`.") from exc


def keys_for_writer(contract: dict, writer: str, reached=REACHED_MILESTONES) -> dict[str, str]:
    """``{name: SSM type}`` for every key ``writer`` must write at the reached milestones."""
    owned: dict[str, str] = {}
    for key in contract.get("keys", []):
        if key.get("milestone") in reached and (key.get("interimWriter") or key.get("writer")) == writer:
            owned[key["name"]] = key["type"]
    for key in contract.get("synthTimeCoreKeys", []):
        if key.get("writer") == writer:
            owned[key["name"]] = key["type"]
    return owned


def user_pool_arn_for(scope: Construct, stage: str) -> str:
    """The CMS user pool ARN, rebuilt in ``scope``'s own partition, Region and account.

    Reads ``/platform/<stage>/auth/user-pool-arn`` but keeps only its pool-ID part (after ``userpool/``). A value
    planted to name a pool in another account or Region then names a pool that doesn't exist here, so no foreign
    issuer is trusted (it fails closed; security review p464 G3 A cycle 1, Warning remediation 1). This closes only the
    cross-account and cross-Region case: a swap to another pool in the same account and Region is caught by
    ``scripts/platform_contract_live_check.py`` (values vs exports until M6) and the write rule in decisions.md.
    """
    raw = ssm.StringParameter.value_for_string_parameter(scope, f"/platform/{stage}/auth/user-pool-arn")
    return Fn.join("", ["arn:", Aws.PARTITION, ":cognito-idp:", Aws.REGION, ":", Aws.ACCOUNT_ID,
                        ":userpool/", Fn.select(1, Fn.split("/", raw))])


def construct_id(name: str) -> str:
    """``auth/user-pool-id`` -> ``PlatformKeyAuthUserPoolId`` (stable logical-ID stem)."""
    return "PlatformKey" + "".join(part.capitalize() for part in _SEGMENT.findall(name))


def write_platform_keys(scope: Construct, stage: str, writer: str, values: dict,
                        *, contract: dict | None = None, mirror_of: str | None = None) -> dict[str, Construct]:
    """Create one SSM parameter per contract key ``writer`` owns. Returns ``{name: parameter}``.

    ``mirror_of``: write another writer's keys as a mirror in this stack's Region (``ui-analytics`` lives in
    us-east-1; its keys are mirrored into the owner Region by the UI stack when the Regions differ). The mirror must
    still carry that writer's complete key set; logical IDs get a ``Mirror`` stem so they can't collide.
    """
    contract = contract if contract is not None else load_contract()
    if mirror_of is not None:
        if mirror_of == writer:
            raise PlatformKeyError(f"writer {writer!r} can't mirror itself")
        created = _write(scope, stage, mirror_of, values, contract, id_prefix="PlatformKeyMirror",
                         description_writer=f"{mirror_of}, mirrored by {writer}")
        return created
    return _write(scope, stage, writer, values, contract, id_prefix="PlatformKey", description_writer=writer)


def _write(scope, stage, writer, values, contract, *, id_prefix, description_writer):
    if not isinstance(stage, str) or not _SEGMENT.fullmatch(stage.replace("-", "")):
        raise PlatformKeyError(f"stage {stage!r} is not a lowercase kebab segment")
    owned = keys_for_writer(contract, writer)
    if not owned:
        raise PlatformKeyError(f"the platform contract assigns no reached key to writer {writer!r}")
    missing = sorted(set(owned) - set(values))
    extra = sorted(set(values) - set(owned))
    if missing or extra:
        raise PlatformKeyError(f"writer {writer!r}: missing contract keys {missing}, keys it doesn't own {extra}")

    created: dict[str, Construct] = {}
    for name in sorted(owned):
        ssm_type, value = owned[name], values[name]
        parameter_name = f"/platform/{stage}/{name}"
        description = f"Platform contract key {name} (written by {description_writer})"
        logical_id = id_prefix + construct_id(name)[len("PlatformKey"):]
        if ssm_type == "StringList":
            if isinstance(value, list):
                if not value or not all(isinstance(v, str) and v for v in value):
                    raise PlatformKeyError(f"{name}: a StringList needs a non-empty list of non-empty strings")
            elif not (isinstance(value, str) and Token.is_unresolved(value)):
                raise PlatformKeyError(f"{name}: a StringList value must be a list (or a list token)")
            created[name] = ssm.CfnParameter(scope, logical_id, name=parameter_name, type="StringList",
                                             value=value if isinstance(value, str) else ",".join(value),
                                             description=description)
        elif ssm_type == "String":
            if not isinstance(value, str) or (not value and not Token.is_unresolved(value)):
                raise PlatformKeyError(f"{name}: a String value must be a non-empty string")
            created[name] = ssm.CfnParameter(scope, logical_id, name=parameter_name, type="String",
                                             value=value, description=description)
        else:
            raise PlatformKeyError(f"{name}: contract type {ssm_type!r} is not String or StringList")
    return created
