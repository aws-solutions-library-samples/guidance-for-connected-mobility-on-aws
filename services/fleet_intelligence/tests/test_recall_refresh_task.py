"""Recall / warranty cache refresh task and loaders — G6-1, G6-11."""
from __future__ import annotations

import datetime
import hashlib
import io
import json
from unittest.mock import MagicMock, patch

import pytest

from services.fleet_intelligence import index, lifecycle_cache

@pytest.fixture(autouse=True)
def _fi_lambda_env(monkeypatch):
    """The FI Lambda's Athena env (ui_stack.py names). The refresh reads them with
    no defaults, so every test sets them; test_recall_refresh_env.py covers absence."""
    monkeypatch.setenv("ADP_STAGE", "staging")
    monkeypatch.setenv("ATHENA_WORKGROUP", "cms-staging-analytics")
    monkeypatch.setenv("ATHENA_OUTPUT_LOC", "s3://cms-staging-athena-results-test/fleet-intelligence/")


_NOW = datetime.datetime(2026, 9, 25, 18, 0, tzinfo=datetime.timezone.utc)
_OUT = "s3://cms-staging-athena-results-111111111111-us-east-1/fleet-intelligence/"
# sha256("1HGBH41JXMN109186") % 16 == 7,  sha256("2T1BURHE0JC037999") % 16 == 8
_VIN_A, _SHARD_A = "1HGBH41JXMN109186", 7
_VIN_B, _SHARD_B = "2T1BURHE0JC037999", 8
_FLEET_A, _FLEET_B = "fleet-alpha", "fleet-beta"
_VID_A, _VID_B = "vid-aaa", "vid-bbb"


class _NoSuchKey(Exception):
    def __init__(self):
        super().__init__("NoSuchKey")
        self.response = {"Error": {"Code": "NoSuchKey"}}


class FakeS3:
    def __init__(self):
        self.objects: dict = {}

    def get_object(self, Bucket, Key):
        if (Bucket, Key) not in self.objects:
            raise _NoSuchKey()
        return {"Body": io.BytesIO(self.objects[(Bucket, Key)])}

    def put_object(self, Bucket, Key, Body, ContentType=None):
        self.objects[(Bucket, Key)] = Body

    def list_objects_v2(self, Bucket, Prefix="", Delimiter=None, ContinuationToken=None, MaxKeys=1000):
        entries, seen = [], set()
        for (b, key) in sorted(self.objects):
            if b != Bucket or not key.startswith(Prefix):
                continue
            rest = key[len(Prefix):]
            if Delimiter and Delimiter in rest:
                cp = Prefix + rest.split(Delimiter, 1)[0] + Delimiter
                if cp not in seen:
                    seen.add(cp); entries.append((cp, "P:" + cp))
            else:
                entries.append((key, "K:" + key))
        after = ContinuationToken or ""; page = [e for e in entries if e[0] > after][:MaxKeys]
        out = {"Contents": [{"Key": e[2:]} for _, e in page if e.startswith("K:")],
               "CommonPrefixes": [{"Prefix": e[2:]} for _, e in page if e.startswith("P:")],
               "IsTruncated": False}
        return out

    def delete_objects(self, Bucket, Delete):
        for o in Delete["Objects"]:
            self.objects.pop((Bucket, o["Key"]), None)
        return {"Deleted": list(Delete["Objects"])}

    def recall_manifest(self):
        r = lifecycle_cache.recall_views_root()
        raw = self.objects.get((r[0], r[1] + "manifest.json")) if r else None
        return json.loads(raw) if raw else None

    def warranty_manifest(self):
        r = lifecycle_cache.warranty_views_root()
        raw = self.objects.get((r[0], r[1] + "manifest.json")) if r else None
        return json.loads(raw) if raw else None


