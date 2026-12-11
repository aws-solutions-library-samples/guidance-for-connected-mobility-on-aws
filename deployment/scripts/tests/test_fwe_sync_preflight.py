# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Unit tests for fwe_sync_preflight.py — T5.1.

Spec: .kiro/specs/2026-12-01-fwe-campaign-sync-correctness/spec.md, Design F step 0.

All tests run with stub clients only (no AWS calls).
Manifest signal IDs are provided directly to bypass proto compilation.

Coverage:
  1. Clean rows (all RUNNING, valid)        → exit 0, no refused list
  2. RUNNING row with SIGNALS_EMPTY         → exit 2, refused list printed
  3. Template row with TYPE_UNKNOWN         → exit 2, refused list printed
  4. Undecodable signals (catalog not mfst) → exit 0, warning printed
  5. Non-RUNNING non-template refused row   → exit 0 (not counted)
  6. Write-guard: DDB stub raises on write  → preflight passes without triggering it
  7. out_dir: writes rows.json + manifest_ids.txt with correct content
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import types
import pytest

# ── Add deployment/scripts to sys.path so we can import the module ────────
_HERE = os.path.dirname(os.path.abspath(__file__))
_SCRIPTS_DIR = os.path.abspath(os.path.join(_HERE, ".."))
_REPO_ROOT = os.path.abspath(os.path.join(_HERE, "../../.."))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from fwe_sync_preflight import run_preflight, _PreflightResolverAdapter, _resolve_car_d2, _base_name, _FWE_BASELINE  # noqa: E402

# ---------------------------------------------------------------------------
# Proto compilation for S3-path tests (system python3 / protoc; protobuf 6.x)
# ---------------------------------------------------------------------------
_PROTO_SRC = os.path.join(
    _REPO_ROOT, "modules", "fwe-decode", "src", "main", "proto", "decoder_manifest.proto"
)
_PROTO_TMPDIR = tempfile.mkdtemp(prefix="t51_decoder_manifest_pb2_")
subprocess.check_call([
    "protoc",
    f"--python_out={_PROTO_TMPDIR}",
    f"--proto_path={os.path.dirname(_PROTO_SRC)}",
    _PROTO_SRC,
])
if _PROTO_TMPDIR not in sys.path:
    sys.path.insert(0, _PROTO_TMPDIR)
import decoder_manifest_pb2 as _dm_pb2  # noqa: E402


# ---------------------------------------------------------------------------
# Stub clients (write-guarded)
# ---------------------------------------------------------------------------

_DDB_WRITE_METHODS = frozenset({
    "put_item", "update_item", "delete_item", "batch_write_item",
    "transact_write_items", "execute_statement", "execute_transaction",
})

_S3_WRITE_METHODS = frozenset({
    "put_object", "delete_object", "copy_object",
    "create_multipart_upload", "complete_multipart_upload",
    "upload_part", "abort_multipart_upload",
})

_CFN_WRITE_METHODS = frozenset({
    "create_stack", "update_stack", "delete_stack",
    "create_change_set", "execute_change_set", "delete_change_set",
})


class _StubDdbClient:
    """Write-guarded DDB client stub.

    Dispatches scan() by TableName substring:
      - 'campaigns'      → campaigns_items
      - 'signal-catalog' → catalog_items
    Raises AssertionError on any write method call.
    """

    def __init__(self, campaigns_items: list, catalog_items: list):
        self._campaigns = campaigns_items
        self._catalog = catalog_items

    def scan(self, *, TableName: str, ExclusiveStartKey=None, **kwargs):
        if "campaigns" in TableName:
            items = self._campaigns
        elif "signal-catalog" in TableName:
            items = self._catalog
        else:
            items = []
        # Return all items in one page (no pagination in unit tests).
        return {"Items": items, "Count": len(items)}

    def __getattr__(self, name: str):
        if name in _DDB_WRITE_METHODS:
            raise AssertionError(
                f"write method '{name}' called on DDB client — preflight must be read-only"
            )
        raise AttributeError(name)


class _StubS3Client:
    """Write-guarded S3 client stub."""

    def get_object(self, *, Bucket: str, Key: str, **kwargs):
        import io
        return {"Body": io.BytesIO(b"")}  # not called when manifest_signal_ids provided

    def __getattr__(self, name: str):
        if name in _S3_WRITE_METHODS:
            raise AssertionError(
                f"write method '{name}' called on S3 client — preflight must be read-only"
            )
        raise AttributeError(name)


class _StubCfnClient:
    """Write-guarded CFN client stub."""

    def describe_stacks(self, *, StackName: str, **kwargs):
        return {"Stacks": [{"Outputs": [
            {"OutputKey": "FlinkJarBucketOutput", "OutputValue": "cms-stub-flink-bucket"}
        ]}]}

    def __getattr__(self, name: str):
        if name in _CFN_WRITE_METHODS:
            raise AssertionError(
                f"write method '{name}' called on CFN client — preflight must be read-only"
            )
        raise AttributeError(name)


# ---------------------------------------------------------------------------
# DDB wire-format helpers
# ---------------------------------------------------------------------------

def _s(v: str) -> dict:
    return {"S": v}

def _n(v) -> dict:
    return {"N": str(v)}

def _l(items: list) -> dict:
    return {"L": items}

def _m(d: dict) -> dict:
    return {"M": d}

def _bool(v: bool) -> dict:
    return {"BOOL": v}


def _time_based_row(
    campaign_id: str,
    campaign_name: str,
    status: str,
    target_arn: str,
    period_ms: int = 10_000,
    signal_ids: list = None,
) -> dict:
    """Build a minimal TIME_BASED DDB wire-format campaign row."""
    if signal_ids is None:
        signal_ids = [1, 2]
    scheme = _m({
        "type": _s("TIME_BASED"),
        "periodMs": _n(period_ms),
    })
    signals = _l([_n(i) for i in signal_ids])
    return {
        "campaignId": _s(campaign_id),
        "campaignName": _s(campaign_name),
        "status": _s(status),
        "targetArn": _s(target_arn),
        "collectionScheme": scheme,
        "signalsToCollect": signals,
        "decoderManifestId": _s("cms-fleet-v3"),
    }


def _catalog_item(signal_id: int) -> dict:
    return {"signal_id": _n(signal_id)}


# ---------------------------------------------------------------------------
# Signal ID sets used across tests
# ---------------------------------------------------------------------------

# Manifest contains IDs 1, 2, 3; catalog contains 1, 2, 3, 4 (4 is undecodable).
_MANIFEST_IDS = frozenset({1, 2, 3})
_CATALOG_IDS_WIRE = [_catalog_item(i) for i in [1, 2, 3, 4]]


def _make_clients(campaigns_rows, catalog_rows=None):
    if catalog_rows is None:
        catalog_rows = _CATALOG_IDS_WIRE
    return _StubDdbClient(campaigns_rows, catalog_rows), _StubS3Client(), _StubCfnClient()


# ---------------------------------------------------------------------------
# Paginated DDB stub — returns multiple pages of scan results
# ---------------------------------------------------------------------------

class _PaginatedStubDdbClient:
    """Write-guarded DDB stub that serves scan results in multiple pages.

    ``campaigns_pages`` and ``catalog_pages`` are each a list of item-lists,
    one list per page.  The first call returns page[0] with a ``LastEvaluatedKey``;
    the last call returns the final page without one.
    """

    def __init__(self, campaigns_pages: list, catalog_pages: list):
        self._pages = {
            "campaigns": campaigns_pages,
            "signal-catalog": catalog_pages,
        }
        self._calls: dict = {"campaigns": 0, "signal-catalog": 0}

    def scan(self, *, TableName: str, ExclusiveStartKey=None, **kwargs):
        table_key = next(
            (k for k in self._pages if k in TableName),
            None,
        )
        if table_key is None:
            return {"Items": [], "Count": 0}
        pages = self._pages[table_key]
        call_num = self._calls[table_key]
        self._calls[table_key] += 1
        if call_num >= len(pages):
            return {"Items": [], "Count": 0}
        page_items = pages[call_num]
        is_last = call_num >= len(pages) - 1
        result: dict = {"Items": page_items, "Count": len(page_items)}
        if not is_last:
            result["LastEvaluatedKey"] = {"pk": {"S": f"cursor_{call_num}"}}
        return result

    def __getattr__(self, name: str):
        if name in _DDB_WRITE_METHODS:
            raise AssertionError(
                f"write method '{name}' called on DDB client — preflight must be read-only"
            )
        raise AttributeError(name)


# ---------------------------------------------------------------------------
# S3 stub that returns a serialized manifest binary
# ---------------------------------------------------------------------------

class _StubS3ClientWithManifest:
    """Write-guarded S3 stub; get_object returns a serialized DecoderManifest."""

    def __init__(self, manifest_bytes: bytes):
        self._bytes = manifest_bytes

    def get_object(self, *, Bucket: str, Key: str, **kwargs):
        import io
        return {"Body": io.BytesIO(self._bytes)}

    def __getattr__(self, name: str):
        if name in _S3_WRITE_METHODS:
            raise AssertionError(
                f"write method '{name}' called on S3 client — preflight must be read-only"
            )
        raise AttributeError(name)


def _make_manifest_bytes(can_signal_ids=(), custom_signal_ids=(), sync_id: str = "") -> bytes:
    """Serialize a DecoderManifest with given CAN and custom-decoding signal IDs."""
    m = _dm_pb2.DecoderManifest()
    m.sync_id = sync_id
    for sid in can_signal_ids:
        s = m.can_signals.add()
        s.signal_id = sid
    for sid in custom_signal_ids:
        cs = m.custom_decoding_signals.add()
        cs.signal_id = sid
    return m.SerializeToString()


# ---------------------------------------------------------------------------
# 1. Clean rows → exit 0
# ---------------------------------------------------------------------------

