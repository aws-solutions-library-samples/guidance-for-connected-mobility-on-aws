# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""``scripts/parity_gate.py`` against ``cdk diff`` text fixtures (spec 2026-12-17-platform-core-modules).

CDK diff markers: ``[-]`` removed, ``[+]`` added, ``[~]`` modified; a modified property that forces a new resource
carries ``(requires replacement)`` or ``(may cause replacement)``. The gate exits 1 on a removal or a replacement
and prints each offending line, 0 otherwise. A removal is a ``[-]`` line at column 0 in a ``Resources`` section, of
any type (``AWS::...`` and ``Custom::...``: removing a custom resource runs its Delete handler); a nested ``[-]``
under a modified property is the old value. A replacement is the property line carrying the marker. A removed
output prints as ``notice: <line>`` and exits 0.
"""
import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

GATE = Path(__file__).resolve().parent / "parity_gate.py"

CLEAN = """\
Stack cms-test-ui
Resources
[~] AWS::Lambda::Function MainApiFunction MainApiFunctionABC123
 └─ [~] Environment
     └─ [~] .Variables:
         └─ [+] Added: .ROUTE_OWNER
[+] AWS::SSM::Parameter PlatformApiUrl PlatformApiUrl0F1E2D3C

Stack cms-test-platform-auth
There were no differences

\u2728  Number of stacks with differences: 1
"""

REMOVAL = """\
Stack cms-test-ui
Resources
[-] AWS::Cognito::UserPool UserPool UserPool6BA7E5F2 destroy
[~] AWS::Lambda::Function MainApiFunction MainApiFunctionABC123
 └─ [~] Timeout
     ├─ [-] 30
     └─ [+] 60
"""

REQUIRES_REPLACEMENT = """\
Stack cms-test-storage
Resources
[~] AWS::DynamoDB::Table VehiclesTable VehiclesTable1A2B3C4D replace
 └─ [~] TableName (requires replacement)
     ├─ [-] cms-test-vehicles
     └─ [+] platform-test-vehicles
"""

MAY_CAUSE_REPLACEMENT = """\
Stack cms-test-iot
Resources
[~] AWS::IoT::TopicRule TelemetryRule TelemetryRule5E6F7A8B may be replaced
 └─ [~] RuleName (may cause replacement)
     ├─ [-] cms_test_telemetry
     └─ [+] platform_test_telemetry
"""

# Only a nested property value changes: ``[-] 30`` is the old value, not a removed resource.
NESTED_VALUE_ONLY = """\
Stack cms-test-ui
Resources
[~] AWS::Lambda::Function MainApiFunction MainApiFunctionABC123
 └─ [~] Timeout
     ├─ [-] 30
     └─ [+] 60
"""

REMOVAL_LINE = "[-] AWS::Cognito::UserPool UserPool UserPool6BA7E5F2 destroy"
REQUIRES_REPLACEMENT_LINE = " └─ [~] TableName (requires replacement)"
MAY_CAUSE_REPLACEMENT_LINE = " └─ [~] RuleName (may cause replacement)"


def run_gate(tmp_path, text: str) -> subprocess.CompletedProcess:
    if not GATE.is_file():
        pytest.fail("scripts/parity_gate.py does not exist")
    diff = tmp_path / "cdk-diff.txt"
    diff.write_text(text)
    return subprocess.run([sys.executable, str(GATE), str(diff)], capture_output=True, text=True, timeout=60)


def load_gate():
    spec = importlib.util.spec_from_file_location("parity_gate_under_test", GATE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _printed(result) -> list:
    return [line.rstrip() for line in result.stdout.splitlines() if line.strip()]


CUSTOM_REMOVAL = """\
Stack cms-test-ui
Resources
[-] Custom::S3AutoDeleteObjects FrontendBucketAutoDeleteObjectsCustomResource 1A2B3C4D destroy
[-] Custom::AWSCDKOpenIdConnectProvider GitHubOidc 5E6F7A8B destroy
"""

CUSTOM_NESTED_VALUE_ONLY = """\
Stack cms-test-ui
Resources
[~] Custom::S3AutoDeleteObjects FrontendBucketAutoDeleteObjectsCustomResource 1A2B3C4D
 └─ [~] BucketName
     ├─ [-] old-name
     └─ [+] new-name
"""


# A removed output is not a removed resource: M6 removes cross-stack exports on purpose, and CloudFormation refuses
# to remove an export that is still imported. Only the Resources section is gated. Scripts read some outputs by
# OutputKey through describe-stacks, which nothing protects, so the gate prints a removed output as a notice
# (a line starting "notice: ") and still exits 0. cdk diff prints Resources before Outputs, so any section header
# ends the Resources section.
OUTPUT_REMOVAL = """\
Stack cms-test-storage
Resources
[~] AWS::Lambda::Function MainApiFunction MainApiFunctionABC123
 └─ [~] Timeout
     ├─ [-] 30
     └─ [+] 60
