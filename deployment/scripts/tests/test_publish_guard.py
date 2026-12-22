# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for publish_guard.py and its wiring in ``make publish-model-manifests`` / ``bootstrap-demo``.

DynamoDB is a fake table (or a real botocore client wrapped in ``Stubber``); no AWS call leaves the process.
The Makefile tests read the Makefile text; they never run make.
"""
from __future__ import annotations

import os
import re
import sys

import boto3
import pytest
from botocore.exceptions import ClientError
from botocore.stub import Stubber

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import publish_guard  # noqa: E402
import readonly_guard  # noqa: E402

_HERE = os.path.dirname(os.path.abspath(__file__))
_DEPLOYMENT_DIR = os.path.abspath(os.path.join(_HERE, "../.."))
_MAKEFILE = os.path.join(_DEPLOYMENT_DIR, "Makefile")
_REFS = ["meridian-a-v1", "meridian-b-v1"]


def _bin(sync_id: str) -> bytes:
    raw = sync_id.encode()
    return bytes([0x0A, len(raw)]) + raw


def _sid(ref: str, h: str = "aaaa") -> str:
    return f"{ref}@{h}"


class _Events:
    def __init__(self, log):
        self.log = log

    def register(self, event, handler, unique_id=None):
        self.log.append(("register", event, handler))


class _Table:
    def __init__(self, items, error=None, log=None):
        self.items, self.error, self.calls, self.log = items, error, [], log

    def get_item(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        item = self.items.get(kwargs["Key"]["pk"])
        return {"Item": item} if item is not None else {}


class _Session:
    def __init__(self, table):
        self.log = []
        self.events = _Events(self.log)
        self.table = table

    def resource(self, name, region_name=None):
        self.log.append(("resource", name))
        table = self.table

        class _Res:
            def Table(self, tname):  # noqa: N802
                table.name = tname
                return table

        return _Res()


@pytest.fixture
def setup(tmp_path):
    yaml_path = tmp_path / "models.yaml"
    yaml_path.write_text(
        "models:\n" + "".join(f"  M{i}:\n    decoderManifestRef: {r}\n" for i, r in enumerate(_REFS))
    )
    bins = tmp_path / "bins"
    bins.mkdir()
    for r in _REFS:
        (bins / f"{r}.bin").write_bytes(_bin(_sid(r, "new1")))

    def run(items=None, error=None, extra=None):
        table = _Table(items or {}, error=error)
        session = _Session(table)
        argv = ["--stage", "staging", "--region", "us-west-2", "--bin-dir", str(bins),
                "--models-yaml", str(yaml_path)] + (extra or [])
        return publish_guard.main(argv, session=session), session, table

    return run, bins, yaml_path


def _ptr(ref, sync_id):
    return {f"DECODER#{ref}#1": {"pk": f"DECODER#{ref}#1", "sk": "CURRENT_BUILD", "syncId": sync_id}}


# --- verdicts ---------------------------------------------------------------------------------------------

def test_all_first_passes(setup, capsys):
    """M2: a fresh environment (no pointers) is FIRST, exit 0, never MOVE."""
    run, _, _ = setup
    rc, _, table = run()
    out = capsys.readouterr().out
    assert rc == 0
    assert out.count("FIRST") == len(_REFS)
    assert "MOVE" not in out


def test_all_same_passes(setup, capsys):
    run, _, _ = setup
    items = {}
    for r in _REFS:
        items.update(_ptr(r, _sid(r, "new1")))
    rc, _, _ = run(items)
    out = capsys.readouterr().out
    assert rc == 0
    assert out.count("SAME") == len(_REFS)


def test_move_blocks_with_old_new_and_bypass_hint(setup, capsys):
    """M1: a pointer the publish would move exits 1, lists `<ref>: <old> -> <new>` and the bypass."""
    run, _, _ = setup
    items = _ptr(_REFS[0], _sid(_REFS[0], "new1"))
    items.update(_ptr(_REFS[1], _sid(_REFS[1], "old9")))
    rc, _, _ = run(items)
    out = capsys.readouterr().out
    assert rc == 1
    assert f"{_REFS[1]}: {_sid(_REFS[1], 'old9')} -> {_sid(_REFS[1], 'new1')}" in out
    assert "SKIP_PUBLISH_GUARD=1" in out
    assert "move guard still checks every car" in out


def test_reads_current_build_pointer_consistently(setup):
    run, _, _ = setup
    _, _, table = run()
    assert table.name == "cms-staging-decoder-manifest"
    assert [c["Key"] for c in table.calls] == [{"pk": f"DECODER#{r}#1", "sk": "CURRENT_BUILD"} for r in _REFS]
    assert all(c.get("ConsistentRead") is True for c in table.calls)


def test_readonly_guard_installed_before_resource(setup):
    run, _, _ = setup
    _, session, _ = run()
    kinds = [e[0] for e in session.log]
    assert kinds[0] == "register" and "resource" in kinds
    assert session.log[0][1] == "before-call.*.*"
    assert session.log[0][2] is readonly_guard._handler


# --- fail closed (exit 2) ---------------------------------------------------------------------------------

def test_read_error_fails_closed(setup, capsys):
    """M3: a DynamoDB read error exits 2, never FIRST."""
    run, _, _ = setup
    err = ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "GetItem")
    rc, _, _ = run(error=err)
    out = capsys.readouterr()
    assert rc == 2
    assert "FIRST" not in out.out


def test_missing_table_fails_closed(setup):
    run, _, _ = setup
    err = ClientError({"Error": {"Code": "ResourceNotFoundException", "Message": "no"}}, "GetItem")
    rc, _, _ = run(error=err)
    assert rc == 2


def test_bin_with_other_refs_sync_id_fails_closed(setup):
    """M4: a bin carrying another ref's sync ID is refused (exit 2)."""
    run, bins, _ = setup
    (bins / f"{_REFS[0]}.bin").write_bytes(_bin(_sid(_REFS[1], "new1")))
    rc, _, table = run()
    assert rc == 2
    assert table.calls == []