def test_clean_rows_exit_0(capsys):
    rows = [
        _time_based_row("c1", "gps", "RUNNING", "vehicle:VIN1", signal_ids=[1, 2]),
        _time_based_row("c2", "gps", "RUNNING", "vehicle:VIN2", signal_ids=[2, 3]),
    ]
    ddb, s3, cfn = _make_clients(rows)
    rc = run_preflight(
        stage="stub",
        region="us-west-2",
        ddb_client=ddb,
        s3_client=s3,
        cfn_client=cfn,
        manifest_signal_ids=_MANIFEST_IDS,
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "PREFLIGHT PASS" in out
    assert "REFUSED" not in out


# ---------------------------------------------------------------------------
# 2. RUNNING row with SIGNALS_EMPTY → exit 2
# ---------------------------------------------------------------------------

def test_running_row_refused_exit_2(capsys):
    empty_row = {
        "campaignId": _s("c-empty"),
        "campaignName": _s("bad-campaign"),
        "status": _s("RUNNING"),
        "targetArn": _s("vehicle:VIN3"),
        "collectionScheme": _m({"type": _s("TIME_BASED"), "periodMs": _n(10_000)}),
        "signalsToCollect": _l([]),  # empty list → SIGNALS_EMPTY
        "decoderManifestId": _s("cms-fleet-v3"),
    }
    ddb, s3, cfn = _make_clients([empty_row])
    rc = run_preflight(
        stage="stub",
        region="us-west-2",
        ddb_client=ddb,
        s3_client=s3,
        cfn_client=cfn,
        manifest_signal_ids=_MANIFEST_IDS,
    )
    assert rc == 2
    out = capsys.readouterr().out
    assert "REFUSED" in out
    assert "c-empty" in out


# ---------------------------------------------------------------------------
# 3. Template row with TYPE_UNKNOWN → exit 2
# ---------------------------------------------------------------------------

def test_template_row_refused_exit_2(capsys):
    bad_template = {
        "campaignId": _s("tpl-bad"),
        "campaignName": _s("bad-template"),
        "status": _s("ACTIVE"),
        "targetArn": _s("template:bad-template"),
        "collectionScheme": _m({"type": _s("UNKNOWN_TYPE")}),
        "signalsToCollect": _l([_n(1)]),
        "decoderManifestId": _s("cms-fleet-v3"),
    }
    ddb, s3, cfn = _make_clients([bad_template])
    rc = run_preflight(
        stage="stub",
        region="us-west-2",
        ddb_client=ddb,
        s3_client=s3,
        cfn_client=cfn,
        manifest_signal_ids=_MANIFEST_IDS,
    )
    assert rc == 2
    out = capsys.readouterr().out
    assert "REFUSED" in out
    assert "tpl-bad" in out


# ---------------------------------------------------------------------------
# 4. Undecodable signals (catalog not manifest) → exit 0 with warning
# ---------------------------------------------------------------------------

def test_undecodable_signals_exit_0_with_warning(capsys):
    # Signal ID 4 is in catalog but not in manifest.
    row = _time_based_row("c-undec", "gps-undec", "RUNNING", "vehicle:VIN4",
                          signal_ids=[1, 4])
    ddb, s3, cfn = _make_clients([row])
    rc = run_preflight(
        stage="stub",
        region="us-west-2",
        ddb_client=ddb,
        s3_client=s3,
        cfn_client=cfn,
        manifest_signal_ids=_MANIFEST_IDS,
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "undecodable" in out.lower()
    assert "REFUSED" not in out


# ---------------------------------------------------------------------------
# 5. Non-RUNNING non-template refused row → exit 0 (not counted as refusal)
# ---------------------------------------------------------------------------

def test_suspended_all_row_refused_not_counted(capsys):
    # A SUSPENDED all row with SIGNALS_EMPTY: not RUNNING, not template → exit 0.
    suspended_all = {
        "campaignId": _s("c-susp-all"),
        "campaignName": _s("gps-30s"),
        "status": _s("SUSPENDED"),
        "targetArn": _s("all"),
        "collectionScheme": _m({"type": _s("TIME_BASED"), "periodMs": _n(30_000)}),
        "signalsToCollect": _l([]),  # SIGNALS_EMPTY — but SUSPENDED + all, not counted
        "decoderManifestId": _s("cms-fleet-v3"),
    }
    ddb, s3, cfn = _make_clients([suspended_all])
    rc = run_preflight(
        stage="stub",
        region="us-west-2",
        ddb_client=ddb,
        s3_client=s3,
        cfn_client=cfn,
        manifest_signal_ids=_MANIFEST_IDS,
    )
    # Exit 0: the refused row is SUSPENDED+all, not RUNNING and not a template.
    assert rc == 0


# ---------------------------------------------------------------------------
# 6. Write guard: DDB scan does not trigger any write method
# ---------------------------------------------------------------------------

def test_no_write_method_called(capsys):
    """run_preflight never calls a write method on the DDB client."""
    rows = [_time_based_row("c3", "gps", "RUNNING", "vehicle:VIN5", signal_ids=[1])]
    ddb, s3, cfn = _make_clients(rows)
    # If run_preflight accidentally calls e.g. ddb.put_item(), the stub raises.
    rc = run_preflight(
        stage="stub",
        region="us-west-2",
        ddb_client=ddb,
        s3_client=s3,
        cfn_client=cfn,
        manifest_signal_ids=_MANIFEST_IDS,
    )
    assert rc == 0  # no write triggered; if one were, the AssertionError would surface here

def test_write_guard_itself_raises():
    """The DDB write guard does raise, so test_no_write_method_called is meaningful."""
    ddb = _StubDdbClient([], [])
    with pytest.raises(AssertionError, match="write method"):
        ddb.put_item(TableName="t", Item={"pk": {"S": "v"}})


# ---------------------------------------------------------------------------
# 7. out_dir: writes rows.json and manifest_ids.txt
# ---------------------------------------------------------------------------

def test_out_dir_writes_files(tmp_path, capsys):
    rows = [_time_based_row("c4", "gps", "RUNNING", "vehicle:VIN6", signal_ids=[1, 2])]
    ddb, s3, cfn = _make_clients(rows)
    _SYNC_ID = "cms-fleet-v3@d709385d19c5"
    rc = run_preflight(
        stage="stub",
        region="us-west-2",
        ddb_client=ddb,
        s3_client=s3,
        cfn_client=cfn,
        manifest_signal_ids=frozenset({1, 2, 3}),
        manifest_sync_id=_SYNC_ID,
        out_dir=str(tmp_path),
    )
    assert rc == 0

    # rows.json: {"Items": [<wire-format row>]}
    rows_path = tmp_path / "rows.json"
    assert rows_path.exists()
    data = json.loads(rows_path.read_text())
    assert "Items" in data
    assert len(data["Items"]) == 1
    assert data["Items"][0]["campaignId"]["S"] == "c4"

    # manifest_ids.txt: manifest sync ID as first token, then space-separated integer IDs.
    # MUTANT: "Python omits the sync-ID line" — write only integers; first token is an int,
    # not the sync ID string; assertion on tokens[0] == _SYNC_ID fails (caught).
    ids_path = tmp_path / "manifest_ids.txt"
    assert ids_path.exists()
    ids_text = ids_path.read_text().strip()
    tokens = ids_text.split()
    assert len(tokens) >= 2, f"manifest_ids.txt must have sync ID + integers, got: {ids_text!r}"
    assert tokens[0] == _SYNC_ID, (
        f"First token must be the manifest sync ID {_SYNC_ID!r}, got {tokens[0]!r}"
    )
    ids_parsed = {int(x) for x in tokens[1:]}
    assert ids_parsed == {1, 2, 3}

    # mvn command is printed
    out = capsys.readouterr().out
    assert "CampaignSchemeValidatorLiveRowsTest" in out
    assert str(rows_path) in out
    assert str(ids_path) in out

    # Assert that LIVE_ROWS_FILE and LIVE_MANIFEST_IDS_FILE come AFTER 'cd modules/flink'
    # on the same line.  The old incorrect format set them before cd, which made them
    # visible only to cd, not to mvn (bash/zsh semantics).
    env_lines = [line for line in out.splitlines() if "LIVE_ROWS_FILE=" in line]
    assert len(env_lines) == 1, f"Expected exactly one line with LIVE_ROWS_FILE=, got: {env_lines}"
    env_line = env_lines[0]
    assert "cd modules/flink" in env_line, (
        "LIVE_ROWS_FILE must appear on the same line as 'cd modules/flink'"
    )
    assert env_line.index("cd modules/flink") < env_line.index("LIVE_ROWS_FILE="), (
        "LIVE_ROWS_FILE must appear AFTER 'cd modules/flink' (env vars set for mvn, not cd)"
    )


# ---------------------------------------------------------------------------
# 8. Duplicate signal IDs: warned and deduplicated, not refused
# ---------------------------------------------------------------------------

def test_duplicate_signals_warned_not_refused(capsys):
    # 7 duplicates in cms-fleet-gps-10s shape (IDs 1,1,2,2,3,3,1 → deduped to 1,2,3).
    row = _time_based_row("c-dup", "gps-10s", "RUNNING", "vehicle:VIN7",
                          signal_ids=[1, 1, 2, 2, 3, 3, 1])
    ddb, s3, cfn = _make_clients([row])
    rc = run_preflight(
        stage="stub",
        region="us-west-2",
        ddb_client=ddb,
        s3_client=s3,
        cfn_client=cfn,
        manifest_signal_ids=_MANIFEST_IDS,
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "REFUSED" not in out


# ---------------------------------------------------------------------------
# 9. A condition signal that is not collected is accepted (2a builds it as condition-only)
# ---------------------------------------------------------------------------

def test_condition_signal_not_collected_accepted(capsys):
    """Spec 2a lifts stage 1's refusal: the builder adds an uncollected condition signal as condition-only (D3)."""
    # signal 2 is the condition signal; collected only signal 1.
    row = {
        "campaignId": _s("c-cond"),
        "campaignName": _s("cond-campaign"),
        "status": _s("RUNNING"),
        "targetArn": _s("vehicle:VIN8"),
        "collectionScheme": _m({
            "type": _s("CONDITION_BASED"),
            "conditionExpression": _s("signal(2) > 0"),
            "triggerMode": _s("RISING_EDGE"),
            "minimumIntervalMs": _n(1000),
        }),
        "signalsToCollect": _l([_n(1)]),  # 2 not collected
        "decoderManifestId": _s("cms-fleet-v3"),
    }
    ddb, s3, cfn = _make_clients([row])
    rc = run_preflight(
        stage="stub",
        region="us-west-2",
        ddb_client=ddb,
        s3_client=s3,
        cfn_client=cfn,
        manifest_signal_ids=frozenset({1, 2, 3}),
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "CONDITION_SIGNAL_NOT_COLLECTED" not in out


# ---------------------------------------------------------------------------
# 10. S3 manifest path with custom-decoding signal (catches P3)
# ---------------------------------------------------------------------------

def test_s3_manifest_with_custom_signal(capsys):
    """Manifest loaded from S3 (CAN=1, custom=901); signal 901 must be counted decodable.

    Catches P3: if _load_manifest_signal_ids omits custom-decoding IDs, signal 901
    is not in manifest_signal_ids → validator reports it undecodable → test's
    assertion of no warnings fails.
    """
    manifest_bytes = _make_manifest_bytes(
        can_signal_ids=[1],
        custom_signal_ids=[901],
        sync_id="cms-fleet-v3@abc123def456",
    )
    s3 = _StubS3ClientWithManifest(manifest_bytes)
    catalog_items = [_catalog_item(1), _catalog_item(901)]
    # Row using only the custom-decoding signal 901
    row = _time_based_row("c-custom", "gps-custom", "RUNNING", "vehicle:VIN9", signal_ids=[901])
    ddb = _StubDdbClient([row], catalog_items)
    cfn = _StubCfnClient()

    rc = run_preflight(
        stage="stub",
        region="us-west-2",
        ddb_client=ddb,
        s3_client=s3,
        cfn_client=cfn,
        dm_pb2=_dm_pb2,
        # manifest_signal_ids not provided → loaded from S3
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "REFUSED" not in out
    assert "Undecodable-signal warnings" not in out, (
        "Signal 901 is a custom-decoding ID and should be decodable, not undecodable. "
        "If this fails with P3 applied (custom IDs not counted), the mutant is caught."
    )


# ---------------------------------------------------------------------------
# 11. Paginated catalog scan (catches P7)
# ---------------------------------------------------------------------------

def test_paginated_catalog_scan(capsys):
    """Catalog spans two pages; signal on page 2 must be found by the scan.

    Catches P7: if the catalog scan reads only page 1, signal 2 (on page 2) is
    absent from catalog_signal_ids.  Signal 2 is also not in the manifest (only
    signal 1 is), so the validator raises SIGNAL_UNKNOWN (not just undecodable).
    With both catalog pages scanned, signal 2 IS in catalog but not manifest →
    undecodable warning only → exit 0.
    """
    # Manifest has only signal 1; signal 2 is catalog-only (page 2).
    # With full catalog: in_catalog=True, in_manifest=False → undecodable warning, exit 0.
    # With P7 (one page): in_catalog=False, in_manifest=False → SIGNAL_UNKNOWN, exit 2.
    catalog_page1 = [_catalog_item(1)]
    catalog_page2 = [_catalog_item(2)]
    # Row uses signal 2, which is in catalog page 2 but NOT in manifest
    row = _time_based_row("c-pcat", "gps-pcat", "RUNNING", "vehicle:VINA", signal_ids=[1, 2])
    ddb = _PaginatedStubDdbClient(
        campaigns_pages=[[row]],
        catalog_pages=[catalog_page1, catalog_page2],
    )
    rc = run_preflight(
        stage="stub",
        region="us-west-2",
        ddb_client=ddb,
        manifest_signal_ids=frozenset({1}),  # only signal 1; signal 2 is catalog-only
    )
    # Both catalog pages found: signal 2 in catalog but not manifest → undecodable warning, exit 0
    assert rc == 0
    out = capsys.readouterr().out
    assert "REFUSED" not in out
    assert "SIGNAL_UNKNOWN" not in out


# ---------------------------------------------------------------------------
# 12. Paginated campaign scan (catches P2)
# ---------------------------------------------------------------------------

def test_paginated_campaign_scan(capsys):
    """Campaign scan spans two pages; a refused row on page 2 must be counted.

    Catches P2: if the campaign scan reads only page 1, the SIGNALS_EMPTY row
    on page 2 is never validated → no refusal → exit 0.
    With both pages, the refused row raises exit 2.
    """
    catalog_items = [_catalog_item(1)]
    row_page1 = _time_based_row("c-p1", "gps-p1", "RUNNING", "vehicle:VINB", signal_ids=[1])
    row_page2 = {
        "campaignId": _s("c-p2-empty"),
        "campaignName": _s("gps-p2"),
        "status": _s("RUNNING"),
        "targetArn": _s("vehicle:VINC"),
        "collectionScheme": _m({"type": _s("TIME_BASED"), "periodMs": _n(10_000)}),
        "signalsToCollect": _l([]),  # SIGNALS_EMPTY
        "decoderManifestId": _s("cms-fleet-v3"),
    }
    ddb = _PaginatedStubDdbClient(
        campaigns_pages=[[row_page1], [row_page2]],
        catalog_pages=[[catalog_items[0]]],
    )
    rc = run_preflight(
        stage="stub",
        region="us-west-2",
        ddb_client=ddb,
        manifest_signal_ids=frozenset({1}),
    )
    assert rc == 2
    out = capsys.readouterr().out
    assert "c-p2-empty" in out


# ---------------------------------------------------------------------------
# 13. Bad signalsToFetch entry → FETCH_SIGNAL_UNDECODABLE (catches P6)
# ---------------------------------------------------------------------------

def test_bad_fetch_signal_refused(capsys):
    """A RUNNING row with a signalsToFetch signal not in the manifest is refused.

    Catches P6: if signalsToFetch is not passed to validate_campaign_content,
    the FETCH_SIGNAL_UNDECODABLE check is skipped → exit 0.
    With the check, the bad fetch entry causes exit 2.
    """
    # Signal 99 is not in manifest_signal_ids={1}
    fetch_entry = _m({
        "signalId": _n(99),
        "functionName": _s("MY_FUNC"),
        "params": _l([]),
    })
    row = {
        "campaignId": _s("c-fetch"),
        "campaignName": _s("gps-fetch"),
        "status": _s("RUNNING"),
        "targetArn": _s("vehicle:VIND"),
        "collectionScheme": _m({"type": _s("TIME_BASED"), "periodMs": _n(10_000)}),
        "signalsToCollect": _l([_n(1)]),
        "signalsToFetch": _l([fetch_entry]),
        "decoderManifestId": _s("cms-fleet-v3"),
    }
    ddb, s3, cfn = _make_clients([row])
    rc = run_preflight(
        stage="stub",
        region="us-west-2",
        ddb_client=ddb,
        s3_client=s3,
        cfn_client=cfn,
        manifest_signal_ids=frozenset({1}),  # 99 is not in the manifest
    )
    assert rc == 2
    out = capsys.readouterr().out
    assert "FETCH_SIGNAL_UNDECODABLE" in out


# ---------------------------------------------------------------------------
# 14. MANIFEST_MISMATCH: row's decoderManifestId base differs from binary
# ---------------------------------------------------------------------------

def test_manifest_mismatch_refused(capsys):
    """A RUNNING row whose decoderManifestId base name != binary base is refused."""
    # Binary sync_id "cms-fleet-v3@abc123def456" → base "cms-fleet-v3"
    # Row decoderManifestId "cms-fleet-v1" → base "cms-fleet-v1" → MISMATCH
    row = {
        "campaignId": _s("c-mm"),
        "campaignName": _s("gps-mm"),
        "status": _s("RUNNING"),
        "targetArn": _s("vehicle:VINE"),
        "collectionScheme": _m({"type": _s("TIME_BASED"), "periodMs": _n(10_000)}),
        "signalsToCollect": _l([_n(1)]),
        "decoderManifestId": _s("cms-fleet-v1"),  # wrong base
    }
    ddb, s3, cfn = _make_clients([row])
    rc = run_preflight(
        stage="stub",
        region="us-west-2",
        ddb_client=ddb,
        s3_client=s3,
        cfn_client=cfn,
        manifest_signal_ids=_MANIFEST_IDS,
        manifest_sync_id="cms-fleet-v3@abc123def456",
    )
    assert rc == 2
    out = capsys.readouterr().out
    assert "LEGACY_MANIFEST_ID" in out
    assert "c-mm" in out


def test_manifest_mismatch_same_base_ok(capsys):
    """A RUNNING row whose decoderManifestId base equals the binary base passes."""
    # _time_based_row sets decoderManifestId = "cms-fleet-v3" → base "cms-fleet-v3" → matches
    row = _time_based_row("c-mm-ok", "gps-mm-ok", "RUNNING", "vehicle:VINF", signal_ids=[1])
    ddb, s3, cfn = _make_clients([row])
    rc = run_preflight(
        stage="stub",
        region="us-west-2",
        ddb_client=ddb,
        s3_client=s3,
        cfn_client=cfn,
        manifest_signal_ids=_MANIFEST_IDS,
        manifest_sync_id="cms-fleet-v3@abc123def456",
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "MANIFEST_MISMATCH" not in out


def test_manifest_mismatch_versioned_row_id_refused(capsys):
    """A RUNNING row naming a versioned manifest ID is NOT_SENT in Java (raw value vs binary base), so refused."""
    row = {
        "campaignId": _s("c-mm-ver"),
        "campaignName": _s("gps-mm-ver"),
        "status": _s("RUNNING"),
        "targetArn": _s("vehicle:VING"),
        "collectionScheme": _m({"type": _s("TIME_BASED"), "periodMs": _n(10_000)}),
        "signalsToCollect": _l([_n(1)]),
        "decoderManifestId": _s("cms-fleet-v3@oldversionhash"),  # old version, same base
    }
    ddb, s3, cfn = _make_clients([row])
    rc = run_preflight(
        stage="stub",
        region="us-west-2",
        ddb_client=ddb,
        s3_client=s3,
        cfn_client=cfn,
        manifest_signal_ids=_MANIFEST_IDS,
        manifest_sync_id="cms-fleet-v3@abc123def456",
    )
    assert rc == 2


# ---------------------------------------------------------------------------
# 15. DUPLICATE: same (name, targetArn) pair
# ---------------------------------------------------------------------------

def test_duplicate_same_target_refused(capsys):
    """Two RUNNING rows with identical (campaignName, targetArn): loser is DUPLICATE."""
    row1 = _time_based_row("c-dup-a", "gps-dup", "RUNNING", "vehicle:VINH", signal_ids=[1])
    row2 = _time_based_row("c-dup-b", "gps-dup", "RUNNING", "vehicle:VINH", signal_ids=[1])
    # "c-dup-a" < "c-dup-b" → c-dup-a wins, c-dup-b is the DUPLICATE loser
    ddb, s3, cfn = _make_clients([row1, row2])
    rc = run_preflight(
        stage="stub",
        region="us-west-2",
        ddb_client=ddb,
        s3_client=s3,
        cfn_client=cfn,
        manifest_signal_ids=_MANIFEST_IDS,
        manifest_sync_id="cms-fleet-v3@abc123def456",
    )
    assert rc == 2
    out = capsys.readouterr().out
    assert "DUPLICATE" in out
    assert "c-dup-b" in out


def test_duplicate_different_vins_not_flagged(capsys):
    """Two RUNNING rows with the same campaignName but different VINs are not duplicates."""
    row1 = _time_based_row("c-nod-a", "gps-nod", "RUNNING", "vehicle:VIN11", signal_ids=[1])
    row2 = _time_based_row("c-nod-b", "gps-nod", "RUNNING", "vehicle:VIN12", signal_ids=[1])
    ddb, s3, cfn = _make_clients([row1, row2])
    rc = run_preflight(
        stage="stub",
        region="us-west-2",
        ddb_client=ddb,
        s3_client=s3,
        cfn_client=cfn,
        manifest_signal_ids=_MANIFEST_IDS,
        manifest_sync_id="cms-fleet-v3@abc123def456",
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "DUPLICATE" not in out


def test_duplicate_vehicle_beats_all(capsys):
    """vehicle:{vin} row beats an all row of the same campaignName for that VIN."""
    row_all = _time_based_row("c-va-all", "gps-va", "RUNNING", "all", signal_ids=[1])
    row_veh = _time_based_row("c-va-veh", "gps-va", "RUNNING", "vehicle:VINI", signal_ids=[1])
    # row_all is a DUPLICATE loser for VINI (vehicle:{vin} beats all)
    ddb, s3, cfn = _make_clients([row_all, row_veh])
    rc = run_preflight(
        stage="stub",
        region="us-west-2",
        ddb_client=ddb,
        s3_client=s3,
        cfn_client=cfn,
        manifest_signal_ids=_MANIFEST_IDS,
        manifest_sync_id="cms-fleet-v3@abc123def456",
    )
    assert rc == 2
    out = capsys.readouterr().out
    assert "DUPLICATE" in out
    assert "c-va-all" in out


# ---------------------------------------------------------------------------
# T5.2a — MUST 1: campaign_name and string_signal_ids passed to validator
# ---------------------------------------------------------------------------

def _snf_row(campaign_id: str, campaign_name: str, status: str, target_arn: str) -> dict:
    """DDB wire-format S&F row with one minimal dataPartition (store_and_forward feature)."""
    return {
        "campaignId": _s(campaign_id),
        "campaignName": _s(campaign_name),
        "status": _s(status),
        "targetArn": _s(target_arn),
        "collectionScheme": _m({
            "type": _s("TIME_BASED"),
            "periodMs": _n(10_000),
            "dataPartitions": _l([_m({
                "id": _s("part-1"),
                "storageOptions": _m({
                    "storageLocation": _s("loc-1"),
                    "maximumSize": _m({"unit": _s("MB"), "value": _n(100)}),
                    "minimumTimeToLive": _m({"unit": _s("HOURS"), "value": _n(1)}),
                }),
                "uploadOptions": _m({"expression": _s("signal(1) > 0")}),
            })]),
        }),
        "signalsToCollect": _l([_n(1)]),
        "decoderManifestId": _s("cms-fleet-v3"),
    }


def test_campaign_name_passed_mutant_m_c1(capsys):
    """M-C1: run_preflight passes campaignName (or campaignId for templates) to validator.

    With store_and_forward enabled, an S&F row with a valid campaignName must pass
    validation.  Mutant: drop campaign_name= from validate_campaign_content call →
    PARTITION_NAME_INVALID → exit 2 (caught).
    """
    import campaign_validation as _cv
    # Patch the agent config cache so store_and_forward is enabled for this test.
    _orig = _cv._AGENT_CFG
    _cv._AGENT_CFG = {
        "features": {
            "custom_function_examples": False,
            "named_signal_interface": False,
            "store_and_forward": True,
        },
        "store_and_forward": {
            "max_partition_bytes": 104857600,
            "max_car_bytes": 524288000,
            "forward_records_per_s": 10,
            "max_time_to_live_seconds": 2592000,  # Group 8T: without the cap every TTL is refused
        },
    }
    try:
        # "m1valid" matches [A-Za-z0-9][A-Za-z0-9_.:-]* so the name is valid.
        row = _snf_row("c-m1", "m1valid", "RUNNING", "vehicle:VINJ")
        ddb, s3, cfn = _make_clients([row])
        rc = run_preflight(
            stage="stub",
            region="us-west-2",
            ddb_client=ddb,
            manifest_signal_ids=frozenset({1, 2, 3}),
        )
        # campaign_name="m1valid" is valid → no PARTITION_NAME_INVALID → pass
        assert rc == 0
        out = capsys.readouterr().out
        assert "PARTITION_NAME_INVALID" not in out
    finally:
        _cv._AGENT_CFG = _orig


# ---------------------------------------------------------------------------
# T5.2a — MUST 1: string_signal_ids passed to validator (mutant M-C2)
# ---------------------------------------------------------------------------

def test_string_signal_ids_passed_mutant_m_c2(capsys):
    """M-C2: run_preflight passes string_signal_ids to validate_campaign_content.

    A STRING signal (ID 999) used in a CONDITION_BASED row's conditionExpression
    must be refused with CONDITION_SIGNAL_STRING.
    Mutant: drop string_signal_ids= (use frozenset()) → condition accepted → exit 0 (caught).
    """
    string_id = 999
    row = {
        "campaignId": _s("c-str"),
        "campaignName": _s("string-cond"),
        "status": _s("RUNNING"),
        "targetArn": _s("vehicle:VINSTR"),
        "collectionScheme": _m({
            "type": _s("CONDITION_BASED"),
            "conditionExpression": _s(f"signal({string_id}) > 0"),
            "triggerMode": _s("RISING_EDGE"),
            "minimumIntervalMs": _n(1000),
        }),
        "signalsToCollect": _l([_n(1), _n(string_id)]),
        "decoderManifestId": _s("cms-fleet-v3"),
    }
    catalog = [_catalog_item(1), _catalog_item(string_id)]
    ddb = _StubDdbClient([row], catalog)
    rc = run_preflight(
        stage="stub",
        region="us-west-2",
        ddb_client=ddb,
        manifest_signal_ids=frozenset({1, string_id}),   # 999 is in manifest
        string_signal_ids=frozenset({string_id}),         # 999 is STRING
    )
    assert rc == 2
    out = capsys.readouterr().out
    assert "CONDITION_SIGNAL_STRING" in out


# ---------------------------------------------------------------------------
# T5.2a — MUST 2: gated-feature report lists partitions (mutant M-C3)
# ---------------------------------------------------------------------------

def test_gated_feature_report_mutant_m_c3(capsys):
    """M-C3: gated-feature report must include rows that use dataPartitions.

    An S&F row (with dataPartitions) must appear in the gated-feature report.
    Mutant: remove dataPartitions detection from _detect_gated_features →
    report empty → assertion on 'store_and_forward' in output fails (caught).
    """
    row = _snf_row("c-m3", "m3sf", "RUNNING", "vehicle:VINK")
    ddb, s3, cfn = _make_clients([row])
    # Exit code will be 2 because store_and_forward=false in fwe_agent.json
    # (FEATURE_STORE_AND_FORWARD), but the gated-feature section is printed regardless.
    _rc = run_preflight(
        stage="stub",
        region="us-west-2",
        ddb_client=ddb,
        manifest_signal_ids=frozenset({1, 2, 3}),
    )
    out = capsys.readouterr().out
    # The row's campaignId must appear in the gated-feature section
    assert "c-m3" in out, "campaignId must appear in gated-feature report"
    # The feature name must appear
    assert "store_and_forward" in out, "feature 'store_and_forward' must appear in report"
    # Gated-feature header must be present
    assert "Gated-feature usage" in out, "gated-feature section header must be printed"


# ---------------------------------------------------------------------------
# T5.2a — MUST 3: out_dir writes string_ids.txt + features.json; mvn env vars
# ---------------------------------------------------------------------------

def test_out_dir_writes_string_ids_and_features_json(tmp_path, capsys):
    """MUST 3: --out-dir writes string_ids.txt and features.json; mvn command includes
    LIVE_STRING_IDS_FILE= and LIVE_FEATURES_FILE=.
    """
    rows = [_time_based_row("c5", "gps5", "RUNNING", "vehicle:VINL", signal_ids=[1, 2])]
    ddb, s3, cfn = _make_clients(rows)
    rc = run_preflight(
        stage="stub",
        region="us-west-2",
        ddb_client=ddb,
        manifest_signal_ids=frozenset({1, 2, 3}),
        string_signal_ids=frozenset({3}),   # signal 3 is STRING
        manifest_sync_id="cms-fleet-v3@abc123def456",
        out_dir=str(tmp_path),
    )
    assert rc == 0

    # string_ids.txt: space-separated STRING IDs
    sids_path = tmp_path / "string_ids.txt"
    assert sids_path.exists(), "string_ids.txt must be written to out_dir"
    sids_text = sids_path.read_text().strip()
    assert sids_text == "3", f"string_ids.txt must contain '3', got {sids_text!r}"

    # features.json: must have 'features' and 'store_and_forward' keys
    feat_path = tmp_path / "features.json"
    assert feat_path.exists(), "features.json must be written to out_dir"
    feat_data = json.loads(feat_path.read_text())
    assert "features" in feat_data, "features.json must contain 'features' key"
    assert "store_and_forward" in feat_data, "features.json must contain 'store_and_forward' key"
    assert isinstance(feat_data["features"], dict)
    assert isinstance(feat_data["store_and_forward"], dict)

    out = capsys.readouterr().out

    # mvn command must include the new env vars
    assert "LIVE_STRING_IDS_FILE=" in out
    assert "LIVE_FEATURES_FILE=" in out
    assert str(sids_path) in out
    assert str(feat_path) in out

    # Both new vars must be on the same line as LIVE_ROWS_FILE (one cd line)
    env_lines = [line for line in out.splitlines() if "LIVE_ROWS_FILE=" in line]
    assert len(env_lines) == 1
    env_line = env_lines[0]
    assert "LIVE_STRING_IDS_FILE=" in env_line
    assert "LIVE_FEATURES_FILE=" in env_line


# ---------------------------------------------------------------------------
# FD.1 — MUST 1: unknown sync ID with --out-dir exits non-zero before writing
# ---------------------------------------------------------------------------

def test_out_dir_unknown_sync_id_exits_nonzero(tmp_path, capsys):
    """MUST 1: if manifest sync ID is None, preflight exits non-zero before writing any file.

    Mutant: "Python omits the sync-ID line" — in this test the sync ID is explicitly None,
    so the preflight must refuse to write (exit non-zero, no files created).
    """
    rows = [_time_based_row("c-nosync", "gps-nosync", "RUNNING", "vehicle:VINNOSYNC",
                            signal_ids=[1])]
    ddb, s3, cfn = _make_clients(rows)
    rc = run_preflight(
        stage="stub",
        region="us-west-2",
        ddb_client=ddb,
        manifest_signal_ids=frozenset({1, 2, 3}),
        manifest_sync_id=None,   # unknown — must not write files
        out_dir=str(tmp_path),
    )
    assert rc != 0, "exit non-zero when manifest sync ID is unknown"
    assert not (tmp_path / "manifest_ids.txt").exists(), (
        "manifest_ids.txt must not be written when sync ID is unknown"
    )
    assert not (tmp_path / "rows.json").exists(), (
        "rows.json must not be written when sync ID is unknown"
    )


# ---------------------------------------------------------------------------
# FD.1 — MUST 4: gated-feature report includes row with custom function
# ---------------------------------------------------------------------------

def test_gated_feature_report_custom_function(capsys):
    """A row using a custom function in conditionExpression appears in the gated-feature report.

    # MUTANT: _scheme_uses_custom_functions returns False — custom_function_examples is
    # absent from the gated-feature report; assertion fails (caught).
    """
    # signal(1) is in the manifest; custom_function('abs', signal(1)) uses a custom function.
    row = {
        "campaignId": _s("c-cf"),
        "campaignName": _s("custom-fn-campaign"),
        "status": _s("RUNNING"),
        "targetArn": _s("vehicle:VINCF"),
        "collectionScheme": _m({
            "type": _s("CONDITION_BASED"),
            "conditionExpression": _s("custom_function('abs', signal(1)) > 0"),
            "triggerMode": _s("RISING_EDGE"),
            "minimumIntervalMs": _n(1000),
        }),
        "signalsToCollect": _l([_n(1)]),
        "decoderManifestId": _s("cms-fleet-v3"),
    }
    ddb, s3, cfn = _make_clients([row])
    # Exit code will be 2 because custom_function_examples is off (FEATURE_CUSTOM_FUNCTIONS),
    # but the gated-feature section is printed before that determination.
    _rc = run_preflight(
        stage="stub",
        region="us-west-2",
        ddb_client=ddb,
        manifest_signal_ids=frozenset({1, 2, 3}),
    )
    out = capsys.readouterr().out
    assert "c-cf" in out, "campaignId must appear in gated-feature report"
    assert "custom_function_examples" in out, (
        "feature 'custom_function_examples' must appear in gated-feature report"
    )
    assert "Gated-feature usage" in out, "gated-feature section header must be printed"


def test_gated_feature_report_custom_function_with_non_manifest_signal(capsys):
    """The advisory report still lists a custom function when the row also names a signal outside the manifest
    (that row is refused anyway); review g4-5 cycle 2 Suggestion 2."""
    row = {
        "campaignId": _s("c-cf-nm"),
        "campaignName": _s("custom-fn-non-manifest"),
        "status": _s("RUNNING"),
        "targetArn": _s("vehicle:VINCFNM"),
        "collectionScheme": _m({
            "type": _s("CONDITION_BASED"),
            "conditionExpression": _s("custom_function('abs', signal(77)) > 0"),
            "triggerMode": _s("RISING_EDGE"),
            "minimumIntervalMs": _n(1000),
        }),
        "signalsToCollect": _l([_n(1)]),
        "decoderManifestId": _s("cms-fleet-v3"),
    }
    ddb, s3, cfn = _make_clients([row])
    run_preflight(stage="stub", region="us-west-2", ddb_client=ddb, manifest_signal_ids=frozenset({1, 2, 3}))
    out = capsys.readouterr().out
    assert "Gated-feature usage" in out
    section = out.split("Gated-feature usage", 1)[1]
    assert "c-cf-nm" in section and "custom_function_examples" in section, section


# ---------------------------------------------------------------------------
# T7.1 — Stub resolver helpers
# ---------------------------------------------------------------------------

_RESOLVER_WRITE_METHODS = frozenset({
    "put_item", "update_item", "delete_item", "batch_write_item",
    "put_object", "delete_object", "copy_object",
    "create_stack", "update_stack", "delete_stack",
})


class _StubPreflightResolver:
    """Write-guarded stub for the run_preflight ``resolver`` parameter.

    ``vehicles``:       {vin: modelManifestName|None}
    ``model_refs``:     [(model_name, decoderManifestRef|None)]
    ``pointer_items``:  {base: {"syncId": ..., "s3Key": ...}|None}
    ``s3_objects``:     set of s3Key strings that exist
    ``running_vins``:   set of VINs from running ECS tasks + live tier (default empty)
    ``manifest_items``: {sync_id: {"s3Key": ...}} — MANIFEST items by syncId (W2)
    ``s3_sync_ids``:    {s3Key: sync_id_str} — parsed sync_id per object (W2)
    """

    def __init__(
        self,
        vehicles=None,
        model_refs=None,
        pointer_items=None,
        s3_objects=None,
        running_vins=None,
        manifest_items=None,
        s3_sync_ids=None,
    ):
        self._vehicles = vehicles or {}
        self._model_refs = list(model_refs or [])
        self._pointer_items = pointer_items or {}
        self._s3_objects = set(s3_objects or [])
        self._running_vins_set = set(running_vins or [])
        self._manifest_items = manifest_items or {}
        self._s3_sync_ids = s3_sync_ids or {}

    def active_model_refs(self):
        return self._model_refs

    def vehicle_model_names(self, vins):
        return {vin: self._vehicles.get(vin) for vin in vins}

    def pointer_item(self, base):
        return self._pointer_items.get(base)

    def manifest_item_for_sync_id(self, sync_id):
        return self._manifest_items.get(sync_id)

    def s3_head(self, key):
        return key in self._s3_objects

    def s3_get_sync_id(self, key):
        return self._s3_sync_ids.get(key)

    def running_vins(self):
        return set(self._running_vins_set)

    def __getattr__(self, name):
        if name in _RESOLVER_WRITE_METHODS:
            raise AssertionError(
                f"write method '{name}' called on preflight resolver — must be read-only"
            )
        raise AttributeError(name)


# ---------------------------------------------------------------------------
# T7.1 MUST 1 — per-car D2 resolution; mutant: unpublished ref → itself
# ---------------------------------------------------------------------------

def test_per_car_resolution_summary(capsys):
    """MUST 1: per-car D2 resolution summary printed; counts correct.

    Cars:
      VIN1 (AZIMUTH, meridian ref published)  → Meridian syncId (n_meridian=1)
      VIN2 (WINDROSE, ref not published)       → baseline fallback (n_baseline=1)
      VIN3 (no model in vehicles table)        → baseline fallback (n_baseline=2)

    Mutant: when ref has no pointer, return (ref, None) — unpublished ref
    resolves to itself instead of the baseline.  Then VIN2 is counted as
    n_meridian=2 instead of n_baseline=1 and the summary assertion fails.
    """
    _AZ_REF = "meridian-azimuth-v1"
    _WR_REF = "meridian-windrose-v1"
    _AZ_SYNC = "meridian-azimuth-v1@abc123"
    _BL_SYNC = "cms-fleet-v3@xyz789"

    rows = [
        _time_based_row("c-vin1", "gps", "RUNNING", "vehicle:VIN1", signal_ids=[1]),
        _time_based_row("c-vin2", "gps", "RUNNING", "vehicle:VIN2", signal_ids=[1]),
        _time_based_row("c-vin3", "gps", "RUNNING", "vehicle:VIN3", signal_ids=[1]),
    ]
    ddb, s3, cfn = _make_clients(rows)
    resolver = _StubPreflightResolver(
        vehicles={"VIN1": "AZIMUTH", "VIN2": "WINDROSE"},  # VIN3 absent → no model
        model_refs=[("AZIMUTH", _AZ_REF), ("WINDROSE", _WR_REF)],
        pointer_items={
            _AZ_REF: {"syncId": _AZ_SYNC},
            # _WR_REF absent → not published
            "cms-fleet-v3": {"syncId": _BL_SYNC},
        },
        s3_objects=set(),
    )
    rc = run_preflight(
        stage="stub", region="us-west-2",
        ddb_client=ddb, manifest_signal_ids=frozenset({1}),
        resolver=resolver,
    )
    assert rc == 0
    out = capsys.readouterr().out
    # Summary line format: "resolution: N cars, K on baseline, J on a Meridian manifest"
    assert "resolution: 3 cars" in out, out
    assert "2 on baseline" in out, out
    assert "1 on a Meridian manifest" in out, out
    # VIN2 falls back (ref not published) — fallback reason in output
    assert f"{_WR_REF} not published" in out, out


# ---------------------------------------------------------------------------
# T7.1 — Steering: model row without decoderManifestRef → correct fallback reason
# ---------------------------------------------------------------------------

def test_model_no_decoder_manifest_ref_gives_fallback_reason(capsys):
    """Steering steer-fe16373e: a model row with no decoderManifestRef gives reason
    'model has no decoderManifestRef' (not 'unknown model' or empty).

    Mutant: in _resolve_car_d2, change ``if not ref: return (baseline, reason)``
    to skip the check (fall through to pointer lookup on a None ref) → no fallback
    reason emitted → assertion on 'model has no decoderManifestRef' fails.
    """
    rows = [_time_based_row("c-noref", "gps", "RUNNING", "vehicle:VINNOREF", signal_ids=[1])]
    ddb, s3, cfn = _make_clients(rows)
    resolver = _StubPreflightResolver(
        vehicles={"VINNOREF": "AZIMUTH"},
        model_refs=[("AZIMUTH", None)],   # ACTIVE row, but no decoderManifestRef
        pointer_items={"cms-fleet-v3": {"syncId": "cms-fleet-v3@baseline"}},
        s3_objects=set(),
    )
    rc = run_preflight(
        stage="stub", region="us-west-2",
        ddb_client=ddb, manifest_signal_ids=frozenset({1}),
        resolver=resolver,
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "model has no decoderManifestRef" in out, (
        "Expected fallback reason 'model has no decoderManifestRef' in output; "
        f"got: {out!r}"
    )
    assert "1 on baseline" in out, out
    assert "0 on a Meridian manifest" in out, out


# ---------------------------------------------------------------------------
# T7.1 MUST 2 — D5 legacy ID: pinned row not counted as LEGACY_MANIFEST_ID
# ---------------------------------------------------------------------------

def test_d5_legacy_id_pinned_not_refused(capsys):
    """MUST 2: a row with a legacy decoderManifestId AND restrictToDecoderManifest
    (pinned) is NOT refused with LEGACY_MANIFEST_ID.

    Mutant: ignore ``restrict`` in the D5 verdict — treat every non-baseline
    decoderManifestId as LEGACY_MANIFEST_ID regardless of pin → pinned row is
    refused → assertion that LEGACY_MANIFEST_ID is NOT in output fails (caught).
    """
    pinned_row = {
        "campaignId": _s("c-pin"),
        "campaignName": _s("gps-pin"),
        "status": _s("RUNNING"),
        "targetArn": _s("vehicle:VINPIN"),
        "collectionScheme": _m({"type": _s("TIME_BASED"), "periodMs": _n(10_000)}),
        "signalsToCollect": _l([_n(1)]),
        "decoderManifestId": _s("cms-fleet-v1"),          # legacy value
        "restrictToDecoderManifest": _s("meridian-azimuth-v1"),  # pin present
    }
    unpinned_legacy_row = {
        "campaignId": _s("c-legacy"),
        "campaignName": _s("gps-legacy"),
        "status": _s("RUNNING"),
        "targetArn": _s("vehicle:VINLEGACY"),
        "collectionScheme": _m({"type": _s("TIME_BASED"), "periodMs": _n(10_000)}),
        "signalsToCollect": _l([_n(1)]),
        "decoderManifestId": _s("cms-fleet-v1"),           # legacy, no pin
    }
    ddb, s3, cfn = _make_clients([pinned_row, unpinned_legacy_row])
    rc = run_preflight(
        stage="stub", region="us-west-2",
        ddb_client=ddb, manifest_signal_ids=frozenset({1}),
    )
    assert rc == 2   # unpinned legacy row is refused
    out = capsys.readouterr().out
    # Pinned row must NOT appear in the REFUSED section
    refused_section = out.split("REFUSED rows")[1] if "REFUSED rows" in out else ""
    assert "c-pin" not in refused_section, (
        f"Pinned row 'c-pin' must not be in the REFUSED section:\n{refused_section}"
    )
    # Unpinned legacy row must be refused
    assert "c-legacy" in out, "unpinned legacy row c-legacy must be refused"
    assert "LEGACY_MANIFEST_ID" in out, "LEGACY_MANIFEST_ID must appear in output"


# ---------------------------------------------------------------------------
# T7.1 MUST 3 — Meridian ref/object existence; mutant: missing object → present
# ---------------------------------------------------------------------------

def test_meridian_ref_object_missing_reported(capsys):
    """MUST 3: a Meridian ref whose pointer exists but whose S3 object is missing
    is reported as 'missing' in the Meridian ref check section.

    Mutant: ``s3_head`` always returns True → missing object reported as 'present'
    → assertion that 'missing' appears in output fails (caught).
    """
    _AZ_REF = "meridian-azimuth-v1"
    _AZ_KEY = "fwe-manifests/meridian-azimuth-v1/abc123.bin"
    rows = [_time_based_row("c-m3", "gps", "RUNNING", "vehicle:VIN1", signal_ids=[1])]
    ddb, s3, cfn = _make_clients(rows)
    resolver = _StubPreflightResolver(
        vehicles={"VIN1": "AZIMUTH"},
        model_refs=[("AZIMUTH", _AZ_REF)],
        pointer_items={
            _AZ_REF: {"syncId": "meridian-azimuth-v1@abc123", "s3Key": _AZ_KEY},
            "cms-fleet-v3": {"syncId": "cms-fleet-v3@xyz"},
        },
        s3_objects=set(),   # s3_head returns False → object missing
    )
    rc = run_preflight(
        stage="stub", region="us-west-2",
        ddb_client=ddb, manifest_signal_ids=frozenset({1}),
        resolver=resolver,
    )
    assert rc == 2   # architect, after FG10.2: a published pointer naming a missing object is a broken build
    out = capsys.readouterr().out
    assert "missing" in out.lower(), (
        "Expected 'missing' in Meridian ref check output; "
        f"got: {out!r}"
    )
    assert _AZ_REF in out, f"Expected ref {_AZ_REF} in output"


# ---------------------------------------------------------------------------
# T7.1 MUST 4 — read-only: resolver write guard fires; preflight never triggers it
# ---------------------------------------------------------------------------

def test_resolver_write_guard_itself_raises():
    """The resolver write guard raises, so the MUST-4 test below is meaningful."""
    r = _StubPreflightResolver()
    with pytest.raises(AssertionError, match="write method"):
        r.put_object(Bucket="b", Key="k", Body=b"")


def test_resolver_read_only_no_write_called(capsys):
    """MUST 4: run_preflight with a resolver never calls a write method on it.

    If the new code accidentally calls e.g. resolver.put_object(), the stub raises
    AssertionError, surfacing here.
    """
    rows = [_time_based_row("c-ro", "gps", "RUNNING", "vehicle:VIN1", signal_ids=[1])]
    ddb, s3, cfn = _make_clients(rows)
    resolver = _StubPreflightResolver(
        vehicles={"VIN1": "AZIMUTH"},
        model_refs=[("AZIMUTH", None)],
        pointer_items={"cms-fleet-v3": {"syncId": "cms-fleet-v3@abc"}},
        s3_objects=set(),
    )
    # If any write method fires on the resolver, AssertionError propagates here.
    rc = run_preflight(
        stage="stub", region="us-west-2",
        ddb_client=ddb, manifest_signal_ids=frozenset({1}),
        resolver=resolver,
    )
    assert rc == 0


# ---------------------------------------------------------------------------
# T7.1b MUST 1 — _PreflightResolverAdapter.s3_head: 404 → False; 500 → raises
# ---------------------------------------------------------------------------

def test_adapter_s3_head_404_returns_false():
    """MUST 1: s3_head returns False on 404.

    Mutant: catch all ClientError with return False → 500 also returns False instead
    of raising; but the mutant is caught by test_adapter_s3_head_500_raises.
    Here: mutant 'raise on all errors' → returns True or raises, assertion fails.
    """
    import boto3
    from botocore.stub import Stubber

    s3 = boto3.client("s3", region_name="us-east-1")
    cfn = _StubCfnClient()
    mock_clients = types.SimpleNamespace()

    with Stubber(s3) as stub:
        stub.add_client_error("head_object", service_error_code="404", http_status_code=404)
        adapter = _PreflightResolverAdapter(mock_clients, s3, cfn, "stub")
        result = adapter.s3_head("some/key")
    assert result is False, f"Expected False on 404, got {result!r}"


def test_adapter_s3_head_500_raises():
    """MUST 1: s3_head raises on non-404 ClientError.

    Mutant: catch all ClientError and return False → 500 silently returns False;
    test fails because pytest.raises block is not entered.
    """
    import boto3
    from botocore.exceptions import ClientError
    from botocore.stub import Stubber

    s3 = boto3.client("s3", region_name="us-east-1")
    cfn = _StubCfnClient()
    mock_clients = types.SimpleNamespace()

    with Stubber(s3) as stub:
        stub.add_client_error(
            "head_object",
            service_error_code="InternalError",
            http_status_code=500,
        )
        adapter = _PreflightResolverAdapter(mock_clients, s3, cfn, "stub")
        with pytest.raises(ClientError):
            adapter.s3_head("some/key")


def test_adapter_s3_head_through_the_real_readonly_guard():
    """The object probe runs under the guard main() installs on the preflight session (issue
    2026-12-06-readonly-guard-refuses-head-object: the guard refused HeadObject, so the preflight crashed once
    a pointer carried an s3Key; the stubbed tests above ran without the guard and stayed green).

    Mutant: "Head" removed from readonly_guard.READ_PREFIXES → ReadOnlyViolation → this test fails.
    """
    import boto3
    from botocore.stub import Stubber
    import readonly_guard

    session = boto3.Session(region_name="us-west-2", aws_access_key_id="x", aws_secret_access_key="y")
    readonly_guard.install(session)  # as main() does, before the clients are built
    s3 = session.client("s3", region_name="us-west-2", endpoint_url="http://127.0.0.1:1")
    adapter = _PreflightResolverAdapter(types.SimpleNamespace(), s3, _StubCfnClient(), "stub")
    with Stubber(s3) as stub:
        stub.add_response("head_object", {"ContentLength": 1}, {"Bucket": adapter._get_bucket(), "Key": "present"})
        stub.add_client_error("head_object", service_error_code="404", http_status_code=404)
        stub.add_response("put_object", {}, {"Bucket": "b", "Key": "k", "Body": b"x"})
        assert adapter.s3_head("present") is True
        assert adapter.s3_head("absent") is False
        with pytest.raises(readonly_guard.ReadOnlyViolation):  # writes stay refused on this session
            s3.put_object(Bucket="b", Key="k", Body=b"x")


# ---------------------------------------------------------------------------
# T7.1b MUST 2 — running_vins() ∪ vehicle: targets
# ---------------------------------------------------------------------------

def test_running_vins_union_with_campaign_vins(capsys):
    """MUST 2: D2 resolution includes resolver.running_vins() ∪ vehicle: row VINs.

    Campaign has one RUNNING 'all' row (no vehicle:{VIN} rows).
    Resolver.running_vins() returns {VINX, VINY}.
    Resolution must cover both VINX and VINY.

    Mutant: not calling resolver.running_vins() → running_vins = [] →
    resolution: 0 cars → '2 cars' assertion fails.
    """
    _BL_SYNC = "cms-fleet-v3@baseline"
    rows = [
        # 'all' row — no vehicle:{VIN} form
        {
            "campaignId": _s("c-all"),
            "campaignName": _s("gps-all"),
            "status": _s("RUNNING"),
            "targetArn": _s("all"),
            "collectionScheme": _m({"type": _s("TIME_BASED"), "periodMs": _n(10_000)}),
            "signalsToCollect": _l([_n(1)]),
            "decoderManifestId": _s("cms-fleet-v3"),
        }
    ]
    ddb, s3, cfn = _make_clients(rows)
    resolver = _StubPreflightResolver(
        vehicles={"VINX": "AZIMUTH", "VINY": "AZIMUTH"},
        model_refs=[],
        pointer_items={"cms-fleet-v3": {"syncId": _BL_SYNC}},
        s3_objects=set(),
        running_vins={"VINX", "VINY"},  # from ECS + live tier
    )
    rc = run_preflight(
        stage="stub", region="us-west-2",
        ddb_client=ddb, manifest_signal_ids=frozenset({1}),
        resolver=resolver,
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "resolution: 2 cars" in out, f"Expected '2 cars' in output; got:\n{out}"


# ---------------------------------------------------------------------------
# T7.1b MUST 3 — _resolve_car_d2 shared vectors (parametrized)
# ---------------------------------------------------------------------------

_VECTORS_PATH = os.path.join(
    _REPO_ROOT,
    "modules", "flink", "src", "test", "resources",
    "manifest_resolution_vectors.json",
)
with open(_VECTORS_PATH) as _vf:
    _VECTORS_DATA = json.load(_vf)

_ALL_VECTORS = _VECTORS_DATA["vectors"]
_VECTORS_TO_TEST = [v for v in _ALL_VECTORS if v.get("expectCommandsSyncId") is not None]


def _build_model_rows_for_vector(vec: dict) -> list:
    """Build model rows in real DDB table shape for each model in the vector.

    pk = MODEL#<modelManifestName>#<version>, sk = MODEL#<modelManifestName>.
    Rows with only a 'name' field (no 'modelManifestName') get sk = 'MODEL#'
    so _Clients.active_model_refs() returns model_name='' — not matching the
    vehicle's modelManifestName → _resolve_car_d2 falls back with 'unknown model'.
    """
    rows = []
    for m in vec.get("models", []):
        name = m.get("modelManifestName") or ""   # 'name'-only rows get empty sk-name
        version = str(m.get("modelManifestVersion", "0"))
        row: dict = {
            "pk": f"MODEL#{name}#{version}",
            "sk": f"MODEL#{name}",
            "modelManifestVersion": version,
            "status": m.get("status", "ACTIVE"),
        }
        # Include decoderManifestRef only when the JSON key is present (even if "").
        # Absent key → absent row field → item.get("decoderManifestRef") = None.
        # Empty string key → item.get("decoderManifestRef") = "" → "" or None = None.
        # Both fall back to baseline; but only the absent case catches mutant m1.
        if "decoderManifestRef" in m:
            row["decoderManifestRef"] = m["decoderManifestRef"]
        rows.append(row)
    return rows


@pytest.mark.parametrize("vec", _VECTORS_TO_TEST, ids=[v["name"] for v in _VECTORS_TO_TEST])
def test_resolve_car_d2_shared_vectors(vec):
    """MUST 3 (W1): _resolve_car_d2 matches expectCommandsSyncId and fallbackReason from vectors,
    with active_refs resolved through the real _Clients.active_model_refs() path.

    Model rows are built in the real table shape (pk MODEL#<name>#<version>, sk MODEL#<name>)
    and injected via _model_scan_cache, exercising the sk-based model selection code
    rather than the old test-side reimplementation.

    Mutant m1: item.get("decoderManifestRef", name) in _Clients.active_model_refs() →
    a model row with absent decoderManifestRef (the "absent, not blank" vector) gets
    name as ref → pointer_items["MERIDIAN-AZIMUTH"] found → wrong sync_id returned
    → assertion on expectCommandsSyncId fails (caught).
    """
    import boto3
    import fwe_sync_preflight as _fsp
    import fwe_manifest_move_guard_clients as _gc

    # Build model rows in real table shape.
    model_rows = _build_model_rows_for_vector(vec)

    # Build a _Clients instance backed by a dummy session; inject rows via cache.
    session = boto3.Session(
        aws_access_key_id="testing",
        aws_secret_access_key="testing",
        region_name="us-west-2",
    )
    clients = _gc._Clients("stub", "us-west-2", session, {})
    clients._model_scan_cache = model_rows   # bypass actual DDB scan

    # active_model_refs() uses the real sk-based selection code.
    active_refs = dict(clients.active_model_refs())

    vehicle = vec.get("vehicle")
    model_name = (vehicle or {}).get("modelManifestName") if vehicle else None
    pointer_items = vec.get("pointers", {})
    baseline_sync_id = (pointer_items.get(_fsp._FWE_BASELINE) or {}).get("syncId")

    resolved_sync_id, fallback_reason = _fsp._resolve_car_d2(
        model_name, active_refs, pointer_items, baseline_sync_id
    )

    assert resolved_sync_id == vec["expectCommandsSyncId"], (
        f"Vector {vec['name']!r}: expected syncId {vec['expectCommandsSyncId']!r}, "
        f"got {resolved_sync_id!r}"
    )
    if "fallbackReason" in vec.get("expect", {}):
        expected_fallback = vec["expect"]["fallbackReason"]
        assert fallback_reason == expected_fallback, (
            f"Vector {vec['name']!r}: expected fallbackReason {expected_fallback!r}, "
            f"got {fallback_reason!r}"
        )


# ---------------------------------------------------------------------------
# T7.1b MUST 4 — count "on baseline" by base name, not fallbackReason
# ---------------------------------------------------------------------------

def test_on_baseline_counted_by_base_name_not_fallback(capsys):
    """MUST 4: a CMS-FLEET-MODEL car (ref = baseline, no fallback) is counted as 'on baseline'.

    With the old code (count by fallbackReason), this car has fallbackReason=None →
    counted as n_meridian=1.  With the fix (count by base name), _base_name('cms-fleet-v3@...')
    == 'cms-fleet-v3' == _FWE_BASELINE → n_baseline=1.

    Mutant: count by fallbackReason → n_meridian=1 instead of n_baseline=1 → assertion fails.
    """
    _BL_SYNC = "cms-fleet-v3@baseline123"
    rows = [_time_based_row("c-cfl", "gps", "RUNNING", "vehicle:VINCFL", signal_ids=[1])]
    ddb, s3, cfn = _make_clients(rows)
    resolver = _StubPreflightResolver(
        vehicles={"VINCFL": "CMS-FLEET-MODEL"},
        model_refs=[("CMS-FLEET-MODEL", "cms-fleet-v3")],   # ref = baseline; no fallback
        pointer_items={"cms-fleet-v3": {"syncId": _BL_SYNC}},
        s3_objects=set(),
    )
    rc = run_preflight(
        stage="stub", region="us-west-2",
        ddb_client=ddb, manifest_signal_ids=frozenset({1}),
        resolver=resolver,
    )
    assert rc == 0
    out = capsys.readouterr().out
    # CMS-FLEET-MODEL uses the baseline directly (no fallback) but is "on baseline"
    assert "1 on baseline" in out, (
        f"CMS-FLEET-MODEL car must be counted 'on baseline' even without a fallbackReason; "
        f"got:\n{out}"
    )
    assert "0 on a Meridian manifest" in out, out


# ---------------------------------------------------------------------------
# T7.1b MUST 5 — template with legacy decoderManifestId is refused
# ---------------------------------------------------------------------------

def test_d5_legacy_id_template_refused(capsys):
    """MUST 5: a template row with a legacy decoderManifestId (not baseline, not pinned)
    is refused with LEGACY_MANIFEST_ID.

    Mutant: drop the row_is_template check → only RUNNING rows refused; template passes →
    exit 0 → assertion on rc==2 fails.
    """
    legacy_template = {
        "campaignId": _s("tpl-legacy"),
        "campaignName": _s("legacy-template"),
        "status": _s("ACTIVE"),
        "targetArn": _s("template:legacy-template"),
        "collectionScheme": _m({"type": _s("TIME_BASED"), "periodMs": _n(10_000)}),
        "signalsToCollect": _l([_n(1)]),
        "decoderManifestId": _s("cms-fleet-v1"),   # legacy ID, not baseline, no pin
    }
    ddb, s3, cfn = _make_clients([legacy_template])
    rc = run_preflight(
        stage="stub", region="us-west-2",
        ddb_client=ddb, manifest_signal_ids=frozenset({1}),
    )
    assert rc == 2, "Template with legacy decoderManifestId must exit 2"
    out = capsys.readouterr().out
    assert "LEGACY_MANIFEST_ID" in out
    assert "tpl-legacy" in out


# ---------------------------------------------------------------------------
# T7.1b MUST 6 — _FWE_BASELINE honours FWE_BASELINE_DECODER_MANIFEST env var
# ---------------------------------------------------------------------------

def test_fwe_baseline_env_var():
    """MUST 6: _FWE_BASELINE is set from FWE_BASELINE_DECODER_MANIFEST env var at module load.

    Mutant: hardcode _FWE_BASELINE = 'cms-fleet-v3' → reloading with a custom env var
    still returns 'cms-fleet-v3' → assertion on custom value fails.
    """
    import importlib
    import fwe_sync_preflight as _fsp

    old = os.environ.pop("FWE_BASELINE_DECODER_MANIFEST", None)
    try:
        os.environ["FWE_BASELINE_DECODER_MANIFEST"] = "cms-fleet-custom-v9"
        importlib.reload(_fsp)
        assert _fsp._FWE_BASELINE == "cms-fleet-custom-v9", (
            f"Expected 'cms-fleet-custom-v9', got {_fsp._FWE_BASELINE!r}"
        )
    finally:
        if old is None:
            os.environ.pop("FWE_BASELINE_DECODER_MANIFEST", None)
        else:
            os.environ["FWE_BASELINE_DECODER_MANIFEST"] = old
        importlib.reload(_fsp)


# ---------------------------------------------------------------------------
# W2 MUST — snapshot sync_id mismatch reported
# ---------------------------------------------------------------------------

def test_snapshot_sync_id_mismatch_reported(capsys):
    """W2: when the S3 object at s3Key parses to a different sync_id than the
    pointer's syncId, the check reports 'sync_id=MISMATCH'.

    Mutant: skip the s3_get_sync_id comparison (always report 'matches') →
    assertion that 'MISMATCH' appears in output fails (caught).
    """
    _AZ_REF = "meridian-azimuth-v1"
    _AZ_SYNC = "meridian-azimuth-v1@abc123"
    _AZ_KEY = "fwe-manifests/meridian-azimuth-v1/abc123.bin"
    _WRONG_SYNC = "meridian-azimuth-v1@STALE"   # object parses to this, not _AZ_SYNC

    rows = [_time_based_row("c-mism", "gps", "RUNNING", "vehicle:VINM", signal_ids=[1])]
    ddb, s3, cfn = _make_clients(rows)
    resolver = _StubPreflightResolver(
        vehicles={"VINM": "AZIMUTH"},
        model_refs=[("AZIMUTH", _AZ_REF)],
        pointer_items={
            _AZ_REF: {"syncId": _AZ_SYNC, "s3Key": _AZ_KEY},
            "cms-fleet-v3": {"syncId": "cms-fleet-v3@xyz"},
        },
        s3_objects={_AZ_KEY},          # object present
        s3_sync_ids={_AZ_KEY: _WRONG_SYNC},  # but parses to wrong sync_id
    )
    rc = run_preflight(
        stage="stub", region="us-west-2",
        ddb_client=ddb, manifest_signal_ids=frozenset({1}),
        resolver=resolver,
    )
    # Architect, after FG10.2: a published pointer with a mismatched object is a broken build (cars SKIP) → refused.
    # Mutant caught: mismatch left advisory (exit 0).
    assert rc == 2, "a published pointer whose object parses to another sync_id must be refused"
    out = capsys.readouterr().out
    assert "mismatch" in out.lower(), (
        "Expected 'MISMATCH' in snapshot check output when sync_id doesn't match; "
        f"got: {out!r}"
    )
    assert _AZ_REF in out, f"Expected ref {_AZ_REF} in output"


# ---------------------------------------------------------------------------
# S7 MUSTs — D5 counts all RUNNING/template rows; unresolved; dead code
# ---------------------------------------------------------------------------

def test_d5_counts_content_invalid_running_rows(capsys):
    """S7a: D5 legacy decoderManifestId counts cover ALL RUNNING rows, not only
    content-valid ones.

    Set up one content-valid RUNNING row (no decoderManifestId → 'sent') and one
    content-invalid RUNNING row (bad collectionScheme, but it carries a legacy
    decoderManifestId 'cms-fleet-v1').  The D5 count table must include both rows'
    decoderManifestId values.

    Mutant: change the D5 count loop from all_d5_rows to valid_running_rows
    (the old code) → the content-invalid row is not counted → 'cms-fleet-v1'
    absent from the D5 output → assertion fails (caught).
    """
    rows = [
        # Content-valid; no decoderManifestId → "sent"
        _time_based_row("c-valid", "gps", "RUNNING", "vehicle:VIN1", signal_ids=[1]),
        # Content-invalid (empty collectionScheme); carries legacy decoderManifestId.
        {
            "campaignId": _s("c-invalid"),
            "campaignName": _s("bad-campaign"),
            "status": _s("RUNNING"),
            "targetArn": _s("vehicle:VIN2"),
            "collectionScheme": _m({}),   # TYPE_UNKNOWN → content error
            "signalsToCollect": _l([_n(1)]),
            "decoderManifestId": _s("cms-fleet-v1"),
        },
    ]
    ddb, s3, cfn = _make_clients(rows)
    rc = run_preflight(
        stage="stub", region="us-west-2",
        ddb_client=ddb, manifest_signal_ids=frozenset({1}),
    )
    assert rc == 2, "content-invalid row should be refused with TYPE_UNKNOWN"
    out = capsys.readouterr().out
    assert "Legacy decoderManifestId" in out, "D5 section must appear"
    assert "cms-fleet-v1" in out, (
        "Legacy decoderManifestId 'cms-fleet-v1' from content-invalid row must appear in D5 counts; "
        f"got: {out!r}"
    )


def test_unresolved_car_reported_as_unresolved_not_meridian(capsys):
    """S7c: with no baseline pointer, a car that falls back produces resolvedSyncId=''
    (empty).  It must be counted as 'unresolved', not 'on a Meridian manifest'.

    Mutant: count all non-baseline resolved cars as n_meridian (old code, no
    n_unresolved path) → the empty-sync car is counted as n_meridian=1 and the
    output says '1 on a Meridian manifest' → assertion that 'unresolved' appears fails.
    """
    rows = [_time_based_row("c-nbl", "gps", "RUNNING", "vehicle:VNBL", signal_ids=[1])]
    ddb, s3, cfn = _make_clients(rows)
    resolver = _StubPreflightResolver(
        vehicles={"VNBL": "SOME-MODEL"},
        model_refs=[],                     # no ACTIVE model for SOME-MODEL
        pointer_items={},                  # no baseline pointer either
        s3_objects=set(),
    )
    rc = run_preflight(
        stage="stub", region="us-west-2",
        ddb_client=ddb, manifest_signal_ids=frozenset({1}),
        resolver=resolver,
    )
    assert rc == 0
    out = capsys.readouterr().out
    # resolvedSyncId is '' (no baseline pointer); must be "unresolved", not "Meridian manifest"
    assert "unresolved" in out, (
        "Car with empty resolvedSyncId (no baseline pointer) must be reported 'unresolved'; "
        f"got: {out!r}"
    )
    assert "on a Meridian manifest" not in out or "0 on a Meridian manifest" in out, out


def test_legacy_pointer_reports_manifest_found(capsys):
    """Architect, after FG10.2: a pointer without s3Key whose MANIFEST item exists reports "MANIFEST found" (staging's
    baseline today). Mutant caught: manifest_found hard-coded False on the legacy path."""
    rows = [_time_based_row("c-leg", "gps", "RUNNING", "vehicle:VINL", signal_ids=[1])]
    ddb, s3, cfn = _make_clients(rows)
    resolver = _StubPreflightResolver(
        vehicles={"VINL": None},
        model_refs=[],
        pointer_items={"cms-fleet-v3": {"syncId": "cms-fleet-v3@xyz"}},
        manifest_items={"cms-fleet-v3@xyz": {"syncId": "cms-fleet-v3@xyz"}},
    )
    rc = run_preflight(stage="stub", region="us-west-2", ddb_client=ddb,
                       manifest_signal_ids=frozenset({1}), resolver=resolver)
    out = capsys.readouterr().out
    assert rc == 0
    assert "MANIFEST found  no s3Key" in out, out


def test_missing_object_on_published_pointer_refused(capsys):
    """Architect, after FG10.2: a published pointer naming a missing object is refused. Mutant caught: missing object
    left advisory."""
    ref, sid, key = "meridian-azimuth-v1", "meridian-azimuth-v1@abc", "fwe-manifests/meridian-azimuth-v1/abc.bin"
    rows = [_time_based_row("c-miss", "gps", "RUNNING", "vehicle:VINX", signal_ids=[1])]
    ddb, s3, cfn = _make_clients(rows)
    resolver = _StubPreflightResolver(
        vehicles={"VINX": "AZIMUTH"}, model_refs=[("AZIMUTH", ref)],
        pointer_items={ref: {"syncId": sid, "s3Key": key}, "cms-fleet-v3": {"syncId": "cms-fleet-v3@xyz"}},
        s3_objects=set(),
    )
    rc = run_preflight(stage="stub", region="us-west-2", ddb_client=ddb,
                       manifest_signal_ids=frozenset({1}), resolver=resolver)
    assert rc == 2
    assert "published pointer(s) name a missing or mismatched object" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# FG11.2 W1 — --expect-snapshot checks (three mutants)
# ---------------------------------------------------------------------------

def test_expect_snapshot_missing_object_exit2(capsys):
    """W1 mutant 1: object missing reported present → caught.

    MANIFEST item present and s3Key set, but s3_head returns False (object absent).
    Expects exit 2 with PREFLIGHT FAIL naming the ref.

    Mutant: change ``if not exists_exp: ... fail`` to ``if exists_exp: ... fail``
    (invert the s3_head check) → missing object passes → exit 0 → assertion on
    rc==2 fails (caught).
    """
    _REF = "meridian-azimuth-v1"
    _SYNC = "meridian-azimuth-v1@abcabcabcabc"
    _KEY = "fwe-manifests/meridian-azimuth-v1/abcabcabcabc.bin"
    rows = [_time_based_row("c-es1", "gps", "RUNNING", "vehicle:VIN1", signal_ids=[1])]
    ddb, s3, cfn = _make_clients(rows)
    resolver = _StubPreflightResolver(
        vehicles={"VIN1": "AZIMUTH"},
        model_refs=[("AZIMUTH", _REF)],
        pointer_items={},                       # no pointer → existing check exits 0
        manifest_items={_SYNC: {"syncId": _SYNC, "s3Key": _KEY}},
        s3_objects=set(),                       # object absent → s3_head returns False
        s3_sync_ids={},
    )
    rc = run_preflight(
        stage="stub", region="us-west-2",
        ddb_client=ddb, manifest_signal_ids=frozenset({1}),
        resolver=resolver,
        expect_snapshots=[f"{_REF}={_SYNC}"],
    )
    assert rc == 2, (
        f"Expected exit 2 when expect-snapshot object is missing; got {rc}"
    )
    out = capsys.readouterr().out
    assert "PREFLIGHT FAIL" in out, f"Expected PREFLIGHT FAIL in output; got: {out!r}"
    assert _REF in out, f"Expected ref {_REF!r} in PREFLIGHT FAIL line; got: {out!r}"


def test_expect_snapshot_sync_id_mismatch_exit2(capsys):
    """W1 mutant 2: mismatch ignored → caught.

    MANIFEST item present, s3Key set, object present, but s3_get_sync_id returns
    a different syncId.  Expects exit 2 with PREFLIGHT FAIL.

    Mutant: change ``sid_ok_exp = parsed_exp == sync_id_exp`` to
    ``sid_ok_exp = True`` (always "matches") → mismatch never detected →
    exit 0 → assertion on rc==2 fails (caught).
    """
    _REF = "meridian-azimuth-v1"
    _SYNC = "meridian-azimuth-v1@abcabcabcabc"
    _STALE = "meridian-azimuth-v1@STALE000000"
    _KEY = "fwe-manifests/meridian-azimuth-v1/abcabcabcabc.bin"
    rows = [_time_based_row("c-es2", "gps", "RUNNING", "vehicle:VIN2", signal_ids=[1])]
    ddb, s3, cfn = _make_clients(rows)
    resolver = _StubPreflightResolver(
        vehicles={"VIN2": "AZIMUTH"},
        model_refs=[("AZIMUTH", _REF)],
        pointer_items={},                                   # no pointer
        manifest_items={_SYNC: {"syncId": _SYNC, "s3Key": _KEY}},
        s3_objects={_KEY},                                  # object present
        s3_sync_ids={_KEY: _STALE},                         # but parses to wrong syncId
    )
    rc = run_preflight(
        stage="stub", region="us-west-2",
        ddb_client=ddb, manifest_signal_ids=frozenset({1}),
        resolver=resolver,
        expect_snapshots=[f"{_REF}={_SYNC}"],
    )
    assert rc == 2, (
        f"Expected exit 2 when expect-snapshot sync_id mismatches; got {rc}"
    )
    out = capsys.readouterr().out
    assert "PREFLIGHT FAIL" in out, f"Expected PREFLIGHT FAIL in output; got: {out!r}"
    assert _REF in out, f"Expected ref {_REF!r} in PREFLIGHT FAIL line; got: {out!r}"


def test_expect_snapshot_flag_checked_on_missing_object(capsys):
    """W1 mutant 3: flag parsed but not checked → caught.

    Scenario mirrors repro_w2 but with the object absent.  No CURRENT_BUILD pointer
    → existing checks find 'pointer MISSING' and exit 0.  With the flag and the
    missing object the script must exit 2.

    Mutant: ``expect_snapshots`` parameter accepted but entire 4f processing block
    removed (or gated on ``if False:``) → no check runs → exit 0 (pointer MISSING
    but no exit-2 trigger) → assertion on rc==2 fails (caught).
    """
    _REF = "meridian-azimuth-v1"
    _SYNC = "meridian-azimuth-v1@abcabcabcabc"
    _KEY = "fwe-manifests/meridian-azimuth-v1/abcabcabcabc.bin"
    rows = [_time_based_row("c-es3", "gps", "RUNNING", "vehicle:VIN3", signal_ids=[1])]
    ddb, s3, cfn = _make_clients(rows)
    resolver = _StubPreflightResolver(
        vehicles={"VIN3": "AZIMUTH"},
        model_refs=[("AZIMUTH", _REF)],
        pointer_items={
            # Baseline pointer present so the pointer-based check exits 0 for baseline.
            # Meridian ref has no pointer → existing check: "pointer MISSING", exit 0.
            "cms-fleet-v3": {"syncId": "cms-fleet-v3@baseline"},
        },
        manifest_items={_SYNC: {"syncId": _SYNC, "s3Key": _KEY}},
        s3_objects=set(),   # object absent
        s3_sync_ids={},
    )
    # Without the flag: exit 0 (pointer MISSING is advisory, not an error).
    rc_no_flag = run_preflight(
        stage="stub", region="us-west-2",
        ddb_client=ddb, manifest_signal_ids=frozenset({1}),
        resolver=resolver,
    )
    capsys.readouterr()  # discard
    assert rc_no_flag == 0, (
        f"Without the flag, pointer MISSING should exit 0; got {rc_no_flag}"
    )

    # With the flag and a missing object: must exit 2.
    rc = run_preflight(
        stage="stub", region="us-west-2",
        ddb_client=ddb, manifest_signal_ids=frozenset({1}),
        resolver=resolver,
        expect_snapshots=[f"{_REF}={_SYNC}"],
    )
    assert rc == 2, (
        f"With --expect-snapshot and missing object, expected exit 2; got {rc}"
    )
    out = capsys.readouterr().out
    assert "PREFLIGHT FAIL" in out, f"Expected PREFLIGHT FAIL in output; got: {out!r}"
    assert _REF in out, f"Expected ref {_REF!r} in PREFLIGHT FAIL line; got: {out!r}"


# ---------------------------------------------------------------------------
# FG11.2 S6 — main() preflight session has readonly_guard.install (load-bearing)
# ---------------------------------------------------------------------------

def test_s6_main_preflight_session_install_readonly_guard(tmp_path, monkeypatch):
    """S6: main() must call readonly_guard.install(session) on the preflight session.

    Mutant: remove the ``_rg.install(session)`` call from main() →
    guard_called_with stays empty → assert len == 1 fails (caught).
    """
    import fwe_sync_preflight as _fsp
    import boto3
    import readonly_guard as _rg
    import fwe_manifest_move_guard_clients as _gc
    import subprocess as _sp
    import tempfile as _tf
    import os as _os_m

    guard_called_with = []
    monkeypatch.setattr(_rg, "install", lambda sess: guard_called_with.append(sess))
    monkeypatch.setattr(_gc, "build_clients", lambda args: types.SimpleNamespace())
    monkeypatch.setattr(_fsp, "run_preflight", lambda **kw: 0)
    monkeypatch.setattr(_sp, "check_call", lambda cmd: None)
    monkeypatch.setattr(_tf, "mkdtemp", lambda **kw: str(tmp_path))

    real_exists = _os_m.path.exists
    monkeypatch.setattr(
        _os_m.path, "exists",
        lambda p: True if str(p).endswith("decoder_manifest.proto") else real_exists(p),
    )

    rc = _fsp.main(["--stage", "stub", "--region", "us-west-2"])

    assert rc == 0, f"main() must exit 0 when run_preflight is mocked; got {rc}"
    assert len(guard_called_with) == 1, (
        f"readonly_guard.install must be called exactly once for the preflight session; "
        f"calls: {guard_called_with}"
    )
    assert isinstance(guard_called_with[0], boto3.Session), (
        f"readonly_guard.install must be called with a boto3.Session, "
        f"got {type(guard_called_with[0])!r}"
    )


# ---------------------------------------------------------------------------
# FG11.2 W3 / S1 — --expect-snapshot never passes unchecked (review g7 cycle 3)
# ---------------------------------------------------------------------------

_W3_REF = "meridian-azimuth-v1"
_W3_SYNC = "meridian-azimuth-v1@abcabcabcabc"
_W3_KEY = "fwe-manifests/meridian-azimuth-v1/abcabcabcabc.bin"


def _w3_base_resolver(*, manifest_items=None, s3_objects=None, s3_sync_ids=None):
    rows = [_time_based_row("c-w3", "gps", "RUNNING", "vehicle:VIN9", signal_ids=[1])]
    ddb, s3, cfn = _make_clients(rows)
    resolver = _StubPreflightResolver(
        vehicles={"VIN9": "AZIMUTH"},
        model_refs=[("AZIMUTH", _W3_REF)],
        pointer_items={},
        manifest_items=manifest_items if manifest_items is not None else {_W3_SYNC: {"syncId": _W3_SYNC, "s3Key": _W3_KEY}},
        s3_objects=s3_objects if s3_objects is not None else {_W3_KEY},
        s3_sync_ids=s3_sync_ids if s3_sync_ids is not None else {_W3_KEY: _W3_SYNC},
    )
    return ddb, resolver


def test_w3_no_s3key_exit2(capsys):
    """W3: MANIFEST item without s3Key → exit 2 with PREFLIGHT FAIL.

    Mutant: change ``if not s3_key_exp: ... "no-s3key"`` to skip that append
    (treat no-s3key as non-failure) → exit 0 → rc==2 assertion fails (caught).
    """
    ddb, resolver = _w3_base_resolver(
        manifest_items={_W3_SYNC: {"syncId": _W3_SYNC}},  # no s3Key
        s3_objects=set(),
        s3_sync_ids={},
    )
    rc = run_preflight(
        stage="stub", region="us-west-2",
        ddb_client=ddb, manifest_signal_ids=frozenset({1}),
        resolver=resolver,
        expect_snapshots=[f"{_W3_REF}={_W3_SYNC}"],
    )
    assert rc == 2, f"Expected exit 2 when MANIFEST item has no s3Key; got {rc}"
    out = capsys.readouterr().out
    assert "PREFLIGHT FAIL" in out, f"Expected PREFLIGHT FAIL; got: {out!r}"
    assert _W3_REF in out, f"Expected ref {_W3_REF!r} in PREFLIGHT FAIL; got: {out!r}"


def test_w3_unparseable_sync_id_exit2(capsys):
    """W3: object present but sync_id can't be parsed (s3_get_sync_id returns None) → exit 2.

    Mutant: change ``(st == "present" and sok is not True)`` to
    ``(st == "present" and sok is False)`` (drop the None check) →
    unchecked is no longer a failure → exit 0 → rc==2 assertion fails (caught).
    """
    ddb, resolver = _w3_base_resolver(
        s3_objects={_W3_KEY},
        s3_sync_ids={_W3_KEY: None},  # s3_get_sync_id returns None → unparseable
    )
    rc = run_preflight(
        stage="stub", region="us-west-2",
        ddb_client=ddb, manifest_signal_ids=frozenset({1}),
        resolver=resolver,
        expect_snapshots=[f"{_W3_REF}={_W3_SYNC}"],
    )
    assert rc == 2, f"Expected exit 2 when sync_id can't be parsed; got {rc}"
    out = capsys.readouterr().out
    assert "PREFLIGHT FAIL" in out, f"Expected PREFLIGHT FAIL; got: {out!r}"
    assert _W3_REF in out, f"Expected ref {_W3_REF!r} in PREFLIGHT FAIL; got: {out!r}"


def test_w3_malformed_entry_no_eq_exit2(capsys):
    """W3: entry without '=' → exit 2 with PREFLIGHT FAIL.

    Mutant: change malformed handling to ``continue`` (skip without recording) →
    no failure counted → exit 0 → rc==2 assertion fails (caught).
    """
    ddb, resolver = _w3_base_resolver()
    rc = run_preflight(
        stage="stub", region="us-west-2",
        ddb_client=ddb, manifest_signal_ids=frozenset({1}),
        resolver=resolver,
        expect_snapshots=[f"{_W3_REF}:{_W3_SYNC}"],  # colon instead of =
    )
    assert rc == 2, f"Expected exit 2 for malformed entry (no '='); got {rc}"
    out = capsys.readouterr().out
    assert "PREFLIGHT FAIL" in out, f"Expected PREFLIGHT FAIL; got: {out!r}"


def test_w3_malformed_entry_empty_side_exit2(capsys):
    """W3: entry with empty right side → exit 2 with PREFLIGHT FAIL.

    Mutant: same as test_w3_malformed_entry_no_eq_exit2 (caught by same guard).
    """
    ddb, resolver = _w3_base_resolver()
    rc = run_preflight(
        stage="stub", region="us-west-2",
        ddb_client=ddb, manifest_signal_ids=frozenset({1}),
        resolver=resolver,
        expect_snapshots=[f"{_W3_REF}="],  # empty SYNCID side
    )
    assert rc == 2, f"Expected exit 2 for malformed entry (empty SYNCID); got {rc}"
    out = capsys.readouterr().out
    assert "PREFLIGHT FAIL" in out, f"Expected PREFLIGHT FAIL; got: {out!r}"


def test_w3_manifest_absent_exit2_p1(capsys):
    """W3 p1: MANIFEST item absent → exit 2 (pins mutant p1).

    Mutant p1: change ``"no-manifest"`` not counted in explicit_snap_fails
    (remove from the ``st in (...)`` set) → MANIFEST absent no longer causes
    exit 2 → rc==2 assertion fails (caught).
    """
    ddb, resolver = _w3_base_resolver(
        manifest_items={},  # no MANIFEST item for _W3_SYNC
        s3_objects=set(),
        s3_sync_ids={},
    )
    rc = run_preflight(
        stage="stub", region="us-west-2",
        ddb_client=ddb, manifest_signal_ids=frozenset({1}),
        resolver=resolver,
        expect_snapshots=[f"{_W3_REF}={_W3_SYNC}"],
    )
    assert rc == 2, f"Expected exit 2 when MANIFEST absent; got {rc}"
    out = capsys.readouterr().out
    assert "PREFLIGHT FAIL" in out, f"Expected PREFLIGHT FAIL; got: {out!r}"
    assert _W3_REF in out, f"Expected ref {_W3_REF!r} in PREFLIGHT FAIL; got: {out!r}"


def test_w3_main_passes_expect_snapshots_p4(monkeypatch):
    """W3 p4: main() passes --expect-snapshot flag into run_preflight (pins mutant p4).

    Mutant p4: in main(), pass ``expect_snapshots=None`` instead of
    ``args.expect_snapshot`` → flag parsed but ignored → the captured kwarg
    is None instead of the list → assertion fails (caught).
    """
    import fwe_sync_preflight as _fsp

    captured = {}

    def _fake_run_preflight(**kw):
        captured.update(kw)
        return 0

    monkeypatch.setattr(_fsp, "run_preflight", _fake_run_preflight)

    import fwe_manifest_move_guard_clients as _gc
    import readonly_guard as _rg
    import subprocess as _sp
    import tempfile as _tf
    import os as _os_m
    import boto3

    monkeypatch.setattr(_gc, "build_clients", lambda args: types.SimpleNamespace())
    monkeypatch.setattr(_rg, "install", lambda sess: None)
    monkeypatch.setattr(_sp, "check_call", lambda cmd: None)
    monkeypatch.setattr(_tf, "mkdtemp", lambda **kw: "/tmp/stub")

    real_exists = _os_m.path.exists
    monkeypatch.setattr(
        _os_m.path, "exists",
        lambda p: True if str(p).endswith("decoder_manifest.proto") else real_exists(p),
    )

    _fsp.main([
        "--stage", "stub", "--region", "us-west-2",
        "--expect-snapshot", f"{_W3_REF}={_W3_SYNC}",
        "--expect-snapshot", "meridian-windrose-v1=meridian-windrose-v1@def",
    ])

    assert "expect_snapshots" in captured, (
        "run_preflight must receive expect_snapshots kwarg"
    )
    assert captured["expect_snapshots"] == [
        f"{_W3_REF}={_W3_SYNC}",
        "meridian-windrose-v1=meridian-windrose-v1@def",
    ], (
        f"expect_snapshots not passed through; got {captured.get('expect_snapshots')!r}"
    )


# ---------------------------------------------------------------------------
# S1: sync_id base name must equal REF
# ---------------------------------------------------------------------------

def test_s1_base_name_mismatch_exit2(capsys):
    """S1: REF=SYNCID where _base_name(SYNCID) != REF → exit 2 with PREFLIGHT FAIL.

    e.g., meridian-azimuth-v1=meridian-windrose-v1@def… names the wrong model's
    sync_id.

    Mutant: remove the base-name check (don't append "base-mismatch", just
    continue processing) → mislabelled entry passes → exit 0 → rc==2 assertion
    fails (caught).
    """
    _WR_REF = "meridian-windrose-v1"
    _WR_SYNC = "meridian-windrose-v1@defdefdefdef"
    _WR_KEY = "fwe-manifests/meridian-windrose-v1/defdefdefdef.bin"

    rows = [_time_based_row("c-s1", "gps", "RUNNING", "vehicle:VIN10", signal_ids=[1])]
    ddb, s3, cfn = _make_clients(rows)
    resolver = _StubPreflightResolver(
        vehicles={"VIN10": "AZIMUTH"},
        model_refs=[("AZIMUTH", _W3_REF)],
        pointer_items={},
        manifest_items={_WR_SYNC: {"syncId": _WR_SYNC, "s3Key": _WR_KEY}},
        s3_objects={_WR_KEY},
        s3_sync_ids={_WR_KEY: _WR_SYNC},
    )
    # Pass _W3_REF (azimuth) but supply _WR_SYNC (windrose) — base name mismatch.
    rc = run_preflight(
        stage="stub", region="us-west-2",
        ddb_client=ddb, manifest_signal_ids=frozenset({1}),
        resolver=resolver,
        expect_snapshots=[f"{_W3_REF}={_WR_SYNC}"],
    )
    assert rc == 2, (
        f"Expected exit 2 when sync_id base name != REF; got {rc}"
    )
    out = capsys.readouterr().out
    assert "PREFLIGHT FAIL" in out, f"Expected PREFLIGHT FAIL; got: {out!r}"
    assert _W3_REF in out, f"Expected ref {_W3_REF!r} in PREFLIGHT FAIL; got: {out!r}"