Outputs
[-] Output ExportsOutputFnGetAttVehiclesTableArn1A2B3C4D {"Value":{"Fn::GetAtt":["VehiclesTable","Arn"]}}
"""


def test_output_removal_passes(tmp_path):
    result = run_gate(tmp_path, OUTPUT_REMOVAL)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _printed(result) == ["notice: " + OUTPUT_REMOVAL.splitlines()[-1]], result.stdout


def test_custom_resource_removal_fails(tmp_path):
    result = run_gate(tmp_path, CUSTOM_REMOVAL)
    assert result.returncode == 1, result.stdout + result.stderr
    assert _printed(result) == CUSTOM_REMOVAL.splitlines()[2:4], result.stdout


def test_nested_value_change_under_a_custom_resource_passes(tmp_path):
    result = run_gate(tmp_path, CUSTOM_NESTED_VALUE_ONLY)
    assert result.returncode == 0, result.stdout + result.stderr


def test_clean_diff_passes(tmp_path):
    result = run_gate(tmp_path, CLEAN)
    assert result.returncode == 0, result.stdout + result.stderr


def test_nested_value_change_only_passes(tmp_path):
    result = run_gate(tmp_path, NESTED_VALUE_ONLY)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "[-] 30" not in result.stdout, result.stdout


def test_resource_removal_fails_and_prints_only_the_resource_line(tmp_path):
    result = run_gate(tmp_path, REMOVAL)
    assert result.returncode == 1, result.stdout + result.stderr
    assert _printed(result) == [REMOVAL_LINE], result.stdout
    assert "[-] 30" not in result.stdout, "a nested property value change is not a removal"


def test_requires_replacement_fails_and_is_printed(tmp_path):
    result = run_gate(tmp_path, REQUIRES_REPLACEMENT)
    assert result.returncode == 1, result.stdout + result.stderr
    assert _printed(result) == [REQUIRES_REPLACEMENT_LINE], result.stdout
    assert "[-] cms-test-vehicles" not in result.stdout, result.stdout


def test_may_cause_replacement_fails_and_is_printed(tmp_path):
    result = run_gate(tmp_path, MAY_CAUSE_REPLACEMENT)
    assert result.returncode == 1, result.stdout + result.stderr
    assert _printed(result) == [MAY_CAUSE_REPLACEMENT_LINE], result.stdout


def test_offending_lines_lists_only_removals_and_replacements():
    gate = load_gate()
    assert gate.offending_lines(CLEAN) == []
    assert gate.offending_lines(NESTED_VALUE_ONLY) == []
    lines = [line.rstrip() for line in gate.offending_lines(REMOVAL + REQUIRES_REPLACEMENT + MAY_CAUSE_REPLACEMENT)]
    assert lines == [REMOVAL_LINE, REQUIRES_REPLACEMENT_LINE, MAY_CAUSE_REPLACEMENT_LINE], lines


# cdk diff colours its output when FORCE_COLOR is set (common in CI). The gate strips ANSI escapes before matching.
COLOURED_REMOVAL = ("Stack cms-test-ui\n\x1b[4mResources\x1b[24m\n"
                    "\x1b[31m[-]\x1b[39m AWS::Cognito::UserPool UserPool UserPool6BA7E5F2 \x1b[31mdestroy\x1b[39m\n")


def test_coloured_removal_fails(tmp_path):
    result = run_gate(tmp_path, COLOURED_REMOVAL)
    assert result.returncode == 1, result.stdout + result.stderr
    assert _printed(result) == [REMOVAL_LINE], result.stdout


@pytest.mark.parametrize("text", ["", "\n\n", "   \n"], ids=["empty", "blank-lines", "spaces"])
def test_empty_diff_is_an_error_not_a_pass(tmp_path, text):
    # cdk can fail before printing anything; an empty diff file proves nothing.
    result = run_gate(tmp_path, text)
    assert result.returncode not in (0, 1), result
    assert "NotImplementedError" not in result.stderr and result.stderr.strip(), result.stderr


def test_missing_file_is_an_error_not_a_pass(tmp_path):
    if not GATE.is_file():
        pytest.fail("scripts/parity_gate.py does not exist")
    result = subprocess.run([sys.executable, str(GATE), str(tmp_path / "absent.txt")],
                            capture_output=True, text=True, timeout=60)
    assert result.returncode != 0, result
    assert "absent.txt" in result.stderr and "NotImplementedError" not in result.stderr, result.stderr
