# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""``CmsPlatform``: how a stack reads the platform (spec 2026-12-17-platform-core-modules, D7, interfaces.md).

Runtime contract keys are read with ``value_for_string_parameter`` (resolved at deploy). Extension keys and
synth-time core keys are read from the platform-context file that ``make platform-context`` writes, or from
``extension_context=`` in tests.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from aws_cdk import Stack, Token
from aws_cdk import aws_ssm as ssm

from cms_platform import contract as contract_mod
from cms_platform.errors import PlatformContextError

CONTEXT_MAX_AGE_SECONDS = 3600
FUTURE_TOLERANCE_SECONDS = 300
TEST_METADATA_KEY = "cms:platformContext"
TEST_METADATA_VALUE = "test"


def context_file_path(context_dir, stage: str, region: str) -> Path:
    """``<context_dir>/platform-context.<stage>.<region>.json``."""
    return Path(context_dir) / f"platform-context.{stage}.{region}.json"


def _parse_read_at(value: object) -> datetime:
    if not isinstance(value, str) or not value:
        raise PlatformContextError("platform-context file has no readAt")
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        moment = datetime.fromisoformat(text)
    except ValueError as exc:
        raise PlatformContextError(f"platform-context readAt {value!r} is not ISO-8601") from exc
    if moment.tzinfo is None:
        raise PlatformContextError(f"platform-context readAt {value!r} has no time zone")
    return moment


def _check_value(name: str, value: object) -> None:
    if value is None or isinstance(value, str):
        return
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return
    raise PlatformContextError(f"platform-context value for {name!r} is not a string, a string list or null")


class CmsPlatform:
    """The platform as seen from one stack. Build it with ``from_stage``."""

    def __init__(self, scope, stage: str, *, region: str | None, contract: dict,
                 extension_context: dict | None, context_dir: str | Path):
        contract_mod.check_contract_version(contract)
        contract_mod.check_segment(stage, "stage")
        self._scope = scope
        self.stage = stage
        self.region = region
        self.contract = contract
        self._context_dir = Path(context_dir)
        self._key_names = {k["name"] for k in contract["keys"]}
        self._core_names = {k["name"] for k in contract["synthTimeCoreKeys"]}
        self._extensions = {k["name"]: k for k in contract["extensionKeys"]}
        self._extension_names = set(self._extensions)
        for spec in self._extensions.values():
            self._extension_names.update(spec.get("requires", []))
            if spec.get("readyValueEquals"):
                self._extension_names.add(spec["readyValueEquals"])
        self._from_test = extension_context is not None
        self._values: dict | None = None
        if self._from_test:
            for name, value in extension_context.items():
                _check_value(name, value)
            self._values = dict(extension_context)
            Stack.of(scope).add_metadata(TEST_METADATA_KEY, TEST_METADATA_VALUE)

    @classmethod
    def from_stage(cls, scope, stage: str, *, region: str | None = None,
                   extension_context: dict | None = None,
                   context_dir: str | Path = "cdk.out") -> "CmsPlatform":
        """Read the platform for ``stage``. ``extension_context`` (tests and CI only) replaces the context file."""
        if region is None:
            region = Stack.of(scope).region
        return cls(scope, stage, region=region, contract=contract_mod.load_contract(),
                   extension_context=extension_context, context_dir=context_dir)

    # Runtime contract keys

    def parameter_name(self, name: str) -> str:
        return f"/platform/{self.stage}/{name}"

    def key(self, name: str) -> str:
        """Deploy-time token for a runtime contract key. Refuses a name the contract doesn't declare."""
        if name not in self._key_names:
            raise PlatformContextError(f"{name!r} is not a runtime key in the platform contract")
        return ssm.StringParameter.value_for_string_parameter(self._scope, self.parameter_name(name))

    # Synth-time values

    def core_value(self, name: str):
        """A synth-time core key's value. Refuses when absent; never falls back to the contract default."""
        if name not in self._core_names:
            raise PlatformContextError(f"{name!r} is not a synth-time core key in the platform contract")
        value = self._context().get(name)
        if value is None:
            raise PlatformContextError(
                f"synth-time core key {name!r} is absent for stage {self.stage!r}: wrong stage or broken core"
            )
        return value

    def extension(self, name: str) -> str | None:
        """An extension key's value, or ``None`` for "not installed". Ready keys apply the D7 ready rule."""
        if name not in self._extension_names:
            raise PlatformContextError(f"{name!r} is not a declared extension key in the platform contract")
        values = self._context()
        value = values.get(name)
        spec = self._extensions.get(name)
        if value is None or spec is None or spec.get("kind") != "ready":
            return value
        if any(values.get(required) is None for required in spec.get("requires", [])):
            return None
        expected = spec.get("readyValueEquals")
        if expected is not None and values.get(expected) != value:
            return None
        return value

    def _context(self) -> dict:
        if self._values is None:
            self._values = self._read_context_file()
        return self._values

    def _read_context_file(self) -> dict:
        region = self.region
        if not isinstance(region, str) or not region or Token.is_unresolved(region):
            raise PlatformContextError("the stack has no concrete Region; pass region= to from_stage")
        path = context_file_path(self._context_dir, self.stage, region)
        try:
            body = json.loads(path.read_text())
        except FileNotFoundError as exc:
            raise PlatformContextError(f"{path} is missing: run make platform-context") from exc
        except (OSError, ValueError) as exc:
            raise PlatformContextError(f"{path} is unreadable: {exc}") from exc
        if not isinstance(body, dict):
            raise PlatformContextError(f"{path} is not a JSON object")
        if body.get("stage") != self.stage:
            raise PlatformContextError(f"{path} is for stage {body.get('stage')!r}, not {self.stage!r}")
        if body.get("region") != region:
            raise PlatformContextError(f"{path} is for Region {body.get('region')!r}, not {region!r}")
        read_at = _parse_read_at(body.get("readAt"))
        now = datetime.now(timezone.utc)
        if now - read_at > timedelta(seconds=CONTEXT_MAX_AGE_SECONDS):
            raise PlatformContextError(f"{path} was read at {body['readAt']}, over an hour ago: rerun it")
        if read_at - now > timedelta(seconds=FUTURE_TOLERANCE_SECONDS):
            raise PlatformContextError(f"{path} readAt {body['readAt']} is in the future")
        if "contractVersion" in body and contract_mod.contract_major(body["contractVersion"]) != \
                contract_mod.contract_major(self.contract["contractVersion"]):
            raise PlatformContextError(f"{path} was written for contract {body['contractVersion']}")
        keys = body.get("keys")
        if not isinstance(keys, dict):
            raise PlatformContextError(f"{path} has no keys object")
        missing = sorted((self._core_names | self._extension_names) - set(keys))
        if missing:
            raise PlatformContextError(f"{path} does not list declared keys {missing}: rerun make platform-context")
        for name, value in keys.items():
            _check_value(name, value)
        return dict(keys)