def test_bin_with_ref_prefix_sync_id_fails_closed(setup):
    """Base is compared exactly (before the last '@'), not by prefix."""
    run, bins, _ = setup
    (bins / f"{_REFS[0]}.bin").write_bytes(_bin(f"{_REFS[0]}-x@new1"))
    rc, _, _ = run()
    assert rc == 2


def test_missing_bin_fails_closed(setup):
    run, bins, _ = setup
    (bins / f"{_REFS[1]}.bin").unlink()
    rc, _, _ = run()
    assert rc == 2


def test_unparsable_bin_fails_closed(setup):
    run, bins, _ = setup
    (bins / f"{_REFS[1]}.bin").write_bytes(b"")
    rc, _, _ = run()
    assert rc == 2


def test_empty_ref_list_fails_closed(setup):
    run, _, yaml_path = setup
    yaml_path.write_text("models: {}\n")
    rc, _, _ = run()
    assert rc == 2


@pytest.mark.parametrize("drop", ["--stage", "--region"])
def test_missing_required_arg_exits_2(setup, drop):
    _, bins, yaml_path = setup
    argv = ["--stage", "staging", "--region", "us-west-2", "--bin-dir", str(bins), "--models-yaml", str(yaml_path)]
    i = argv.index(drop)
    del argv[i:i + 2]
    assert publish_guard.main(argv, session=_Session(_Table({}))) == 2


