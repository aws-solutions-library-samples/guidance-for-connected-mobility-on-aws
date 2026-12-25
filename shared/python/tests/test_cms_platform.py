# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""``cms_platform`` rules not covered by the CMS tests (spec 2026-12-17-platform-core-modules, D7, interfaces.md).

The CMS tests ``deployment/tests/test_platform_extension.py`` and ``test_module_keys.py`` cover the ready rule,
missing/stale/wrong-stage/wrong-Region files, ``put_key`` path refusals and the ``grant_put_key`` statement shape.
"""
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from aws_cdk import App, Environment, Stack
from aws_cdk import aws_lambda as lambda_
from aws_cdk.assertions import Template

import cms_platform
from cms_platform import contract as contract_mod
from cms_platform import platform as platform_mod

STAGE = "test"
ACCOUNT = "123456789012"
REGION = "us-west-2"
READY = "modules/sdv/segments/ready"
TABLES = ("modules/sdv/segments/assignments-table", "modules/sdv/segments/segments-table",
          "modules/sdv/segments/audit-table")
CORE = {"mqtt/topic-schemes": "cms", "signal-extension-branch": "CMS"}
PACKAGE = Path(cms_platform.__file__).resolve().parent


def _stack():
    return Stack(App(), "CmsPlatformTest", env=Environment(account=ACCOUNT, region=REGION))


def _keys(**overrides):
    keys = {READY: None, **{t: None for t in TABLES}, **CORE}
    keys.update(overrides)
    return keys


def _write(context_dir: Path, body: dict | str) -> Path:
    path = cms_platform.context_file_path(context_dir, STAGE, REGION)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body if isinstance(body, str) else json.dumps(body))
    return path


def _body(**overrides):
    body = {"stage": STAGE, "region": REGION, "contractVersion": "1.1.0",
            "readAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "keys": _keys()}
    body.update(overrides)
    return body


def _from_file(context_dir):
    return cms_platform.CmsPlatform.from_stage(_stack(), STAGE, region=REGION, context_dir=context_dir)


def _test_platform(stack, **context):
    return cms_platform.CmsPlatform.from_stage(stack, STAGE, region=REGION, extension_context=_keys(**context))


def _function(stack, id="Fn"):
    return lambda_.Function(stack, id, runtime=lambda_.Runtime.PYTHON_3_12, handler="index.handler",
                            code=lambda_.Code.from_inline("def handler(event, context):\n    return None\n"))


# Contract version


def test_load_contract_returns_the_shared_contract():
    contract = cms_platform.load_contract()
    assert contract_mod.contract_major(contract["contractVersion"]) == cms_platform.SUPPORTED_CONTRACT_MAJOR


@pytest.mark.parametrize("version", ["2.0.0", "0.9.0", "1", "", None])
def test_from_stage_refuses_unsupported_contract_major(monkeypatch, version):
    contract = cms_platform.load_contract()
    contract["contractVersion"] = version
    monkeypatch.setattr(contract_mod, "load_contract", lambda path=None: contract)
    with pytest.raises(cms_platform.PlatformContextError):
        cms_platform.CmsPlatform.from_stage(_stack(), STAGE, region=REGION, extension_context=_keys())


def test_from_stage_accepts_a_minor_bump(monkeypatch):
    contract = cms_platform.load_contract()
    contract["contractVersion"] = "1.7.3"
    monkeypatch.setattr(contract_mod, "load_contract", lambda path=None: contract)
    cms_platform.CmsPlatform.from_stage(_stack(), STAGE, region=REGION, extension_context=_keys())


@pytest.mark.parametrize("stage", ["", "Test", "a/b", "../x"])
def test_from_stage_refuses_a_bad_stage(stage):
    with pytest.raises(cms_platform.PlatformContextError):
        cms_platform.CmsPlatform.from_stage(_stack(), stage, region=REGION, extension_context=_keys())


# key(): contract keys only, read at deploy


def test_key_reads_the_contract_parameter_at_deploy():
    stack = _stack()
    platform = _test_platform(stack)
    assert platform.parameter_name("auth/user-pool-id") == f"/platform/{STAGE}/auth/user-pool-id"
    token = platform.key("auth/user-pool-id")
    assert isinstance(token, str)
    params = Template.from_stack(stack).to_json().get("Parameters", {})
    defaults = {p.get("Default"): p.get("Type") for p in params.values()}
    assert defaults.get(f"/platform/{STAGE}/auth/user-pool-id") == "AWS::SSM::Parameter::Value<String>", defaults


@pytest.mark.parametrize("name", ["auth/not-declared", "mqtt/topic-schemes", READY, "", "../auth/domain"])
def test_key_refuses_a_name_outside_the_contract_keys(name):
    platform = _test_platform(_stack())
    with pytest.raises(cms_platform.PlatformContextError):
        platform.key(name)


# extension() and core_value(): declared names only


@pytest.mark.parametrize("name", ["auth/user-pool-id", "modules/sdv/segments/other", "signal-extension-branch"])
def test_extension_refuses_an_undeclared_name(name):
    platform = _test_platform(_stack())
    with pytest.raises(cms_platform.PlatformContextError):
        platform.extension(name)


def test_extension_accepts_a_requires_key():
    platform = _test_platform(_stack(), **{TABLES[1]: "cms-test-sdv-segments"})
    assert platform.extension(TABLES[1]) == "cms-test-sdv-segments"


def test_core_value_refuses_a_non_core_name():
    platform = _test_platform(_stack())
    with pytest.raises(cms_platform.PlatformContextError):
        platform.core_value(READY)


def test_extension_context_without_an_extension_key_means_absent():
    platform = cms_platform.CmsPlatform.from_stage(_stack(), STAGE, region=REGION, extension_context=dict(CORE))
    assert platform.extension(READY) is None


def test_ready_key_present_without_table_keys_is_not_installed():
    platform = _test_platform(_stack(), **{READY: "cms-test-sdv-assignments"})
    assert platform.extension(READY) is None


# Context file refusals


def test_unreadable_json_is_refused(tmp_path):
    _write(tmp_path, "{not json")
    with pytest.raises(cms_platform.PlatformContextError):
        _from_file(tmp_path).extension(READY)


@pytest.mark.parametrize("read", ["core", "extension"])
def test_missing_file_is_refused(tmp_path, read):
    platform = _from_file(tmp_path)
    with pytest.raises(cms_platform.PlatformContextError):
        platform.core_value("signal-extension-branch") if read == "core" else platform.extension(READY)


def test_stale_file_is_refused(tmp_path):
    stale = datetime.now(timezone.utc) - timedelta(seconds=cms_platform.CONTEXT_MAX_AGE_SECONDS + 60)
    _write(tmp_path, _body(readAt=stale.strftime("%Y-%m-%dT%H:%M:%SZ")))
    with pytest.raises(cms_platform.PlatformContextError):
        _from_file(tmp_path).extension(READY)


@pytest.mark.parametrize("missing", TABLES)
def test_ready_with_a_table_key_missing_in_the_file_is_not_installed(tmp_path, missing):
    installed = {READY: "cms-test-sdv-assignments", TABLES[0]: "cms-test-sdv-assignments",
                 TABLES[1]: "cms-test-sdv-segments", TABLES[2]: "cms-test-sdv-audit"}
    _write(tmp_path, _body(keys=_keys(**{**installed, missing: None})))
    assert _from_file(tmp_path).extension(READY) is None


@pytest.mark.parametrize("read_at", [None, "", "yesterday", "2026-12-18T10:00:00"])
def test_missing_or_bad_read_at_is_refused(tmp_path, read_at):
    body = _body()
    if read_at is None:
        del body["readAt"]
    else:
        body["readAt"] = read_at
    _write(tmp_path, body)
    with pytest.raises(cms_platform.PlatformContextError):
        _from_file(tmp_path).extension(READY)


def test_read_at_far_in_the_future_is_refused(tmp_path):
    future = datetime.now(timezone.utc) + timedelta(seconds=platform_mod.FUTURE_TOLERANCE_SECONDS + 60)
    _write(tmp_path, _body(readAt=future.strftime("%Y-%m-%dT%H:%M:%SZ")))
    with pytest.raises(cms_platform.PlatformContextError):
        _from_file(tmp_path).extension(READY)


def test_read_at_slightly_in_the_future_is_accepted(tmp_path):
    soon = datetime.now(timezone.utc) + timedelta(seconds=60)
    _write(tmp_path, _body(readAt=soon.strftime("%Y-%m-%dT%H:%M:%SZ")))
    assert _from_file(tmp_path).extension(READY) is None


@pytest.mark.parametrize("dropped", [READY, TABLES[2], "signal-extension-branch"])
def test_file_missing_a_declared_key_is_refused(tmp_path, dropped):
    keys = _keys()
    del keys[dropped]
    _write(tmp_path, _body(keys=keys))
    with pytest.raises(cms_platform.PlatformContextError):
        _from_file(tmp_path).extension(TABLES[0])


def test_file_for_another_contract_major_is_refused(tmp_path):
    _write(tmp_path, _body(contractVersion="2.0.0"))
    with pytest.raises(cms_platform.PlatformContextError):
        _from_file(tmp_path).extension(READY)


@pytest.mark.parametrize("value", [3, {"a": "b"}, True])
def test_file_with_a_non_string_value_is_refused(tmp_path, value):
    _write(tmp_path, _body(keys=_keys(**{TABLES[0]: value})))
    with pytest.raises(cms_platform.PlatformContextError):
        _from_file(tmp_path).extension(TABLES[0])


def test_null_in_the_file_means_absent(tmp_path):
    _write(tmp_path, _body())
    assert _from_file(tmp_path).extension(TABLES[0]) is None


# Absent synth-time core key (D7, D13 item 4): refused, never the contract's writer default


@pytest.mark.parametrize("name", ["signal-extension-branch", "mqtt/topic-schemes"])
def test_core_key_null_in_the_file_is_refused(tmp_path, name):
    _write(tmp_path, _body(keys=_keys(**{name: None})))
    platform = _from_file(tmp_path)
    with pytest.raises(cms_platform.PlatformContextError, match="absent"):
        platform.core_value(name)


@pytest.mark.parametrize("name", ["signal-extension-branch", "mqtt/topic-schemes"])
def test_core_key_missing_from_extension_context_is_refused(name):
    context = _keys()
    del context[name]
    platform = cms_platform.CmsPlatform.from_stage(_stack(), STAGE, region=REGION, extension_context=context)
    with pytest.raises(cms_platform.PlatformContextError, match="absent"):
        platform.core_value(name)


def test_core_key_present_returns_the_value_not_the_default(tmp_path):
    _write(tmp_path, _body(keys=_keys(**{"signal-extension-branch": "SDV"})))
    assert _from_file(tmp_path).core_value("signal-extension-branch") == "SDV"


# Test metadata


def test_extension_context_marks_the_template_and_the_file_does_not(tmp_path):
    marked = _stack()
    _test_platform(marked)
    assert Template.from_stack(marked).to_json().get("Metadata", {}).get("cms:platformContext") == "test"
    _write(tmp_path, _body())
    unmarked = _stack()
    cms_platform.CmsPlatform.from_stage(unmarked, STAGE, region=REGION, context_dir=tmp_path).extension(READY)
    assert "cms:platformContext" not in Template.from_stack(unmarked).to_json().get("Metadata", {})


# CmsModule


@pytest.mark.parametrize("module_id", ["dms", "Sdv", "", "modules"])
def test_module_refuses_an_undeclared_module_id(module_id):
    stack = _stack()
    with pytest.raises(cms_platform.PlatformContextError):
        cms_platform.CmsModule(stack, "M", platform=_test_platform(stack), module_id=module_id)


@pytest.mark.parametrize("value", ["", None, 5])
def test_put_key_refuses_an_empty_or_non_string_value(value):
    stack = _stack()
    module = cms_platform.CmsModule(stack, "Sdv", platform=_test_platform(stack), module_id="sdv")
    with pytest.raises(cms_platform.PlatformContextError):
        module.put_key("segments", "ready", value)


def _parameters(stack):
    return {p["Properties"]["Name"]: p["Properties"]["Value"]
            for p in Template.from_stack(stack).find_resources("AWS::SSM::Parameter").values()}


def test_register_writes_the_four_registration_keys():
    stack = _stack()
    module = cms_platform.CmsModule(stack, "Fleet", platform=_test_platform(stack), module_id="fleet")
    module.register(version="0.7.0", owner_repo="cms", api_url="https://example.com/api",
                    portal_screens=[{"id": "fleet", "nav": "Fleet"}])
    prefix = f"/platform/{STAGE}/modules/fleet/"
    assert _parameters(stack) == {
        prefix + "version": "0.7.0",
        prefix + "owner-repo": "cms",
        prefix + "api-url": "https://example.com/api",
        prefix + "portal-screens": '[{"id":"fleet","nav":"Fleet"}]',
    }


def test_register_refuses_an_empty_value():
    stack = _stack()
    module = cms_platform.CmsModule(stack, "Fleet", platform=_test_platform(stack), module_id="fleet")
    with pytest.raises(cms_platform.PlatformContextError):
        module.register(version="", owner_repo="cms", api_url="https://example.com", portal_screens="[]")


# grant_put_key


def _policy_resources(stack):
    out = []
    for resource in Template.from_stack(stack).to_json()["Resources"].values():
        if resource["Type"] in ("AWS::IAM::Policy", "AWS::IAM::ManagedPolicy"):
            for statement in resource["Properties"]["PolicyDocument"]["Statement"]:
                res = statement.get("Resource", [])
                out += res if isinstance(res, list) else [res]
    return out


def test_grant_put_key_arn_has_one_slash_after_parameter():
    stack = _stack()
    statement = cms_platform.grant_put_key(_function(stack), _test_platform(stack), "sdv", "segments", "ready")
    resolved = stack.resolve(statement.resources[0])
    text = json.dumps(resolved)
    assert ":parameter/platform/test/modules/sdv/segments/ready" in text, text
    assert "parameter//" not in text, text


@pytest.mark.parametrize("module_id,area,name", [
    ("sdv", "version", "x"),
    ("sdv", "segments", "*"),
    ("sdv", "*", "ready"),
    ("sdv", "segments", ""),
    ("sdv", "segments/extra", "ready"),
    ("dms", "segments", "ready"),
    ("sdv", "Segments", "ready"),
])
def test_grant_put_key_validates_like_put_key(module_id, area, name):
    stack = _stack()
    with pytest.raises(cms_platform.PlatformContextError):
        cms_platform.grant_put_key(_function(stack), _test_platform(stack), module_id, area, name)


def test_no_statement_built_by_the_package_has_a_wildcard_resource():
    stack = _stack()
    platform = _test_platform(stack)
    cms_platform.grant_put_key(_function(stack, "A"), platform, "sdv", "segments", "ready")
    cms_platform.grant_put_key(_function(stack, "B"), platform, "fleet", "fi", "cache-version")
    resources = _policy_resources(stack)
    assert resources
    assert not [r for r in resources if "*" in json.dumps(r)], resources


def test_package_source_has_no_wildcard_resource_literal():
    offending = []
    for path in sorted(PACKAGE.glob("*.py")):
        for number, line in enumerate(path.read_text().splitlines(), 1):
            if re.search(r"""resources\s*=\s*\[[^\]]*["']\*""", line) or re.search(r"""["'][^"']*\*["']""", line):
                offending.append(f"{path.name}:{number}: {line.strip()}")
    assert not offending, offending
