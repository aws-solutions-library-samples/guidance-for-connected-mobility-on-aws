# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for tools/platform_context.py (spec 2026-12-17-platform-core-modules, D7).

SSM answers come from a fixture runner passed to ``main``; no test calls AWS.
"""
import importlib.util
import json
from pathlib import Path

import pytest
from aws_cdk import App, Environment, Stack

import cms_platform

SCRIPT = Path(__file__).resolve().parents[2] / "tools" / "platform_context.py"
_spec = importlib.util.spec_from_file_location("platform_context_tool", SCRIPT)
tool = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tool)

STAGE = "test"
REGION = "us-west-2"
READY = "modules/sdv/segments/ready"
ASSIGN, SEGS, AUDIT = ("modules/sdv/segments/assignments-table", "modules/sdv/segments/segments-table",
                       "modules/sdv/segments/audit-table")
CORE = {"mqtt/topic-schemes": ("StringList", "cms,fwe"), "signal-extension-branch": ("String", "CMS")}
INSTALLED = {READY: ("String", "cms-test-assign"), ASSIGN: ("String", "cms-test-assign"),
             SEGS: ("String", "cms-test-segs"), AUDIT: ("String", "cms-test-audit")}


class Runner:
    """Answers ``aws ssm get-parameter`` from a dict of key -> (Type, Value) or key -> error text."""

    def __init__(self, answers, errors=None):
        self.answers = answers
        self.errors = errors or {}
        self.calls = []

    def __call__(self, args):
        self.calls.append(args)
        assert args[:2] == ["ssm", "get-parameter"], args
        name = args[args.index("--name") + 1]
        key = name.removeprefix(f"/platform/{STAGE}/")
        if key in self.errors:
            return 255, "", self.errors[key]
        if key not in self.answers:
            return 254, "", ("An error occurred (ParameterNotFound) when calling the GetParameter operation: "
                             f"Parameter {name} not found.")
        kind, value = self.answers[key]
        return 0, json.dumps({"Parameter": {"Name": name, "Type": kind, "Value": value}}), ""


def _write(tmp_path, runner, profile=None):
    argv = ["write", "--stage", STAGE, "--region", REGION, "--out-dir", str(tmp_path)]
    if profile:
        argv += ["--profile", profile]
    return tool.main(argv, runner=runner)


def _context_path(tmp_path):
    return cms_platform.context_file_path(tmp_path, STAGE, REGION)


def _platform(tmp_path):
    stack = Stack(App(), "ToolTest", env=Environment(account="123456789012", region=REGION))
    return cms_platform.CmsPlatform.from_stage(stack, STAGE, region=REGION, context_dir=tmp_path)


def _file(tmp_path, keys):
    full = {k: None for k in tool.declared_keys(tool.contract_mod.load_contract())}
    full.update(keys)
    path = tmp_path / "ctx.json"
    path.write_text(json.dumps({"stage": STAGE, "region": REGION, "keys": full}))
    return path


def _check(path, deployed, runner, module=False):
    argv = ["check-mode", "--context-file", str(path), "--deployed-mode", deployed,
            "--stage", STAGE, "--region", REGION]
    if module:
        argv.append("--module")
    return tool.main(argv, runner=runner)


# write


def test_write_absent_extension_reads_back_as_none(tmp_path):
    runner = Runner(dict(CORE))
    assert _write(tmp_path, runner, profile="p") == 0
    assert all(c[c.index("--profile") + 1] == "p" for c in runner.calls)
    body = json.loads(_context_path(tmp_path).read_text())
    assert body["readAt"].endswith("Z") and body["contractVersion"]
    assert body["keys"][READY] is None
    platform = _platform(tmp_path)
    assert platform.extension(READY) is None
    assert platform.extension(SEGS) is None
    assert platform.core_value("signal-extension-branch") == "CMS"


def test_write_present_extension_reads_back_as_value(tmp_path):
    assert _write(tmp_path, Runner({**CORE, **INSTALLED})) == 0
    platform = _platform(tmp_path)
    assert platform.extension(READY) == "cms-test-assign"
    assert platform.extension(SEGS) == "cms-test-segs"


def test_write_string_list_becomes_a_json_list(tmp_path):
    assert _write(tmp_path, Runner(dict(CORE))) == 0
    body = json.loads(_context_path(tmp_path).read_text())
    assert body["keys"]["mqtt/topic-schemes"] == ["cms", "fwe"]
    assert _platform(tmp_path).core_value("mqtt/topic-schemes") == ["cms", "fwe"]


def test_write_parameter_not_found_is_null_for_every_declared_key(tmp_path):
    assert _write(tmp_path, Runner({})) == 0
    keys = json.loads(_context_path(tmp_path).read_text())["keys"]
    assert set(keys) == set(tool.declared_keys(tool.contract_mod.load_contract()))
    assert all(v is None for v in keys.values())


@pytest.mark.parametrize("failing_key", [READY, "signal-extension-branch", AUDIT])
def test_write_access_denied_refuses_and_writes_no_file(tmp_path, capsys, failing_key):
    runner = Runner({**CORE, **INSTALLED}, errors={
        failing_key: "An error occurred (AccessDeniedException) when calling the GetParameter operation"})
    assert _write(tmp_path, runner) == 1
    assert failing_key in capsys.readouterr().err
    assert not _context_path(tmp_path).exists()
    assert list(tmp_path.iterdir()) == []


def test_write_non_json_answer_refuses(tmp_path):
    assert _write(tmp_path, lambda args: (0, "not json", "")) == 1
    assert not _context_path(tmp_path).exists()


def test_write_missing_aws_refuses(tmp_path):
    def runner(args):
        raise FileNotFoundError("aws")
    assert _write(tmp_path, runner) == 1
    assert not _context_path(tmp_path).exists()


def test_write_refusal_keeps_an_earlier_file(tmp_path):
    assert _write(tmp_path, Runner(dict(CORE))) == 0
    before = _context_path(tmp_path).read_text()
    assert _write(tmp_path, Runner(dict(CORE), errors={SEGS: "ThrottlingException"})) == 1
    assert _context_path(tmp_path).read_text() == before


def test_usage_error_exits_2():
    assert tool.main(["write", "--stage", STAGE], runner=Runner({})) == 2
    assert tool.main(["check-mode", "--context-file", "x", "--deployed-mode", "maybe", "--stage", STAGE,
                      "--region", REGION], runner=Runner({})) == 2


# check-mode


def _installed_keys():
    return {k: v for k, (_, v) in INSTALLED.items()}


def test_check_mode_match_is_ok(tmp_path, capsys):
    path = _file(tmp_path, _installed_keys())
    assert _check(path, "on", Runner({**CORE, **INSTALLED})) == 0
    assert "warning" not in capsys.readouterr().err
    assert _check(_file(tmp_path, {}), "off", Runner(dict(CORE))) == 0


def test_check_mode_file_mismatch_fails(tmp_path):
    assert _check(_file(tmp_path, {}), "on", Runner({**CORE, **INSTALLED})) == 1


def test_check_mode_ready_without_table_keys_fails_with_the_fix(tmp_path, capsys):
    path = _file(tmp_path, {READY: "cms-test-assign"})
    assert _check(path, "off", Runner(dict(CORE))) == 1
    assert f"aws ssm delete-parameter --name /platform/{STAGE}/modules/sdv/segments/ready" in capsys.readouterr().err


def test_check_mode_ready_naming_another_table_is_off(tmp_path):
    keys = {**_installed_keys(), READY: "cms-test-other"}
    path = _file(tmp_path, keys)
    runner = Runner({**CORE, **INSTALLED, READY: ("String", "cms-test-other")})
    assert _check(path, "off", runner) == 0
    assert _check(path, "on", runner) == 1


def test_check_mode_ssm_mismatch_warns(tmp_path, capsys):
    path = _file(tmp_path, {})
    assert _check(path, "off", Runner({**CORE, **INSTALLED})) == 0
    err = capsys.readouterr().err
    assert "warning:" in err and "redeploy core" in err


def test_check_mode_module_warns_only(tmp_path, capsys):
    assert _check(_file(tmp_path, {}), "on", Runner(dict(CORE)), module=True) == 0
    err = capsys.readouterr().err
    assert "warning:" in err and "failed" not in err
    assert tool.MODULE_WARNING in err
    assert _check(_file(tmp_path, {READY: "cms-test-assign"}), "off", Runner(dict(CORE)), module=True) == 0
    assert "delete-parameter" in capsys.readouterr().err


def test_check_mode_ssm_read_error_fails(tmp_path):
    path = _file(tmp_path, {})
    assert _check(path, "off", Runner(dict(CORE), errors={READY: "AccessDeniedException"})) == 1


# refuse-test-templates


def _template(directory, name, template):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{name}.template.json").write_text(json.dumps(template))


CLEAN = {"Resources": {"Fn": {"Type": "AWS::Lambda::Function", "Metadata": {"aws:cdk:path": "S/Fn"}}}}


def _refuse(directory):
    return tool.main(["refuse-test-templates", "--cdk-out", str(directory)], runner=Runner({}))


def test_refuse_template_level_test_metadata(tmp_path, capsys):
    _template(tmp_path, "Clean", CLEAN)
    _template(tmp_path / "assembly-Stage", "Marked", {"Metadata": {"cms:platformContext": "test"}, **CLEAN})
    assert _refuse(tmp_path) == 1
    err = capsys.readouterr().err
    assert "Marked.template.json" in err and "Clean.template.json" not in err


def test_refuse_resource_level_test_metadata(tmp_path):
    _template(tmp_path, "Marked", {"Resources": {"R": {"Type": "AWS::CDK::Metadata",
                                                       "Metadata": {"cms:platformContext": "test"}}}})
    assert _refuse(tmp_path) == 1


def test_clean_templates_pass(tmp_path):
    _template(tmp_path, "Clean", CLEAN)
    assert _refuse(tmp_path) == 0


def test_empty_cdk_out_is_refused(tmp_path):
    assert _refuse(tmp_path) == 1
    assert _refuse(tmp_path / "missing") == 1


def test_tool_constants_match_the_package():
    from cms_platform import platform as platform_mod
    assert tool.TEST_METADATA_KEY == platform_mod.TEST_METADATA_KEY
    assert tool.TEST_METADATA_VALUE == platform_mod.TEST_METADATA_VALUE
    assert tool.context_file_path("d", "s", "r") == platform_mod.context_file_path("d", "s", "r")


def test_tool_runs_without_aws_cdk(tmp_path):
    import subprocess
    import sys
    code = ("import sys, builtins; real = builtins.__import__\n"
            "def guard(name, *a, **k):\n"
            "    if name == 'aws_cdk' or name.startswith('aws_cdk.'): raise ImportError('no aws_cdk here')\n"
            "    return real(name, *a, **k)\n"
            "builtins.__import__ = guard\n"
            f"sys.argv = ['platform_context.py', 'refuse-test-templates', '--cdk-out', {str(tmp_path)!r}]\n"
            f"import runpy; runpy.run_path({str(SCRIPT)!r}, run_name='__main__')\n")
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert result.returncode == 1, result.stderr  # refused: no templates, which means it ran
    assert "no *.template.json" in result.stderr, result.stderr

