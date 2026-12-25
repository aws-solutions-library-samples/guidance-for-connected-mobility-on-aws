# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""tools/gen_contract_ts.py --check (spec 2026-12-17-platform-core-modules, Design § 5)."""
import json
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TOOL = ROOT / "tools" / "gen_contract_ts.py"
CONTRACT = ROOT / "contract" / "platform-contract.json"
OUT = ROOT / "ts" / "contract.ts"


def run(*args):
    return subprocess.run([sys.executable, str(TOOL), *map(str, args)], capture_output=True, text=True)


def test_committed_file_is_current():
    result = run("--check")
    assert result.returncode == 0, result.stderr


def test_edited_contract_fails_check(tmp_path):
    contract = json.loads(CONTRACT.read_text())
    contract["keys"].append({"name": "extra/key", "type": "String", "writer": "storage", "milestone": "M1",
                             "readers": ["x"]})
    edited = tmp_path / "platform-contract.json"
    edited.write_text(json.dumps(contract))
    result = run("--check", "--contract", edited, "--out", OUT)
    assert result.returncode == 1
    assert "out of date" in result.stderr


def test_edited_output_fails_check(tmp_path):
    out = tmp_path / "contract.ts"
    shutil.copy(OUT, out)
    text = out.read_text()
    assert '"1.1.2"' in text
    out.write_text(text.replace('"1.1.2"', '"9.9.9"'))
    assert run("--check", "--out", out).returncode == 1


def test_missing_output_fails_check(tmp_path):
    assert run("--check", "--out", tmp_path / "absent.ts").returncode == 1


def test_write_then_check_round_trip(tmp_path):
    out = tmp_path / "contract.ts"
    assert run("--out", out).returncode == 0
    assert run("--check", "--out", out).returncode == 0
    text = out.read_text()
    assert 'export const CONTRACT_VERSION = "1.1.2" as const;' in text
    assert '{ name: "connectivity-admin", kind: "module", module: "sdv" },' in text
    assert 'export type GroupKind = "cdk" | "external" | "module";' in text
    assert '"auth/user-pool-id": "String",' in text
    assert '"msk/subnet-ids": "StringList",' in text
    assert "export function parameterName(stage: string, key: KeyName): string" in text
    assert "return `/platform/${stage}/${key}`;" in text