def test_real_session_stubbed_first(setup, monkeypatch, capsys):
    """Real boto3 session + Stubber: the wire request is GetItem with the pointer key and ConsistentRead."""
    _, bins, yaml_path = setup
    session = boto3.Session(region_name="us-west-2", aws_access_key_id="x", aws_secret_access_key="x")
    real_resource = session.resource
    stubbers = []

    def resource(name, region_name=None):
        res = real_resource(name, region_name=region_name)
        stub = Stubber(res.meta.client)
        for r in _REFS:
            stub.add_response("get_item", {}, {
                "TableName": "cms-staging-decoder-manifest",
                "Key": {"pk": f"DECODER#{r}#1", "sk": "CURRENT_BUILD"},
                "ConsistentRead": True,
            })
        stub.activate()
        stubbers.append(stub)
        return res

    monkeypatch.setattr(session, "resource", resource)
    argv = ["--stage", "staging", "--region", "us-west-2", "--bin-dir", str(bins), "--models-yaml", str(yaml_path)]
    assert publish_guard.main(argv, session=session) == 0
    stubbers[0].assert_no_pending_responses()


def test_default_yaml_refs_match_makefile_expression():
    refs = publish_guard.load_refs(publish_guard._DEFAULT_YAML)
    assert len(refs) == 7 and all(r.startswith("meridian-") for r in refs)


# --- Makefile wiring (text only) --------------------------------------------------------------------------

def _target_body(name: str) -> list[str]:
    lines = open(_MAKEFILE).read().splitlines()
    start = next(i for i, ln in enumerate(lines) if ln.startswith(f"{name}:"))
    body = []
    for ln in lines[start + 1:]:
        if ln and not ln.startswith("\t"):
            break
        body.append(ln)
    return body


def _code_lines(body):
    return [ln for ln in body if not ln.lstrip("\t@ ").startswith("#")]


def test_makefile_guard_call_between_loops():
    """M6: the guard call sits after the snapshot loop and before the publish loop."""
    body = _code_lines(_target_body("publish-model-manifests"))
    idx_snap = next(i for i, ln in enumerate(body) if "--snapshot-only" in ln)
    idx_guard = next(i for i, ln in enumerate(body) if "scripts/publish_guard.py" in ln)
    idx_pub = next(i for i, ln in enumerate(body) if "--publish-pointer" in ln)
    assert idx_snap < idx_guard < idx_pub
    guard = body[idx_guard] + body[idx_guard + 1]
    assert ".venv/bin/python scripts/publish_guard.py --stage $(DEPLOYMENT_STAGE) --region $(AWS_REGION)" in guard
    assert '--profile "$(AWS_PROFILE)"' in guard
    assert "--bin-dir fwe-config" in guard and "|| exit 1" in guard


def test_makefile_no_unconditional_abort():
    """M5: between the loops, the only `exit 1` is the guard's `|| exit 1`; the guard is skipped only on opt-in."""
    body = _code_lines(_target_body("publish-model-manifests"))
    idx_snap_end = next(i for i, ln in enumerate(body) if "done" in ln.strip().split())
    idx_pub = next(i for i, ln in enumerate(body) if "--publish-pointer" in ln)
    between = body[idx_snap_end + 1:idx_pub]
    exits = [ln for ln in between if re.search(r"\bexit 1\b", ln)]
    assert exits and all("publish_guard.py" in ln or "|| exit 1" in ln for ln in exits), exits
    assert all("|| exit 1" in ln for ln in exits)
    joined = "\n".join(between)
    assert 'if [ "$${SKIP_PUBLISH_GUARD:-0}" != "1" ]; then' in joined
    assert "bypassed via SKIP_PUBLISH_GUARD=1" in joined
    assert "Group 7" not in "\n".join(_target_body("publish-model-manifests"))


def test_bootstrap_demo_runs_guard():
    body = _target_body("bootstrap-demo")
    calls = [ln for ln in body if "$(MAKE) publish-model-manifests" in ln]
    assert len(calls) == 1 and "SKIP_PUBLISH_GUARD" not in calls[0]
    assert not any("SKIP_PUBLISH_GUARD" in ln for ln in body)
    assert any("On a fresh environment the publish guard passes (no pointers yet)." in ln for ln in body)