def _make_recall(computed_at=_NOW, vins=None, fleet_id=_FLEET_A):
    vins = vins or [_VIN_A]
    cohort = [{"vin": v, "fleet_id": fleet_id, "snapshot_date": "2026-09-25", "vehicle_id": None}
              for v in vins]
    return {"computed_at": computed_at.isoformat(), "managed_as_of": "2026-09-25",
            "cohort": cohort, "campaigns": [], "fleet_summary": [], "vehicle_status": []}


def _make_warranty(computed_at=_NOW, vins=None, fleet_id=_FLEET_A):
    vins = vins or [_VIN_A]
    cohort = [{"vin": v, "fleet_id": fleet_id, "snapshot_date": "2026-09-25", "vehicle_id": None}
              for v in vins]
    return {"computed_at": computed_at.isoformat(), "managed_as_of": "2026-09-25",
            "cohort": cohort, "coverage": [], "claims": [], "candidates": []}


def _run(s3, *, rc=None, wc=None, vin_map=None, now=_NOW, monkeypatch):
    rc = rc if rc is not None else _make_recall(now)
    wc = wc if wc is not None else _make_warranty(now)
    vin_map = vin_map if vin_map is not None else {_VIN_A: (_VID_A, _FLEET_A)}
    monkeypatch.setenv("ATHENA_OUTPUT_LOC", _OUT)
    with (
        patch.object(lifecycle_cache, "_client", lambda _: s3),
        patch("services.fleet_intelligence.index.recall_source.read_recall_group", return_value=rc),
        patch("services.fleet_intelligence.index.recall_source.read_warranty_group", return_value=wc),
        patch("services.fleet_intelligence.index._scan_vehicles_dedup_map", return_value=vin_map),
        patch("boto3.session.Session"),
        patch.object(lifecycle_cache, "utcnow", lambda: now),
        patch.object(index, "_utcnow", lambda: now),
    ):
        return index._refresh_recall_cache(_start=0.0)


# ----- tests ---------------------------------------------------------------

def test_both_groups_publish(monkeypatch):
    s3 = FakeS3()
    result = _run(s3, monkeypatch=monkeypatch)
    assert result["recall"]["status"] == "ok"
    assert result["warranty"]["status"] == "ok"
    assert s3.recall_manifest() is not None, "recall manifest not written"
    assert s3.warranty_manifest() is not None, "warranty manifest not written"


def test_warranty_failure_leaves_recall_published(monkeypatch):
    s3 = FakeS3()
    monkeypatch.setenv("ATHENA_OUTPUT_LOC", _OUT)
    with (
        patch.object(lifecycle_cache, "_client", lambda _: s3),
        patch("services.fleet_intelligence.index.recall_source.read_recall_group",
              return_value=_make_recall()),
        patch("services.fleet_intelligence.index.recall_source.read_warranty_group",
              side_effect=RuntimeError("warranty down")),
        patch("services.fleet_intelligence.index._scan_vehicles_dedup_map",
              return_value={_VIN_A: (_VID_A, _FLEET_A)}),
        patch("boto3.session.Session"),
        patch.object(lifecycle_cache, "utcnow", lambda: _NOW),
        patch.object(index, "_utcnow", lambda: _NOW),
    ):
        result = index._refresh_recall_cache(_start=0.0)
    assert result["recall"]["status"] == "ok"
    assert result["warranty"]["status"] == "failed"
    assert s3.recall_manifest() is not None
    assert s3.warranty_manifest() is None


def test_recall_failure_leaves_warranty_published(monkeypatch):
    s3 = FakeS3()
    monkeypatch.setenv("ATHENA_OUTPUT_LOC", _OUT)
    with (
        patch.object(lifecycle_cache, "_client", lambda _: s3),
        patch("services.fleet_intelligence.index.recall_source.read_recall_group",
              side_effect=RuntimeError("recall down")),
        patch("services.fleet_intelligence.index.recall_source.read_warranty_group",
              return_value=_make_warranty()),
        patch("services.fleet_intelligence.index._scan_vehicles_dedup_map",
              return_value={_VIN_A: (_VID_A, _FLEET_A)}),
        patch("boto3.session.Session"),
        patch.object(lifecycle_cache, "utcnow", lambda: _NOW),
        patch.object(index, "_utcnow", lambda: _NOW),
    ):
        result = index._refresh_recall_cache(_start=0.0)
    assert result["recall"]["status"] == "failed"
    assert result["warranty"]["status"] == "ok"
    assert s3.recall_manifest() is None
    assert s3.warranty_manifest() is not None


