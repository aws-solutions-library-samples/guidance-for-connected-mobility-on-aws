# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for vss_rename.py --check mode.

Spec: .kiro/specs/2026-12-07-vss-6-1-signal-alignment spec D7 step 1,
D8 "Precondition", task T3.1e.

All tests inject a fake DynamoDB client; no AWS calls are made.
"""
from __future__ import annotations

import json
import os
import sys
import types

import boto3
import pytest
from botocore.exceptions import ClientError
from botocore.stub import Stubber

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import readonly_guard  # noqa: E402
import vss_rename  # noqa: E402
from _lib.vss_paths import load_renames  # noqa: E402

# ---------------------------------------------------------------------------
# Check whether the real vss_precondition module is available (sibling coder)
# ---------------------------------------------------------------------------
try:
    from _lib import vss_precondition as _real_vss_precondition  # noqa: E402
    _REAL_PRECONDITION_AVAILABLE = True
except ImportError:
    _real_vss_precondition = None  # type: ignore[assignment]
    _REAL_PRECONDITION_AVAILABLE = False

# ---------------------------------------------------------------------------
# Autouse fixture: tear down the process guard after every test
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _reset_process_guard():
    """Ensure the process guard is torn down after each test."""
    yield
    readonly_guard._uninstall_process_guard_for_tests()
    boto3.DEFAULT_SESSION = None


# ---------------------------------------------------------------------------
# DynamoDB wire-format helpers
# ---------------------------------------------------------------------------

def _s(val: str) -> dict:
    return {"S": val}


def _n(val: str) -> dict:
    return {"N": val}


def _make_catalog_item(signal_name: str) -> dict:
    return {"signalName": _s(signal_name), "dataType": _s("FLOAT")}


def _make_decoder_item(name: str) -> dict:
    return {"fullyQualifiedName": _s(name)}


def _make_model_item(name: str) -> dict:
    return {"name": _s(name)}


def _make_vehicle_item(vehicle_id: str, decoder_ref: str) -> dict:
    return {"vehicleId": _s(vehicle_id), "decoderManifestRef": _s(decoder_ref)}


_STAGE = "staging"

# A pre-rename name, as --check reads it from a not-yet-migrated stage; taken from the renames file (spec D5).
PAGE2_OLD_PATH = next(o for o, n in load_renames().items() if n == "Vehicle.Acceleration.Longitudinal")


def _simple_items() -> dict[str, list[dict]]:
    """One item per table, suitable for single-page tests."""
    s = _STAGE
    return {
        f"cms-{s}-signal-catalog": [_make_catalog_item("Vehicle.Speed")],
        f"cms-{s}-decoder-manifest": [_make_decoder_item("Vehicle.Speed")],
        f"cms-{s}-model-manifest": [_make_model_item("Vehicle.Speed")],
        f"cms-{s}-storage-vehicles": [_make_vehicle_item("v-1", "dm-1")],
    }


# ---------------------------------------------------------------------------
# Fake DDB clients
# ---------------------------------------------------------------------------

class _FakeDDBClient:
    """Single-page fake DynamoDB client."""

    def __init__(
        self,
        items_by_table: dict[str, list[dict]],
        policy: str | None = None,          # None → PolicyNotFoundException
        policy_error_code: str | None = None,  # other ClientError code
    ):
        self._items = items_by_table
        self._policy = policy
        self._policy_error_code = policy_error_code
        self.scan_calls: list[dict] = []

    def scan(self, TableName: str, **kwargs) -> dict:
        self.scan_calls.append({"TableName": TableName, **kwargs})
        items = self._items.get(TableName, [])
        return {"Items": items, "Count": len(items)}

    def describe_table(self, TableName: str) -> dict:
        return {
            "Table": {
                "TableArn": (
                    f"arn:aws:dynamodb:us-east-1:123456789012:table/{TableName}"
                ),
                "TableName": TableName,
            }
        }

    def get_resource_policy(self, ResourceArn: str) -> dict:
        if self._policy_error_code:
            raise ClientError(
                {"Error": {"Code": self._policy_error_code, "Message": "err"}},
                "GetResourcePolicy",
            )
        if self._policy is None:
            raise ClientError(
                {"Error": {"Code": "PolicyNotFoundException", "Message": "none"}},
                "GetResourcePolicy",
            )
        return {"Policy": self._policy, "RevisionId": "1"}


class _FakeDDBClientTwoPages:
    """Two-page fake DynamoDB client (simulates LastEvaluatedKey pagination)."""

    def __init__(
        self,
        page1_by_table: dict[str, list[dict]],
        page2_by_table: dict[str, list[dict]],
    ):
        self._page1 = page1_by_table
        self._page2 = page2_by_table

    def scan(self, TableName: str, **kwargs) -> dict:
        if "ExclusiveStartKey" in kwargs:
            items = self._page2.get(TableName, [])
            return {"Items": items, "Count": len(items)}
        items = self._page1.get(TableName, [])
        return {
            "Items": items,
            "Count": len(items),
            "LastEvaluatedKey": {"_pk": {"S": "token-page-2"}},
        }

    def describe_table(self, TableName: str) -> dict:
        return {
            "Table": {
                "TableArn": (
                    f"arn:aws:dynamodb:us-east-1:123456789012:table/{TableName}"
                ),
            }
        }

    def get_resource_policy(self, ResourceArn: str) -> dict:
        raise ClientError(
            {"Error": {"Code": "PolicyNotFoundException", "Message": "none"}},
            "GetResourcePolicy",
        )


class _FakeSession:
    """Minimal fake boto3.Session that returns a configured DDB client."""

    def __init__(self, ddb_client):
        self._ddb = ddb_client

    def client(self, service_name: str, **kwargs):
        if service_name == "dynamodb":
            return self._ddb
        raise ValueError(f"unexpected service: {service_name}")


class _SessionTracker:
    """Session that records (and fails on) any .client() call."""

    def __init__(self):
        self.client_calls: list[str] = []

    def client(self, service_name: str, **kwargs):
        self.client_calls.append(service_name)
        raise AssertionError(f"unexpected client creation for {service_name!r}")


# ---------------------------------------------------------------------------
# Fake precondition helpers
# ---------------------------------------------------------------------------

class _FakeScope:
    def __init__(self):
        # Shapes of vss_precondition.Scope: sets and a dict (architect, prompt 124).
        self.bases_in_scope = {"base-a"}
        self.bases_out_of_scope: set = set()
        self.named_missing: dict = {}
        self.snapshots = {"base-a@snap-one", "base-a@snap-two"}


def _make_fake_report(ok: bool, findings=None, state: str = "MIXED", counts=None):
    r = types.SimpleNamespace()
    r.ok = ok
    r.findings = findings if findings is not None else []
    r.state = state
    r.counts = counts if counts is not None else {"decoder_bases": 1}
    r.scope = _FakeScope()
    return r


def _make_precondition_module(report):
    """Return a fake module-like object whose run_all always returns *report*."""
    return types.SimpleNamespace(run_all=lambda *a, **kw: report)


# ---------------------------------------------------------------------------
# Test 1: pagination – every item from page 2 reaches run_all
# ---------------------------------------------------------------------------

def test_pagination_page2_items_reach_run_all(monkeypatch):
    """Test 1: scan returns two pages; page-2 items appear in all run_all args."""
    s = _STAGE
    page1 = {
        f"cms-{s}-signal-catalog":    [_make_catalog_item("Vehicle.Speed")],
        f"cms-{s}-decoder-manifest":  [_make_decoder_item("Vehicle.Speed")],
        f"cms-{s}-model-manifest":    [_make_model_item("Vehicle.Speed")],
        f"cms-{s}-storage-vehicles":  [_make_vehicle_item("v-1", "dm-1")],
    }
    page2 = {
        f"cms-{s}-signal-catalog":    [_make_catalog_item(PAGE2_OLD_PATH)],
        f"cms-{s}-decoder-manifest":  [_make_decoder_item(PAGE2_OLD_PATH)],
        f"cms-{s}-model-manifest":    [_make_model_item(PAGE2_OLD_PATH)],
        f"cms-{s}-storage-vehicles":  [_make_vehicle_item("v-2", "dm-2")],
    }

    captured: dict = {}

    def _capture_run_all(decoder_items, model_rows, vehicle_rows, catalog_rows, by_id):
        captured["decoder_items"] = decoder_items
        captured["model_rows"] = model_rows
        captured["vehicle_rows"] = vehicle_rows
        captured["catalog_rows"] = catalog_rows
        return _make_fake_report(ok=True)

    monkeypatch.setattr(
        vss_rename, "_vss_precondition_mod",
        types.SimpleNamespace(run_all=_capture_run_all),
    )

    client = _FakeDDBClientTwoPages(page1, page2)
    session = _FakeSession(client)

    rc = vss_rename.main(
        ["--check", "--stage", s, "--region", "us-west-2"],
        session=session,
    )
    assert rc == 0

    assert any(r.get("fullyQualifiedName") == PAGE2_OLD_PATH
               for r in captured["decoder_items"]), "page-2 decoder item missing"
    assert any(r.get("name") == PAGE2_OLD_PATH
               for r in captured["model_rows"]), "page-2 model item missing"
    assert any(r.get("vehicleId") == "v-2"
               for r in captured["vehicle_rows"]), "page-2 vehicle item missing"
    assert any(r.get("signalName") == PAGE2_OLD_PATH
               for r in captured["catalog_rows"]), "page-2 catalog item missing"


# ---------------------------------------------------------------------------
# Test 2: vehicle scan uses the projection expression
# ---------------------------------------------------------------------------

def test_vehicle_scan_uses_projection(monkeypatch):
    """Test 2: storage-vehicles scan passes ProjectionExpression + ExpressionAttributeNames."""
    monkeypatch.setattr(
        vss_rename, "_vss_precondition_mod",
        _make_precondition_module(_make_fake_report(ok=True)),
    )
    client = _FakeDDBClient(_simple_items())
    session = _FakeSession(client)

    vss_rename.main(
        ["--check", "--stage", _STAGE, "--region", "us-west-2"],
        session=session,
    )

    vehicle_scans = [
        c for c in client.scan_calls
        if c["TableName"] == f"cms-{_STAGE}-storage-vehicles"
    ]
    assert vehicle_scans, "expected at least one scan of storage-vehicles"
    call = vehicle_scans[0]
    assert call.get("ProjectionExpression") == "#v, decoderManifestRef"
    assert call.get("ExpressionAttributeNames") == {"#v": "vehicleId"}


# ---------------------------------------------------------------------------
# Test 3: get_resource_policy errors
# ---------------------------------------------------------------------------

def test_policy_not_found_reported_as_none(monkeypatch, capsys):
    """Test 3a: PolicyNotFoundException → 'none' in output; exit 0."""
    monkeypatch.setattr(
        vss_rename, "_vss_precondition_mod",
        _make_precondition_module(_make_fake_report(ok=True)),
    )
    client = _FakeDDBClient(_simple_items())  # default raises PolicyNotFoundException
    session = _FakeSession(client)

    rc = vss_rename.main(
        ["--check", "--stage", _STAGE, "--region", "us-west-2"],
        session=session,
    )
    assert rc == 0
    assert "none" in capsys.readouterr().out


def test_non_policy_client_error_exits_2(monkeypatch):
    """Test 3b: any other ClientError from get_resource_policy → exit 2."""
    monkeypatch.setattr(
        vss_rename, "_vss_precondition_mod",
        _make_precondition_module(_make_fake_report(ok=True)),
    )
    client = _FakeDDBClient(
        _simple_items(), policy_error_code="AccessDeniedException"
    )
    session = _FakeSession(client)

    rc = vss_rename.main(
        ["--check", "--stage", _STAGE, "--region", "us-west-2"],
        session=session,
    )
    assert rc == 2


# ---------------------------------------------------------------------------
# Test 4: run_all results drive exit code and findings truncation
# ---------------------------------------------------------------------------

def test_run_all_ok_true_exits_0_and_prints_pass(monkeypatch, capsys):
    """Test 4a: run_all ok=True → exit 0, 'PASS' in stdout."""
    monkeypatch.setattr(
        vss_rename, "_vss_precondition_mod",
        _make_precondition_module(_make_fake_report(ok=True)),
    )
    client = _FakeDDBClient(_simple_items())

    rc = vss_rename.main(
        ["--check", "--stage", _STAGE, "--region", "us-west-2"],
        session=_FakeSession(client),
    )
    assert rc == 0
    assert "PASS" in capsys.readouterr().out


def test_run_all_ok_false_exits_1_and_prints_findings(monkeypatch, capsys):
    """Test 4b: run_all ok=False → exit 1, findings + 'FAIL' in stdout."""
    findings = ["finding-alpha", "finding-beta"]
    monkeypatch.setattr(
        vss_rename, "_vss_precondition_mod",
        _make_precondition_module(_make_fake_report(ok=False, findings=findings)),
    )

    rc = vss_rename.main(
        ["--check", "--stage", _STAGE, "--region", "us-west-2"],
        session=_FakeSession(_FakeDDBClient(_simple_items())),
    )
    assert rc == 1
    out = capsys.readouterr().out
    assert "FAIL" in out
    assert "finding-alpha" in out
    assert "finding-beta" in out


def test_findings_truncated_at_50(monkeypatch, capsys):
    """Test 4c: 60 findings → 50 printed, then '... and 10 more'."""
    findings = [f"finding-{i:03d}" for i in range(60)]
    monkeypatch.setattr(
        vss_rename, "_vss_precondition_mod",
        _make_precondition_module(_make_fake_report(ok=False, findings=findings)),
    )

    rc = vss_rename.main(
        ["--check", "--stage", _STAGE, "--region", "us-west-2"],
        session=_FakeSession(_FakeDDBClient(_simple_items())),
    )
    assert rc == 1
    out = capsys.readouterr().out
    finding_lines = [ln for ln in out.splitlines() if ln.startswith("finding-")]
    assert len(finding_lines) == 50
    assert "... and 10 more" in out
    assert "finding-050" not in out   # first truncated line must not appear


# ---------------------------------------------------------------------------
# Test 5: --json writes ok, state, findings
# ---------------------------------------------------------------------------

def test_json_output_contains_required_keys(monkeypatch, tmp_path):
    """Test 5: --json writes a JSON file with 'ok', 'state', 'findings' keys."""
    report = _make_fake_report(ok=True, state="CLEAN", findings=["f-1"])
    monkeypatch.setattr(
        vss_rename, "_vss_precondition_mod",
        _make_precondition_module(report),
    )
    out_path = str(tmp_path / "result.json")

    rc = vss_rename.main(
        ["--check", "--stage", _STAGE, "--region", "us-west-2", "--json", out_path],
        session=_FakeSession(_FakeDDBClient(_simple_items())),
    )
    assert rc == 0

    data = json.loads(open(out_path).read())
    assert data["ok"] is True
    assert data["state"] == "CLEAN"
    assert isinstance(data["findings"], list)
    assert "f-1" in data["findings"]


# ---------------------------------------------------------------------------
# Test 6: read-only process guard is installed before any client
# ---------------------------------------------------------------------------

def test_process_guard_blocks_writes_after_check(monkeypatch):
    """Test 6: after main(--check) starts, put_item on a real client raises ReadOnlyViolation."""
    monkeypatch.setattr(
        vss_rename, "_vss_precondition_mod",
        _make_precondition_module(_make_fake_report(ok=True)),
    )

    rc = vss_rename.main(
        ["--check", "--stage", _STAGE, "--region", "us-west-2"],
        session=_FakeSession(_FakeDDBClient(_simple_items())),
    )
    assert rc == 0
    assert readonly_guard.process_guard_installed()

    # A fresh real botocore DynamoDB client must refuse put_item
    real_client = boto3.Session(region_name="us-east-1").client("dynamodb")
    with Stubber(real_client) as _stubber:
        with pytest.raises(readonly_guard.ReadOnlyViolation):
            real_client.put_item(
                TableName="x", Item={"pk": {"S": "v"}}
            )


# ---------------------------------------------------------------------------
# Test 7: unbuilt modes exit 2 without creating a client
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "argv",
    [
        ["--apply"],
        ["--undo", "/tmp/backup.json"],
        ["--block-api-writes"],
        ["--unblock-api-writes"],
        ["--rewrite-stores"],
    ],
)
def test_unbuilt_modes_exit_2_no_client(argv):
    """Test 7: every unbuilt mode exits 2 without calling session.client()."""
    tracker = _SessionTracker()
    rc = vss_rename.main(argv, session=tracker)
    assert rc == 2
    assert tracker.client_calls == [], (
        f"unexpected client call(s) for {argv[0]!r}: {tracker.client_calls}"
    )


# ---------------------------------------------------------------------------
# Optional: import the real vss_precondition if the sibling coder has landed it
# ---------------------------------------------------------------------------

@pytest.mark.skipif(
    not _REAL_PRECONDITION_AVAILABLE,
    reason="vss_precondition.py not yet written (sibling coder task)",
)
def test_real_precondition_module_is_importable():
    """Smoke-test that the real module can be imported and has run_all."""
    assert callable(_real_vss_precondition.run_all)


def test_unexpected_error_in_check_exits_2(monkeypatch, tmp_path):
    """Any error inside --check is exit 2, never 1 (findings) or 0 (architect, prompt 124)."""
    import vss_rename as vr

    def boom(*_a, **_k):
        raise ValueError("bad by_id table")

    monkeypatch.setattr(vr, "read_inputs", lambda clients, stage: {
        "decoder_items": [], "model_rows": [], "vehicle_rows": [], "catalog_rows": [], "policy_summary": "none"})
    monkeypatch.setattr(vr._vss_precondition_mod, "run_all", boom)
    session = types.SimpleNamespace(client=lambda name, **kw: object())
    assert vr.main(["--check", "--stage", "staging", "--region", "us-west-2"], session=session) == 2