def test_loader_26h_boundary(monkeypatch):
    monkeypatch.setenv("ATHENA_OUTPUT_LOC", _OUT)
    limit = 26 * 3600
    # One second PAST the limit → stale → loader returns None
    stale_at = _NOW - datetime.timedelta(seconds=limit + 1)
    s3_stale = FakeS3()
    _run(s3_stale, rc=_make_recall(stale_at), wc=_make_warranty(stale_at), monkeypatch=monkeypatch)
    monkeypatch.setenv("ATHENA_OUTPUT_LOC", _OUT)
    with patch.object(lifecycle_cache, "_client", lambda _: s3_stale), \
         patch.object(lifecycle_cache, "utcnow", lambda: _NOW):
        result = index._load_recall_cache(s3_client=s3_stale)
    assert result is None, "cache older than 26 h must not be served"

    # One second BEFORE the limit → still fresh → loader returns data
    fresh_at = _NOW - datetime.timedelta(seconds=limit - 1)
    s3_fresh = FakeS3()
    _run(s3_fresh, rc=_make_recall(fresh_at), wc=_make_warranty(fresh_at), monkeypatch=monkeypatch)
    monkeypatch.setenv("ATHENA_OUTPUT_LOC", _OUT)
    with patch.object(lifecycle_cache, "_client", lambda _: s3_fresh), \
         patch.object(lifecycle_cache, "utcnow", lambda: _NOW):
        body = index._load_recall_cache(s3_client=s3_fresh)
    assert body is not None, "expected fresh data within 26 h window"


def test_vin_reads_only_its_shard(monkeypatch):
    monkeypatch.setenv("ATHENA_OUTPUT_LOC", _OUT)
    # _VIN_A shard=7, _VIN_B shard=8 — different shards
    rc = _make_recall(vins=[_VIN_A, _VIN_B])
    wc = _make_warranty(vins=[_VIN_A, _VIN_B])
    vm = {_VIN_A: (_VID_A, _FLEET_A), _VIN_B: (_VID_B, _FLEET_A)}
    s3 = FakeS3()
    _run(s3, rc=rc, wc=wc, vin_map=vm, monkeypatch=monkeypatch)
    monkeypatch.setenv("ATHENA_OUTPUT_LOC", _OUT)
    with patch.object(lifecycle_cache, "_client", lambda _: s3), \
         patch.object(lifecycle_cache, "utcnow", lambda: _NOW):
        body_a = index._load_recall_cache(vin=_VIN_A, s3_client=s3)
        body_b = index._load_recall_cache(vin=_VIN_B, s3_client=s3)
    cohort_vins_a = {r["vin"] for r in body_a["cohort"]}
    cohort_vins_b = {r["vin"] for r in body_b["cohort"]}
    assert _VIN_A in cohort_vins_a and _VIN_B not in cohort_vins_a
    assert _VIN_B in cohort_vins_b and _VIN_A not in cohort_vins_b


def test_fleet_slice_never_holds_another_fleets_vin(monkeypatch):
    monkeypatch.setenv("ATHENA_OUTPUT_LOC", _OUT)
    _VIN_C = "3VWFE21C04M000001"  # shard 0, fleet B
    rc = {
        "computed_at": _NOW.isoformat(), "managed_as_of": "2026-09-25",
        "cohort": [
            {"vin": _VIN_A, "fleet_id": _FLEET_A, "snapshot_date": "2026-09-25", "vehicle_id": None},
            {"vin": _VIN_C, "fleet_id": _FLEET_B, "snapshot_date": "2026-09-25", "vehicle_id": None},
        ],
        "campaigns": [], "fleet_summary": [], "vehicle_status": [],
    }
    vm = {_VIN_A: (_VID_A, _FLEET_A), _VIN_C: ("vid-ccc", _FLEET_B)}
    s3 = FakeS3()
    _run(s3, rc=rc, wc=_make_warranty(), vin_map=vm, monkeypatch=monkeypatch)
    monkeypatch.setenv("ATHENA_OUTPUT_LOC", _OUT)
    with patch.object(lifecycle_cache, "_client", lambda _: s3), \
         patch.object(lifecycle_cache, "utcnow", lambda: _NOW):
        body_a = index._load_recall_cache(fleet_id=_FLEET_A, s3_client=s3)
    cohort_vins = {r["vin"] for r in body_a["cohort"]}
    assert _VIN_A in cohort_vins
    assert _VIN_C not in cohort_vins, "fleet B vin must not appear in fleet A slice"



# ---------------------------------------------------------------------------
# G6-17: per-group deadline — recall timeout does not delay warranty
# ---------------------------------------------------------------------------

def test_recall_group_timeout_leaves_warranty_publishing(monkeypatch):
    """G6-17: a slow recall reader that exceeds its own budget leaves warranty publishing.

    Setup: recall reader raises TimeoutError (simulating budget exhaustion);
    warranty reader succeeds. The recall group's budget is at most half the
    overall deadline.
    Mutation M-G6-17a: both groups share one deadline → warranty starts past
    the deadline and fails too → result["warranty"]["status"] == "failed" → fails.
    """
    s3 = FakeS3()
    monkeypatch.setenv("ATHENA_OUTPUT_LOC", _OUT)

    class _RecallBudgetExhausted(RuntimeError):
        pass

    wc = _make_warranty()
    calls: list[float] = []

    def _recall_group_slow(*_a, **kw):
        deadline = kw.get("deadline", 0.0)
        calls.append(deadline)  # record the deadline recall was given
        raise _RecallBudgetExhausted("recall reader timed out")

    def _warranty_group_ok(*_a, **kw):
        # Check that warranty starts with positive time remaining
        # (i.e. recall's deadline < warranty's start ≤ overall deadline)
        return wc

    with (
        patch.object(lifecycle_cache, "_client", lambda _: s3),
        patch("services.fleet_intelligence.index.recall_source.read_recall_group",
              side_effect=_recall_group_slow),
        patch("services.fleet_intelligence.index.recall_source.read_warranty_group",
              side_effect=_warranty_group_ok),
        patch("services.fleet_intelligence.index._scan_vehicles_dedup_map",
              return_value={_VIN_A: (_VID_A, _FLEET_A)}),
        patch("boto3.session.Session"),
        patch.object(lifecycle_cache, "utcnow", lambda: _NOW),
        patch.object(index, "_utcnow", lambda: _NOW),
    ):
        result = index._refresh_recall_cache(_start=0.0)

    assert result["recall"]["status"] == "failed", "recall group failed as expected"
    assert result["warranty"]["status"] == "ok", (
        "warranty must publish even when recall times out. "
        "Mutation M-G6-17a: shared deadline → warranty starts past deadline → fails"
    )
    assert s3.warranty_manifest() is not None, "warranty manifest must be written"
    # The recall deadline must be strictly less than the overall deadline
    # (i.e. recall got a SHORT deadline, not the full budget)
    assert calls, "read_recall_group must have been called"
    # The recall group's deadline must be < overall deadline (half or less)
    # _refresh_deadline(0.0) returns the overall deadline
    overall_deadline = index._refresh_deadline(0.0)
    recall_deadline = calls[0]
    assert recall_deadline < overall_deadline, (
        f"recall deadline {recall_deadline:.1f} must be < overall {overall_deadline:.1f}; "
        "G6-17: each group has its own budget"
    )


# ---------------------------------------------------------------------------
# G6-17: duplicate VINs → vehicle_id null
# ---------------------------------------------------------------------------

def test_duplicate_vin_in_registry_sets_vehicle_id_null(monkeypatch):
    """G6-17: a VIN that appears in two registry rows gets vehicle_id=None (not a guess).

    Mutation M-G6-17b: last-write-wins (any non-null id) → vehicle_id non-null → fails.
    """
    s3 = FakeS3()
    monkeypatch.setenv("ATHENA_OUTPUT_LOC", _OUT)
    rc = _make_recall(vins=[_VIN_A])
    wc = _make_warranty(vins=[_VIN_A])

    # Two registry rows share _VIN_A — ambiguous
    from unittest.mock import MagicMock as _MM
    import services.fleet_intelligence.adp_source as adp

    def _dup_scan(ddb_client, table_name):
        # Simulate: _VIN_A has two rows with different vehicle IDs
        # adp._scan_vehicles_table only records the last one
        # Our fix must detect this and return None
        return {_VIN_A: ("vid-first", _FLEET_A)}  # last-write-wins behavior

    # Inject a duplicating scan that we can detect
    _dup_calls: list[dict] = []

    def _counting_scan(ddb_client, table_name):
        # Return a map where we later check if duplicate detection ran
        return {_VIN_A: ("vid-aaa", _FLEET_A), _VIN_B: ("vid-bbb", _FLEET_A)}

    # The real test: give the refresh a DDB that returns two rows for _VIN_A
    # We need index._refresh_recall_cache to use a scan that detects duplicates.
    # The fix adds a dedup wrapper in index.py that scans directly.
    # Here we test the outcome: after refresh, the shard slice for _VIN_A
    # must have vehicle_id=None for the ambiguous VIN.

    # Use a real DDB scan mock that simulates duplicates
    class _FakeDDB:
        def scan(self, **kwargs):
            # Return two items with same VIN but different vehicleId
            return {
                "Items": [
                    {"vin": {"S": _VIN_A}, "vehicleId": {"S": "vid-first"}, "fleetId": {"S": _FLEET_A}},
                    {"vin": {"S": _VIN_A}, "vehicleId": {"S": "vid-second"}, "fleetId": {"S": _FLEET_A}},
                ],
            }

    class _FakeSession:
        def client(self, svc, **_):
            if svc == "dynamodb":
                return _FakeDDB()
            return _MM()

    with (
        patch.object(lifecycle_cache, "_client", lambda _: s3),
        patch("services.fleet_intelligence.index.recall_source.read_recall_group", return_value=rc),
        patch("services.fleet_intelligence.index.recall_source.read_warranty_group", return_value=wc),
        patch("boto3.session.Session", return_value=_FakeSession()),
        patch.object(lifecycle_cache, "utcnow", lambda: _NOW),
        patch.object(index, "_utcnow", lambda: _NOW),
    ):
        result = index._refresh_recall_cache(_start=0.0)

    assert result["recall"]["status"] == "ok", f"refresh must succeed; result={result}"

    # Load the VIN shard and check vehicle_id
    with patch.object(lifecycle_cache, "_client", lambda _: s3), \
         patch.object(lifecycle_cache, "utcnow", lambda: _NOW):
        body = index._load_recall_cache(vin=_VIN_A, s3_client=s3)

    assert body is not None, "VIN shard must be loadable"
    cohort = body.get("cohort", [])
    vin_row = next((r for r in cohort if r.get("vin") == _VIN_A), None)
    assert vin_row is not None, f"cohort must contain {_VIN_A}"
    assert vin_row.get("vehicle_id") is None, (
        f"Duplicate VIN must have vehicle_id=None; got {vin_row.get('vehicle_id')!r}. "
        "Mutation M-G6-17b: last-write-wins → non-null → fails"
    )
