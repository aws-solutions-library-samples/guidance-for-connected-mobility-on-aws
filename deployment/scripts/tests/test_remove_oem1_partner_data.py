"""Tests for remove_oem1_partner_data.py

Isolation (cycle 3 C2/C3): every test class derives from ``_IsolatedTestCase``,
whose ``run()`` wraps each test in ``_isolation()``.  That redirects the six
module path constants into a fresh temp dir, replaces the process environment's
AWS_* variables with dummy credentials and a closed-port endpoint, and makes
every ``boto3.Session`` client default to that closed port.  Because it lives in
``run()``, it applies under pytest, ``python -m unittest`` and running this
file directly; it does not depend on any conftest.py.  ``TestIsolation`` pins
it.  DDB calls are stubbed with botocore.stub.Stubber or patched.

Covered:
  1.  _guard_stage rejects non-staging stages
  2.  _guard_and_build refuses items whose vehicleId is not on the list
  3.  _guard_and_build passes items on the list and builds correct delete requests
  4.  _guard_and_build uses "fleetId" guard attribute for fleet rows
  5.  Dry-run makes zero mutating calls — Stubber raises on unexpected calls
  6.  _batch_delete retries UnprocessedItems with backoff
  7.  _batch_delete deletes all items when no unprocessed items
  8.  build-list writes correct JSON structure; no BatchWriteItem
  9.  Checkpoint save / load / clear round-trip
  10. _process_gsi_table guard failure aborts table (no BatchWriteItem) — dry mode
  11. _find_pk_with_sk handles sk_reserved=True via ExpressionAttributeNames
  12. _find_fleet_enrollment uses FLEET# prefix in KeyConditionExpression
  13. _process_fleet_enrollment guard extracts fleetId from PK correctly
  14. (retired 2026-10-23 with the VFO action-queue table)
  15. _process_gsi_table apply mode calls BatchWriteItem
  16. _exact_count single-segment pagination
  17. _exact_count multi-page sums all pages
  18. _exact_count parallel segments are summed
  19. _exact_count parallel segments paginates each segment
  20. _save_non_partner_keys writes JSONL files
  21. cmd_verify passes when partner=0 and keys present
  22. cmd_verify fails when partner rows remain
  23. cmd_verify fails when non-partner key missing
  24. cmd_verify count delta does not fail on growth
  --- NEW C3, C1, C2, W1-W6 tests ---
  25. _process_telemetry apply-mode guard: intruder → no BatchWriteItem (G2/G9)
  26. _process_telemetry dry-run: no BatchWriteItem (D1)
  27. _process_pk_with_sk_table apply-mode guard: intruder → no BatchWriteItem (G3/G10)
  28. _process_pk_with_sk_table dry-run: no BatchWriteItem (D2)
  29. (retired 2026-10-23 with the VFO action-queue table)
  30. (retired 2026-10-23 with the VFO action-queue table)
  31. _process_vehicles apply-mode guard: intruder → no BatchWriteItem (G6/G11)
  32. _process_fleets apply-mode guard: intruder → no BatchWriteItem (G7/G12)
  33. _process_fleets apply mode deletes partner row (G7 inverse)
  34. _process_telemetry resume: mid-vehicle crash re-processes vehicle (C1/C3-checkpoint)
  35. W2: fleet-enrollment guard refuses non-partner vehicle in partner fleet
  36. W2: _find_fleet_enrollment also queries vehicleId-index
  37. W5: build-list refuses to overwrite existing file without --rebaseline
  38. W5: _load_ids checks sha256 hash
  39. W5: _load_ids checks vehicle count
  40. W6: _guard_env refuses wrong account
  41. C1: cmd_apply refuses without completion marker
  42. C1: cmd_dry_run refuses to overwrite baseline without --rebaseline
  43. C1: cmd_verify fails on missing key file (not skip)
  44. C1: cmd_verify fails on negative non-partner delta
  45. C2: _verify_scan_partner_rows finds partner rows by full table scan
  46. (retired 2026-10-23 with the VFO action-queue table)
  47. W1: _process_gsi_table uses full 105-ID list
  48. _process_fleet_enrollment apply-mode deletes partner enrollment
"""
import contextlib
import gzip
import hashlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

import boto3
from botocore.exceptions import ClientError
from botocore.stub import Stubber

# Add deployment/scripts to path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import readonly_guard  # noqa: E402
import remove_oem1_partner_data as rmd  # noqa: E402


# ─── module-local isolation (cycle 3 C2/C3) ───────────────────────────────────
_REAL_SESSION = boto3.Session
_DEAD_ENDPOINT = "http://127.0.0.1:1"
_PATH_CONSTANTS = (
    "PARTNER_IDS_PATH", "BASELINE_PATH", "BASELINE_KEYS_DIR",
    "BASELINE_MARKER_PATH", "CHECKPOINT_DIR", "EXTRA_TEL_PATH", "EXT_BASELINE_PATH",
)


class _DeadEndpointSession(_REAL_SESSION):  # type: ignore[misc,valid-type]
    """boto3.Session whose clients default to a closed local port."""

    def client(self, service_name, *args, **kwargs):
        kwargs.setdefault("endpoint_url", _DEAD_ENDPOINT)
        return super().client(service_name, *args, **kwargs)


@contextlib.contextmanager
def _isolation():
    """Temp-dir path constants, dummy AWS env, closed-port boto3 clients."""
    # Not "oem1-...": on Linux TMPDIR is /tmp, and /tmp/oem1-test-* contains "/tmp/oem1", which
    # test_path_constants_redirected rejects as the real path (CMS prompt 473, CI image).
    with tempfile.TemporaryDirectory(prefix="rmd-test-") as tmp:
        env = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
        env.update({
            "AWS_CONFIG_FILE": os.path.join(tmp, "no_aws_config"),
            "AWS_SHARED_CREDENTIALS_FILE": os.path.join(tmp, "no_aws_credentials"),
            "AWS_ACCESS_KEY_ID": "testing",
            "AWS_SECRET_ACCESS_KEY": "testing",
            "AWS_DEFAULT_REGION": "us-west-2",
            "AWS_EC2_METADATA_DISABLED": "true",
            "AWS_ENDPOINT_URL": _DEAD_ENDPOINT,
        })
        paths = {name: os.path.join(tmp, os.path.basename(getattr(rmd, name)))
                 for name in _PATH_CONSTANTS}
        with patch.dict(os.environ, env, clear=True), \
             patch.multiple(rmd, **paths), \
             patch.object(boto3, "Session", _DeadEndpointSession):
            yield tmp


class _IsolatedTestCase(unittest.TestCase):
    """Base class for every test here; see the module docstring."""

    def run(self, result=None):
        with _isolation() as tmp:
            self.isolated_tmp = tmp
            return super().run(result)


ALL_KEYS = [  # independent of rmd.ALL_TABLE_KEYS on purpose
    "telemetry", "dtc_history", "service_history", "trips",
    "safety_events", "maintenance_alerts", "warranty_claims",
    "fleet_enrollment", "vehicles", "fleets",
]


def _sha(path: str) -> str:
    with open(path, "rb") as fh:
        return "sha256:" + hashlib.sha256(fh.read()).hexdigest()


TEST_VINS = [f"1ZZTESTVN{i:08d}" for i in range(48)]  # VIN-shaped, synthetic


def _full_ids() -> dict:
    ids = {
        "vehicle_ids": list(TEST_VINS),
        "vins": list(TEST_VINS),
        "extra_telemetry_ids": [f"u{i}" for i in range(57)],
        "fleet_id": rmd.FLEET_ID,
    }
    ids["sha256"] = rmd._list_hash(ids)
    return ids


EXT_SECTIONS = ["dms_fleet_membership", "dms_repair_orders", "dms_ro_rollups",
                "dms_lake_repair_orders", "dms_raw_files", "cvx_findings"]


def _minimal_ext_baseline() -> dict:
    return {
        "refused": 0,
        "dms_fleet_membership": {"partner": 1, "non_partner": 1,
                                 "partner_keys": [[TEST_VINS[0], rmd.FLEET_ID]]},
        "dms_repair_orders": {"partner": 1, "non_partner": 1, "partner_ro_ids": ["RO-P1"],
                              "non_partner_ro_ids": ["RO-N1"]},
        "dms_ro_rollups": {"rows": 1, "rows_naming_partner": 0},
        "dms_lake_repair_orders": {"partner": 1, "non_partner": 5, "snapshot_id": "123"},
        "dms_raw_files": {"bucket": "b", "prefixes": {
            "dms-staging-repair-orders/": {"non_partner_records": 0},
            "dms-staging-fleet-membership/": {"non_partner_records": 0}}},
        "cvx_findings": {"partner": 1, "non_partner": 1},
    }


def _write_baseline_set(ids, baseline=None, key_rows=None, marker_overrides=None, ext=None):
    """Write BASELINE_PATH, all 11 key files, the external baseline and a marker that passes the gate.

    Hashes are computed here, not by rmd, so the gate is checked against an
    independent oracle.  Returns the marker dict written.
    """
    baseline = baseline if baseline is not None else {k: 10 for k in ALL_KEYS}
    key_rows = key_rows or {}
    os.makedirs(rmd.BASELINE_KEYS_DIR, exist_ok=True)
    with open(rmd.BASELINE_PATH, "w") as f:
        json.dump(baseline, f)
    counts, hashes = {}, {}
    for k in ALL_KEYS:
        path = os.path.join(rmd.BASELINE_KEYS_DIR, f"{k}.jsonl")
        rows = key_rows.get(k, [])
        with open(path, "w") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")
        counts[k] = len(rows)
        hashes[k] = _sha(path)
    with open(rmd.EXT_BASELINE_PATH, "w") as f:
        json.dump(ext if ext is not None else _minimal_ext_baseline(), f)
    marker = {
        "completed_at": "2026-10-02T00:00:00Z",
        "table_key_counts": counts,
        "table_key_sha256": hashes,
        "baseline_sha256": _sha(rmd.BASELINE_PATH),
        "external_sha256": _sha(rmd.EXT_BASELINE_PATH),
        "list_hash": ids["sha256"],
    }
    marker.update(marker_overrides or {})
    with open(rmd.BASELINE_MARKER_PATH, "w") as f:
        json.dump(marker, f)
    return marker


def _read_marker_file() -> dict:
    with open(rmd.BASELINE_MARKER_PATH) as f:
        return json.load(f)


def _rewrite_marker(marker: dict) -> None:
    with open(rmd.BASELINE_MARKER_PATH, "w") as f:
        json.dump(marker, f)


def _fake_ext():
    return rmd.ExtClients(s3=MagicMock(name="s3"), lam=MagicMock(name="lambda"),
                          pipes=MagicMock(name="pipes"), athena=MagicMock(name="athena"))


def _no_call_client(service="dynamodb"):
    """A real client with an active Stubber and no queued responses.

    Any call raises UnStubbedResponseError, so a test that expects the code to
    stop before touching AWS fails by assertion if it does not.  Returns
    (client, stubber); the stubber is torn down with the client.
    """
    client = boto3.Session(region_name="us-west-2").client(service)
    stub = Stubber(client)
    stub.activate()
    return client, stub


# ─── helpers ──────────────────────────────────────────────────────────────────

def _resp_meta() -> dict:
    return {"ResponseMetadata": {"RequestId": "x", "HTTPStatusCode": 200, "HTTPHeaders": {}}}


def _query_resp(items, lek=None) -> dict:
    r = {"Items": items, "Count": len(items), "ScannedCount": len(items), **_resp_meta()}
    if lek:
        r["LastEvaluatedKey"] = lek
    return r


def _scan_resp(items, lek=None) -> dict:
    r = {"Items": items, "Count": len(items), "ScannedCount": len(items), **_resp_meta()}
    if lek:
        r["LastEvaluatedKey"] = lek
    return r


def _get_item_resp(item=None) -> dict:
    r: dict = {**_resp_meta()}
    if item:
        r["Item"] = item
    return r


def _bw_resp(unprocessed=None) -> dict:
    r: dict = {"UnprocessedItems": {}, **_resp_meta()}
    if unprocessed:
        r["UnprocessedItems"] = unprocessed
    return r


def _count_resp(count: int) -> dict:
    return {"Count": count, "ScannedCount": count, **_resp_meta()}


def _make_ids(vehicle_ids=None, extra_tel=None) -> dict:
    vehicle_ids = vehicle_ids or ["VIN001", "VIN002"]
    return {
        "vehicle_ids": vehicle_ids,
        "vins": vehicle_ids,
        "extra_telemetry_ids": extra_tel or [],
        "fleet_id": rmd.FLEET_ID,
    }


STAGE = "staging"


# ─── 1. Stage guard ───────────────────────────────────────────────────────────
class TestStageGuard(_IsolatedTestCase):
    def test_rejects_prod(self):
        with self.assertRaises(SystemExit):
            rmd._guard_stage("prod")

    def test_rejects_empty(self):
        with self.assertRaises(SystemExit):
            rmd._guard_stage("")

    def test_accepts_staging(self):
        rmd._guard_stage("staging")  # must not raise


# ─── 2. Guard refuses unknown vehicleId ──────────────────────────────────────
class TestGuardRefusal(_IsolatedTestCase):
    def test_unknown_vehicleid_is_refused(self):
        allowed = {"VIN001", "VIN002"}
        items = [
            {"vehicleId": {"S": "VIN001"}, "timestamp": {"N": "1000"}},
            {"vehicleId": {"S": "UNKNOWN_VIN"}, "timestamp": {"N": "1001"}},
        ]
        reqs, refused = rmd._guard_and_build(
            items, "vehicleId", allowed,
            lambda it: {"vehicleId": it["vehicleId"], "timestamp": it["timestamp"]},
        )
        self.assertEqual(refused, 1)
        self.assertEqual(len(reqs), 1)
        self.assertEqual(reqs[0]["DeleteRequest"]["Key"]["vehicleId"]["S"], "VIN001")

    def test_all_unknown_returns_empty_requests(self):
        items = [
            {"vehicleId": {"S": "BAD1"}, "timestamp": {"N": "1"}},
            {"vehicleId": {"S": "BAD2"}, "timestamp": {"N": "2"}},
        ]
        reqs, refused = rmd._guard_and_build(
            items, "vehicleId", {"VIN001"},
            lambda it: {"vehicleId": it["vehicleId"], "timestamp": it["timestamp"]},
        )
        self.assertEqual(refused, 2)
        self.assertEqual(reqs, [])


# ─── 3. Guard passes known vehicleId ─────────────────────────────────────────
class TestGuardPass(_IsolatedTestCase):
    def test_known_vehicleid_builds_correct_request(self):
        allowed = {"VIN001"}
        items = [{"vehicleId": {"S": "VIN001"}, "timestamp": {"N": "9999"}}]
        reqs, refused = rmd._guard_and_build(
            items, "vehicleId", allowed,
            lambda it: {"vehicleId": it["vehicleId"], "timestamp": it["timestamp"]},
        )
        self.assertEqual(refused, 0)
        self.assertEqual(len(reqs), 1)
        key = reqs[0]["DeleteRequest"]["Key"]
        self.assertEqual(key["vehicleId"]["S"], "VIN001")
        self.assertEqual(key["timestamp"]["N"], "9999")


# ─── 4. Guard uses fleetId attribute ─────────────────────────────────────────
class TestGuardFleetId(_IsolatedTestCase):
    def test_fleet_guard_uses_fleetid(self):
        allowed = {"oem1-staging-fleet"}
        items = [
            {"fleetId": {"S": "oem1-staging-fleet"}},
            {"fleetId": {"S": "other-fleet"}},
        ]
        reqs, refused = rmd._guard_and_build(
            items, "fleetId", allowed,
            lambda it: {"fleetId": it["fleetId"]},
        )
        self.assertEqual(refused, 1)
        self.assertEqual(len(reqs), 1)


# ─── 5. Dry-run makes no mutating calls ──────────────────────────────────────
class TestDryRunNoMutations(_IsolatedTestCase):
    def _make_tiny_ids(self):
        return _make_ids(vehicle_ids=["VIN001"], extra_tel=[])

    def test_process_gsi_table_dry_run_no_write(self):
        ids = self._make_tiny_ids()
        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")
        table = rmd._st(STAGE, "trips")
        with Stubber(ddb) as s:
            s.add_response(
                "query",
                _query_resp([{"tripId": {"S": "TRIP1"}, "vehicleId": {"S": "VIN001"}}]),
                expected_params={
                    "TableName": table,
                    "IndexName": "vehicleId-index",
                    "KeyConditionExpression": "vehicleId = :vid",
                    "ExpressionAttributeValues": {":vid": {"S": "VIN001"}},
                    "ProjectionExpression": "tripId,vehicleId",
                },
            )
            s.add_response("scan", _count_resp(100), {"TableName": table, "Select": "COUNT"})
            result = rmd._process_gsi_table(ddb, STAGE, ids, mode="dry",
                                             key="trips", suffix="trips", base_pk_attr="tripId")
            s.assert_no_pending_responses()
        self.assertEqual(result.found, 1)
        self.assertEqual(result.deleted, 0)

    def test_process_vehicles_dry_run_no_write(self):
        ids = self._make_tiny_ids()
        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")
        table = rmd._st(STAGE, "vehicles")
        with Stubber(ddb) as s:
            s.add_response(
                "get_item",
                _get_item_resp({"vehicleId": {"S": "VIN001"}}),
                {"TableName": table, "Key": {"vehicleId": {"S": "VIN001"}},
                 "ProjectionExpression": "vehicleId"},
            )
            s.add_response("scan", _count_resp(155), {"TableName": table, "Select": "COUNT"})
            result = rmd._process_vehicles(ddb, STAGE, ids, mode="dry")
            s.assert_no_pending_responses()
        self.assertEqual(result.found, 1)
        self.assertEqual(result.deleted, 0)


# ─── 6. BatchWriteItem retries UnprocessedItems ───────────────────────────────
class TestBatchDeleteRetry(_IsolatedTestCase):
    def test_retries_unprocessed_items(self):
        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")
        table = "test-table"
        req1 = {"DeleteRequest": {"Key": {"id": {"S": "1"}}}}
        req2 = {"DeleteRequest": {"Key": {"id": {"S": "2"}}}}
        with Stubber(ddb) as s:
            s.add_response("batch_write_item", _bw_resp(unprocessed={table: [req2]}),
                           {"RequestItems": {table: [req1, req2]}})
            s.add_response("batch_write_item", _bw_resp(), {"RequestItems": {table: [req2]}})
            with patch("time.sleep"):
                count = rmd._batch_delete(ddb, table, [req1, req2], "test")
        self.assertEqual(count, 2)

    def test_deletes_all_when_no_unprocessed(self):
        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")
        table = "test-table"
        requests = [{"DeleteRequest": {"Key": {"id": {"S": str(i)}}}} for i in range(3)]
        with Stubber(ddb) as s:
            s.add_response("batch_write_item", _bw_resp(), {"RequestItems": {table: requests}})
            count = rmd._batch_delete(ddb, table, requests, "test")
        self.assertEqual(count, 3)


# ─── 7. _batch_delete splits into chunks of BATCH_SIZE ───────────────────────
class TestBatchDeleteChunks(_IsolatedTestCase):
    def test_splits_26_items_into_two_batches(self):
        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")
        table = "test-table"
        requests = [{"DeleteRequest": {"Key": {"id": {"S": str(i)}}}} for i in range(26)]
        with Stubber(ddb) as s:
            s.add_response("batch_write_item", _bw_resp(), {"RequestItems": {table: requests[:25]}})
            s.add_response("batch_write_item", _bw_resp(), {"RequestItems": {table: requests[25:]}})
            count = rmd._batch_delete(ddb, table, requests, "test")
        self.assertEqual(count, 26)


# ─── 8. build-list writes correct JSON; no mutating calls ────────────────────
class TestBuildList(_IsolatedTestCase):
    def test_writes_correct_json_no_mutations(self):
        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")
        table = rmd._st(STAGE, "vehicles")
        # Build a 48-vehicle list so the count assertion passes
        vehicle_items = [
            {"vehicleId": {"S": f"VIN_{i:03d}"}, "vin": {"S": f"VIN_{i:03d}"}}
            for i in range(48)
        ]
        extra_ids = [f"uuid-{i:03d}" for i in range(57)]

        with Stubber(ddb) as s:
            s.add_response(
                "scan",
                _scan_resp(vehicle_items),
                expected_params={
                    "TableName": table,
                    "FilterExpression": "fleetId = :f",
                    "ExpressionAttributeValues": {":f": {"S": rmd.FLEET_ID}},
                    "ProjectionExpression": "vehicleId,#v",
                    "ExpressionAttributeNames": {"#v": "vin"},
                },
            )
            with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as tf:
                out_path = tf.name
            os.unlink(out_path)  # so write-once check doesn't fire
            extra_f = tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False)
            json.dump(extra_ids, extra_f)
            extra_f.close()

            with patch.object(rmd, "PARTNER_IDS_PATH", out_path), \
                 patch.object(rmd, "EXTRA_TEL_PATH", extra_f.name):
                rmd.cmd_build_list(ddb, STAGE, rebaseline=False)

        with open(out_path) as f:
            result = json.load(f)
        self.assertEqual(len(result["vehicle_ids"]), 48)
        self.assertEqual(len(result["extra_telemetry_ids"]), 57)
        self.assertEqual(result["fleet_id"], rmd.FLEET_ID)
        self.assertIn("sha256", result)
        self.assertTrue(result["sha256"].startswith("sha256:"))
        os.unlink(out_path)
        os.unlink(extra_f.name)


# ─── 9. Checkpoint round-trip ─────────────────────────────────────────────────
class TestCheckpoints(_IsolatedTestCase):
    def setUp(self):
        self._orig_dir = rmd.CHECKPOINT_DIR
        self._tmpdir = tempfile.mkdtemp()
        rmd.CHECKPOINT_DIR = self._tmpdir

    def tearDown(self):
        rmd.CHECKPOINT_DIR = self._orig_dir

    def test_save_load_clear(self):
        key = "test_table"
        data = {"completed_ids": ["A", "B"], "deleted_count": 42}
        rmd._cp_save(key, data)
        loaded = rmd._cp_load(key)
        self.assertEqual(loaded, data)
        rmd._cp_clear(key)
        self.assertIsNone(rmd._cp_load(key))

    def test_load_returns_none_when_missing(self):
        self.assertIsNone(rmd._cp_load("nonexistent"))


# ─── 10. GSI guard failure aborts table — dry mode ───────────────────────────
class TestGsiGuardFailureAbortsTable(_IsolatedTestCase):
    def test_guard_failure_prevents_any_delete(self):
        ids = _make_ids(vehicle_ids=["VIN001"])
        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")
        table = rmd._st(STAGE, "trips")
        with Stubber(ddb) as s:
            s.add_response(
                "query",
                _query_resp([
                    {"tripId": {"S": "TRIP1"}, "vehicleId": {"S": "VIN001"}},
                    {"tripId": {"S": "TRIP9"}, "vehicleId": {"S": "INTRUDER"}},
                ]),
                expected_params={
                    "TableName": table,
                    "IndexName": "vehicleId-index",
                    "KeyConditionExpression": "vehicleId = :vid",
                    "ExpressionAttributeValues": {":vid": {"S": "VIN001"}},
                    "ProjectionExpression": "tripId,vehicleId",
                },
            )
            s.add_response("scan", _count_resp(100), {"TableName": table, "Select": "COUNT"})
            result = rmd._process_gsi_table(ddb, STAGE, ids, mode="dry",
                                             key="trips", suffix="trips", base_pk_attr="tripId")
            s.assert_no_pending_responses()
        self.assertEqual(result.refused, 1)
        self.assertEqual(result.deleted, 0)


# ─── 11. sk_reserved uses ExpressionAttributeNames ───────────────────────────
class TestSkReservedWord(_IsolatedTestCase):
    def test_sk_reserved_aliases_timestamp(self):
        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")
        table = rmd._st(STAGE, "telemetry")
        vid = "VIN001"
        with Stubber(ddb) as s:
            s.add_response(
                "query",
                _query_resp([{"vehicleId": {"S": vid}, "timestamp": {"N": "1000"}}]),
                expected_params={
                    "TableName": table,
                    "KeyConditionExpression": "vehicleId = :pk",
                    "ExpressionAttributeValues": {":pk": {"S": vid}},
                    "ProjectionExpression": "vehicleId,#sk_alias",
                    "ExpressionAttributeNames": {"#sk_alias": "timestamp"},
                },
            )
            items = rmd._find_pk_with_sk(
                ddb, table, pk_attr="vehicleId", pk_type="S",
                sk_attr="timestamp", sk_type="N", id_list=[vid], sk_reserved=True,
            )
        self.assertEqual(len(items), 1)


# ─── 12. Fleet enrollment query uses FLEET# prefix ───────────────────────────
class TestFleetEnrollmentQuery(_IsolatedTestCase):
    def test_uses_fleet_prefix_in_pk(self):
        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")
        table = rmd._st(STAGE, "fleet-enrollment")
        expected_pk = f"FLEET#{rmd.FLEET_ID}"
        with Stubber(ddb) as s:
            # Fleet PK query (no vid_list passed → no vehicleId-index queries)
            s.add_response(
                "query",
                _query_resp([{"PK": {"S": expected_pk}, "SK": {"S": "VEHICLE#VIN001"},
                              "vehicleId": {"S": "VIN001"}, "fleetId": {"S": rmd.FLEET_ID}}]),
                expected_params={
                    "TableName": table,
                    "KeyConditionExpression": "#pk = :pk",
                    "ExpressionAttributeValues": {":pk": {"S": expected_pk}},
                    "ExpressionAttributeNames": {"#pk": "PK", "#sk": "SK"},
                    "ProjectionExpression": "#pk,#sk,vehicleId,fleetId",
                },
            )
            items = rmd._find_fleet_enrollment(ddb, table, vid_list=None)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["PK"]["S"], expected_pk)


# ─── 13. Fleet enrollment guard extracts fleetId from PK (original test) ─────
class TestFleetEnrollmentGuard(_IsolatedTestCase):
    def test_guard_extracts_fleetid_from_pk(self):
        ids = _make_ids()
        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")
        table = rmd._st(STAGE, "fleet-enrollment")
        good_pk = f"FLEET#{rmd.FLEET_ID}"
        bad_pk = "FLEET#other-fleet"
        with Stubber(ddb) as s:
            # Fleet PK query
            s.add_response(
                "query",
                _query_resp([
                    {"PK": {"S": good_pk}, "SK": {"S": "VEHICLE#VIN001"},
                     "vehicleId": {"S": "VIN001"}, "fleetId": {"S": rmd.FLEET_ID}},
                    {"PK": {"S": bad_pk}, "SK": {"S": "VEHICLE#VIN999"},
                     "vehicleId": {"S": "VIN999"}, "fleetId": {"S": "other-fleet"}},
                ]),
                expected_params={
                    "TableName": table,
                    "KeyConditionExpression": "#pk = :pk",
                    "ExpressionAttributeValues": {":pk": {"S": good_pk}},
                    "ExpressionAttributeNames": {"#pk": "PK", "#sk": "SK"},
                    "ProjectionExpression": "#pk,#sk,vehicleId,fleetId",
                },
            )
            # vehicleId-index queries for VIN001, VIN002 (from vid_list)
            for vid in ids["vehicle_ids"]:
                s.add_response(
                    "query",
                    _query_resp([]),
                    expected_params={
                        "TableName": table,
                        "IndexName": "vehicleId-index",
                        "KeyConditionExpression": "vehicleId = :vid",
                        "ExpressionAttributeValues": {":vid": {"S": vid}},
                        "ExpressionAttributeNames": {"#pk": "PK", "#sk": "SK"},
                        "ProjectionExpression": "#pk,#sk,vehicleId,fleetId",
                    },
                )
            s.add_response("scan", _count_resp(155), {"TableName": table, "Select": "COUNT"})
            result = rmd._process_fleet_enrollment(ddb, STAGE, ids, mode="dry")
            s.assert_no_pending_responses()
        # bad_pk item is refused (fleet != partner fleet)
        self.assertEqual(result.refused, 1)
        self.assertEqual(result.found, 1)
        self.assertEqual(result.deleted, 0)


# ─── 15. _process_gsi_table apply mode calls BatchWriteItem ──────────────────
class TestGsiTableApply(_IsolatedTestCase):
    def test_apply_mode_calls_batch_write_item(self):
        ids = _make_ids(vehicle_ids=["VIN001"])
        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")
        table = rmd._st(STAGE, "trips")
        with Stubber(ddb) as s:
            s.add_response(
                "query",
                _query_resp([{"tripId": {"S": "TRIP1"}, "vehicleId": {"S": "VIN001"}}]),
                expected_params={
                    "TableName": table, "IndexName": "vehicleId-index",
                    "KeyConditionExpression": "vehicleId = :vid",
                    "ExpressionAttributeValues": {":vid": {"S": "VIN001"}},
                    "ProjectionExpression": "tripId,vehicleId",
                },
            )
            s.add_response("scan", _count_resp(100), {"TableName": table, "Select": "COUNT"})
            s.add_response(
                "batch_write_item", _bw_resp(),
                {"RequestItems": {table: [{"DeleteRequest": {"Key": {"tripId": {"S": "TRIP1"}}}}]}},
            )
            result = rmd._process_gsi_table(ddb, STAGE, ids, mode="apply",
                                             key="trips", suffix="trips", base_pk_attr="tripId")
            s.assert_no_pending_responses()
        self.assertEqual(result.deleted, 1)
        self.assertEqual(result.refused, 0)


# ─── 16-19. _exact_count ─────────────────────────────────────────────────────
class TestExactCountSingleSegment(_IsolatedTestCase):
    def test_single_page_returns_count(self):
        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")
        with Stubber(ddb) as s:
            s.add_response("scan", _count_resp(42), {"TableName": "t", "Select": "COUNT"})
            self.assertEqual(rmd._exact_count(ddb, "t"), 42)

    def test_multi_page_sums_all_pages(self):
        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")
        lek = {"vehicleId": {"S": "cursor"}}
        with Stubber(ddb) as s:
            s.add_response("scan",
                           {"Count": 100, "ScannedCount": 100, "LastEvaluatedKey": lek, **_resp_meta()},
                           {"TableName": "t", "Select": "COUNT"})
            s.add_response("scan", _count_resp(37),
                           {"TableName": "t", "Select": "COUNT", "ExclusiveStartKey": lek})
            self.assertEqual(rmd._exact_count(ddb, "t"), 137)


class TestExactCountParallelSegments(_IsolatedTestCase):
    def test_parallel_segments_are_summed(self):
        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")
        with Stubber(ddb) as s:
            for seg in range(rmd.TELEMETRY_PARALLEL_SEGMENTS):
                s.add_response("scan", _count_resp(25),
                               {"TableName": "t", "Select": "COUNT",
                                "Segment": seg, "TotalSegments": rmd.TELEMETRY_PARALLEL_SEGMENTS})
            self.assertEqual(rmd._exact_count(ddb, "t", rmd.TELEMETRY_PARALLEL_SEGMENTS),
                             25 * rmd.TELEMETRY_PARALLEL_SEGMENTS)

    def test_parallel_segments_paginates_each_segment(self):
        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")
        lek = {"vehicleId": {"S": "cursor"}}
        with Stubber(ddb) as s:
            s.add_response("scan",
                           {"Count": 10, "LastEvaluatedKey": lek, **_resp_meta()},
                           {"TableName": "t", "Select": "COUNT", "Segment": 0, "TotalSegments": 2})
            s.add_response("scan", _count_resp(5),
                           {"TableName": "t", "Select": "COUNT", "Segment": 0, "TotalSegments": 2,
                            "ExclusiveStartKey": lek})
            s.add_response("scan", _count_resp(8),
                           {"TableName": "t", "Select": "COUNT", "Segment": 1, "TotalSegments": 2})
            self.assertEqual(rmd._exact_count(ddb, "t", 2), 23)


# ─── 20. _save_non_partner_keys writes JSONL files ───────────────────────────
class TestSaveNonPartnerKeys(_IsolatedTestCase):
    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()
        self._orig_dir = rmd.BASELINE_KEYS_DIR
        rmd.BASELINE_KEYS_DIR = self._tmpdir

    def tearDown(self):
        rmd.BASELINE_KEYS_DIR = self._orig_dir

    def test_vehicles_non_partner_keys_saved(self):
        ids = _make_ids(vehicle_ids=["PARTNER-VID"], extra_tel=[])
        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")
        suffixes_stub = [
            (rmd._st(STAGE, "telemetry"),
             [{"vehicleId": {"S": "PARTNER-VID"}, "timestamp": {"N": "1"}},
              {"vehicleId": {"S": "NON-PARTNER-VID"}, "timestamp": {"N": "2"}}]),
            (rmd._st(STAGE, "dtc-history"),     []),
            (rmd._st(STAGE, "service-history"), []),
            (rmd._st(STAGE, "trips"),           []),
            (rmd._st(STAGE, "safety-events"),   []),
            (rmd._st(STAGE, "maintenance-alerts"), []),
            (rmd._st(STAGE, "warranty-claims"), []),
            (rmd._st(STAGE, "fleet-enrollment"), []),
            (rmd._st(STAGE, "vehicles"),
             [{"vehicleId": {"S": "PARTNER-VID"}},
              {"vehicleId": {"S": "NON-PARTNER-VID"}}]),
            (rmd._st(STAGE, "fleets"), []),
        ]
        with Stubber(ddb) as s:
            for (_tname, items) in suffixes_stub:
                s.add_response("scan", _scan_resp(items))
            key_counts = rmd._save_non_partner_keys(ddb, STAGE, ids)

        vehicles_path = rmd._nk_path("vehicles")
        self.assertTrue(os.path.exists(vehicles_path))
        keys = [json.loads(line) for line in open(vehicles_path) if line.strip()]
        vids = [k["vehicleId"]["S"] for k in keys]
        self.assertIn("NON-PARTNER-VID", vids)
        self.assertNotIn("PARTNER-VID", vids)
        # C1: returns key counts
        self.assertIn("vehicles", key_counts)
        self.assertEqual(key_counts["vehicles"], 1)

    def test_telemetry_partner_excluded(self):
        ids = _make_ids(vehicle_ids=["PARTNER-VID"], extra_tel=[])
        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")
        with Stubber(ddb) as s:
            s.add_response("scan", _scan_resp([
                {"vehicleId": {"S": "PARTNER-VID"}, "timestamp": {"N": "100"}},
                {"vehicleId": {"S": "SAFE-VID"}, "timestamp": {"N": "200"}},
            ]))
            for _ in range(9):
                s.add_response("scan", _scan_resp([]))
            rmd._save_non_partner_keys(ddb, STAGE, ids)
        tel_path = rmd._nk_path("telemetry")
        keys = [json.loads(line) for line in open(tel_path) if line.strip()]
        vids = [(k.get("vehicleId") or {}).get("S") for k in keys]
        self.assertIn("SAFE-VID", vids)
        self.assertNotIn("PARTNER-VID", vids)


# ─── 21-24. cmd_verify ───────────────────────────────────────────────────────
class TestCmdVerifyBehavior(_IsolatedTestCase):
    """cmd_verify against a complete, valid baseline set (all 10 tables)."""

    EXT_FAIL: tuple = ()
    BASELINE = {"telemetry": 200, "dtc_history": 50, "service_history": 30,
                "trips": 80, "safety_events": 5, "maintenance_alerts": 3,
                "warranty_claims": 10,
                "fleet_enrollment": 100, "vehicles": 10, "fleets": 4}

    def _tables(self):
        return {rmd._st(STAGE, s): k for k, s in [
            ("telemetry", "telemetry"), ("dtc_history", "dtc-history"),
            ("service_history", "service-history"), ("trips", "trips"),
            ("safety_events", "safety-events"), ("maintenance_alerts", "maintenance-alerts"),
            ("warranty_claims", "warranty-claims"), ("fleet_enrollment", "fleet-enrollment"),
            ("vehicles", "vehicles"), ("fleets", "fleets")]}

    def _run(self, violations=None, count_extra=0, nk=(0, 0)):
        ids = _full_ids()
        _write_baseline_set(ids, baseline=dict(self.BASELINE))
        tables = self._tables()
        violations = violations or {k: 0 for k in ALL_KEYS}

        def _count(_ddb, tname, *_a, **_k):
            key = tables[tname]
            return self.BASELINE[key] + violations.get(key, 0) + count_extra

        ddb, _stub = _no_call_client()
        out, err = io.StringIO(), io.StringIO()
        with patch.object(rmd, "_load_ids", return_value=ids), \
             patch.object(rmd, "_verify_scan_partner_rows", return_value=violations), \
             patch.object(rmd, "_exact_count", side_effect=_count), \
             patch.object(rmd, "_verify_non_partner_keys", return_value=nk), \
             patch.object(rmd, "_ext_verify", return_value=list(self.EXT_FAIL)), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rmd.cmd_verify(ddb, STAGE, ext=_fake_ext())
                code = None
            except SystemExit as e:
                code = e.code
        return code, out.getvalue(), err.getvalue()

    def test_verify_passes_when_partner_zero_and_keys_present(self):
        code, out, _ = self._run()
        self.assertIsNone(code)
        self.assertIn("(a) Partner rows = 0:              PASS", out)
        self.assertIn("(b) Non-partner keys all present:  PASS", out)

    def test_verify_fails_when_partner_rows_remain(self):
        v = {k: 0 for k in ALL_KEYS}
        v["telemetry"] = 5
        code, out, _ = self._run(violations=v)
        self.assertEqual(code, 1)
        self.assertIn("(a) Partner rows = 0:              FAIL", out)
        self.assertIn("(b) Non-partner keys all present:  PASS", out)

    def test_verify_fails_when_non_partner_key_missing(self):
        code, out, _ = self._run(nk=(1, 1))
        self.assertEqual(code, 1)
        self.assertIn("(a) Partner rows = 0:              PASS", out)
        self.assertIn("(b) Non-partner keys all present:  FAIL", out)

    def test_verify_count_delta_does_not_fail_on_growth(self):
        """A positive delta (live writers) must NOT fail."""
        code, out, _ = self._run(count_extra=5)
        self.assertIsNone(code)
        self.assertIn("(b) Non-partner keys all present:  PASS", out)

    def test_verify_fails_when_an_external_surface_fails(self):
        """Scope extension: (a) and (b) pass, an external check fails → exit 1."""
        self.EXT_FAIL = ("cvx_findings",)
        code, out, _ = self._run()
        self.assertEqual(code, 1)
        self.assertIn("(a) Partner rows = 0:              PASS", out)
        self.assertIn("(c) Outside CMS:                   FAIL — ['cvx_findings']", out)

    def test_verify_guards_athena_select_only(self):
        with patch.object(rmd, "install_athena_guard") as iag:
            self._run()
        self.assertEqual(iag.call_count, 1)
        self.assertEqual(iag.call_args.kwargs, {})

    def test_verify_requires_external_clients(self):
        ids = _full_ids()
        _write_baseline_set(ids)
        ddb, _stub = _no_call_client()
        with patch.object(rmd, "_load_ids", return_value=ids):
            with self.assertRaises(SystemExit) as ctx:
                rmd.cmd_verify(ddb, STAGE)
        self.assertIn("needs the external", str(ctx.exception.code))


# ═══════════════════════════════════════════════════════════════════════════════
# NEW TESTS for C3, C1, C2, W1–W6
# ═══════════════════════════════════════════════════════════════════════════════

# ─── 25. _process_telemetry apply-mode guard: intruder → no BatchWriteItem ───
# Catches mutations G2 (guard bypassed) and G9 (elif→if)
class TestTelemetryApplyGuard(_IsolatedTestCase):
    def test_intruder_in_telemetry_aborts_no_batch_write(self):
        """apply mode: intruder item returned for VIN001 → refused=1 → no BatchWriteItem.

        Mutation: if guard always accepts (G2) or elif→if (G9), batch_write_item
        would be called and the Stubber would raise on the unqueued call.
        """
        ids = _make_ids(vehicle_ids=["VIN001"], extra_tel=[])
        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")
        table = rmd._st(STAGE, "telemetry")

        with Stubber(ddb) as s:
            # Telemetry query for VIN001 returns an intruder item
            s.add_response(
                "query",
                _query_resp([
                    {"vehicleId": {"S": "VIN001"}, "timestamp": {"N": "1000"}},
                    {"vehicleId": {"S": "INTRUDER"}, "timestamp": {"N": "1001"}},
                ]),
                expected_params={
                    "TableName": table,
                    "KeyConditionExpression": "vehicleId = :pk",
                    "ExpressionAttributeValues": {":pk": {"S": "VIN001"}},
                    "ProjectionExpression": "vehicleId,#sk_alias",
                    "ExpressionAttributeNames": {"#sk_alias": "timestamp"},
                },
            )
            s.add_response("scan", _count_resp(999),
                           {"TableName": table, "Select": "COUNT",
                            "Segment": 0, "TotalSegments": rmd.TELEMETRY_PARALLEL_SEGMENTS})
            s.add_response("scan", _count_resp(0),
                           {"TableName": table, "Select": "COUNT",
                            "Segment": 1, "TotalSegments": rmd.TELEMETRY_PARALLEL_SEGMENTS})
            s.add_response("scan", _count_resp(0),
                           {"TableName": table, "Select": "COUNT",
                            "Segment": 2, "TotalSegments": rmd.TELEMETRY_PARALLEL_SEGMENTS})
            s.add_response("scan", _count_resp(0),
                           {"TableName": table, "Select": "COUNT",
                            "Segment": 3, "TotalSegments": rmd.TELEMETRY_PARALLEL_SEGMENTS})
            # batch_write_item is NOT queued — Stubber raises if called
            result = rmd._process_telemetry(ddb, STAGE, ids, mode="apply")
            s.assert_no_pending_responses()
        self.assertEqual(result.refused, 1)
        self.assertEqual(result.deleted, 0)


# ─── 26. _process_telemetry dry-run: no BatchWriteItem ───────────────────────
# Catches mutation D1 (dry run deletes in telemetry)
class TestTelemetryDryRun(_IsolatedTestCase):
    def test_dry_run_no_batch_write(self):
        """dry mode: partner item found → no BatchWriteItem (D1 mutation)."""
        ids = _make_ids(vehicle_ids=["VIN001"], extra_tel=[])
        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")
        table = rmd._st(STAGE, "telemetry")

        with Stubber(ddb) as s:
            s.add_response(
                "query",
                _query_resp([{"vehicleId": {"S": "VIN001"}, "timestamp": {"N": "1000"}}]),
                expected_params={
                    "TableName": table,
                    "KeyConditionExpression": "vehicleId = :pk",
                    "ExpressionAttributeValues": {":pk": {"S": "VIN001"}},
                    "ProjectionExpression": "vehicleId,#sk_alias",
                    "ExpressionAttributeNames": {"#sk_alias": "timestamp"},
                },
            )
            for seg in range(rmd.TELEMETRY_PARALLEL_SEGMENTS):
                s.add_response("scan", _count_resp(500 if seg == 0 else 0),
                               {"TableName": table, "Select": "COUNT",
                                "Segment": seg, "TotalSegments": rmd.TELEMETRY_PARALLEL_SEGMENTS})
            result = rmd._process_telemetry(ddb, STAGE, ids, mode="dry")
            s.assert_no_pending_responses()
        self.assertEqual(result.found, 1)
        self.assertEqual(result.deleted, 0)


# ─── 27. _process_pk_with_sk_table apply-mode guard ──────────────────────────
# Catches mutations G3 (dtc/service guard bypassed), G10/G11 (elif→if)
class TestPkSkTableApplyGuard(_IsolatedTestCase):
    def test_intruder_aborts_no_batch_write(self):
        """apply mode: intruder returned → refused=1 → no BatchWriteItem."""
        ids = _make_ids(vehicle_ids=["VIN001"], extra_tel=[])
        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")
        table = rmd._st(STAGE, "dtc-history")

        with Stubber(ddb) as s:
            s.add_response(
                "query",
                _query_resp([
                    {"vehicleId": {"S": "VIN001"}, "timestamp": {"N": "1000"}},
                    {"vehicleId": {"S": "INTRUDER"}, "timestamp": {"N": "1001"}},
                ]),
                expected_params={
                    "TableName": table,
                    "KeyConditionExpression": "vehicleId = :pk",
                    "ExpressionAttributeValues": {":pk": {"S": "VIN001"}},
                    "ProjectionExpression": "vehicleId,#sk_alias",
                    "ExpressionAttributeNames": {"#sk_alias": "timestamp"},
                },
            )
            s.add_response("scan", _count_resp(500), {"TableName": table, "Select": "COUNT"})
            result = rmd._process_pk_with_sk_table(
                ddb, STAGE, ids, mode="apply",
                key="dtc_history", suffix="dtc-history",
                pk_attr="vehicleId", pk_type="S",
                sk_attr="timestamp", sk_type="N", sk_reserved=True,
            )
            s.assert_no_pending_responses()
        self.assertEqual(result.refused, 1)
        self.assertEqual(result.deleted, 0)


# ─── 28. _process_pk_with_sk_table dry-run: no BatchWriteItem ────────────────
# Catches mutation D2
class TestPkSkTableDryRun(_IsolatedTestCase):
    def test_dry_run_no_batch_write(self):
        ids = _make_ids(vehicle_ids=["VIN001"], extra_tel=[])
        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")
        table = rmd._st(STAGE, "service-history")

        with Stubber(ddb) as s:
            s.add_response(
                "query",
                _query_resp([{"vehicleId": {"S": "VIN001"}, "serviceDate": {"S": "2024-01-01"}}]),
                expected_params={
                    "TableName": table,
                    "KeyConditionExpression": "vehicleId = :pk",
                    "ExpressionAttributeValues": {":pk": {"S": "VIN001"}},
                    "ProjectionExpression": "vehicleId,serviceDate",
                },
            )
            s.add_response("scan", _count_resp(200), {"TableName": table, "Select": "COUNT"})
            result = rmd._process_pk_with_sk_table(
                ddb, STAGE, ids, mode="dry",
                key="service_history", suffix="service-history",
                pk_attr="vehicleId", pk_type="S",
                sk_attr="serviceDate", sk_type="S", sk_reserved=False,
            )
            s.assert_no_pending_responses()
        self.assertEqual(result.found, 1)
        self.assertEqual(result.deleted, 0)


# ─── 31. _process_vehicles apply-mode guard ──────────────────────────────────
# Catches mutations G6 (vehicles guard bypassed), G11 (elif→if)
class TestVehiclesApplyGuard(_IsolatedTestCase):
    def test_intruder_returned_by_get_item_aborts(self):
        """apply mode: GetItem returns item with unexpected vehicleId → refused=1 → no BatchWriteItem."""
        ids = _make_ids(vehicle_ids=["VIN001"])
        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")
        table = rmd._st(STAGE, "vehicles")

        with Stubber(ddb) as s:
            # GetItem for VIN001 returns an item with vehicleId=INTRUDER (simulates a key mismatch)
            s.add_response(
                "get_item",
                _get_item_resp({"vehicleId": {"S": "INTRUDER"}}),
                {"TableName": table, "Key": {"vehicleId": {"S": "VIN001"}},
                 "ProjectionExpression": "vehicleId"},
            )
            # ids has only VIN001 — no VIN002 GetItem
            s.add_response("scan", _count_resp(10), {"TableName": table, "Select": "COUNT"})
            result = rmd._process_vehicles(ddb, STAGE, ids, mode="apply")
            s.assert_no_pending_responses()
        self.assertEqual(result.refused, 1)
        self.assertEqual(result.deleted, 0)


# ─── 32. _process_fleets apply-mode guard ────────────────────────────────────
# Catches mutations G7 (fleets guard bypassed), G12 (elif→if)
class TestFleetsApplyGuard(_IsolatedTestCase):
    def test_wrong_fleet_id_aborts(self):
        """apply mode: GetItem returns wrong fleetId → refused=1 → no BatchWriteItem."""
        ids = _make_ids(vehicle_ids=["VIN001"])
        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")
        table = rmd._st(STAGE, "fleets")

        with Stubber(ddb) as s:
            # GetItem returns a fleet with wrong fleetId
            s.add_response(
                "get_item",
                _get_item_resp({"fleetId": {"S": "intruder-fleet"}}),
                {"TableName": table, "Key": {"fleetId": {"S": rmd.FLEET_ID}},
                 "ProjectionExpression": "fleetId"},
            )
            s.add_response("scan", _count_resp(5), {"TableName": table, "Select": "COUNT"})
            result = rmd._process_fleets(ddb, STAGE, ids, mode="apply")
            s.assert_no_pending_responses()
        self.assertEqual(result.refused, 1)
        self.assertEqual(result.deleted, 0)


# ─── 33. _process_fleets apply mode deletes partner row ──────────────────────
class TestFleetsApplyDeletes(_IsolatedTestCase):
    def test_apply_deletes_partner_fleet(self):
        """apply mode: partner fleet returned → BatchWriteItem called."""
        ids = _make_ids(vehicle_ids=["VIN001"])
        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")
        table = rmd._st(STAGE, "fleets")

        with Stubber(ddb) as s:
            s.add_response(
                "get_item",
                _get_item_resp({"fleetId": {"S": rmd.FLEET_ID}}),
                {"TableName": table, "Key": {"fleetId": {"S": rmd.FLEET_ID}},
                 "ProjectionExpression": "fleetId"},
            )
            s.add_response("scan", _count_resp(1), {"TableName": table, "Select": "COUNT"})
            s.add_response(
                "batch_write_item", _bw_resp(),
                {"RequestItems": {table: [{"DeleteRequest": {"Key": {"fleetId": {"S": rmd.FLEET_ID}}}}]}},
            )
            result = rmd._process_fleets(ddb, STAGE, ids, mode="apply")
            s.assert_no_pending_responses()
        self.assertEqual(result.deleted, 1)
        self.assertEqual(result.refused, 0)


# ─── 34. _process_telemetry resume: crash re-processes vehicle ───────────────
# Catches mutation C1 (checkpoint before delete)
class TestTelemetryResume(_IsolatedTestCase):
    """After a crash during VIN001 delete, VIN001 must be re-processed (not skipped)."""

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()
        self._orig_dir = rmd.CHECKPOINT_DIR
        rmd.CHECKPOINT_DIR = self._tmpdir

    def tearDown(self):
        rmd.CHECKPOINT_DIR = self._orig_dir

    def test_incomplete_vehicle_is_reprocessed(self):
        """Checkpoint saved AFTER delete; crash during delete → VIN001 re-queried on resume."""
        ids = _make_ids(vehicle_ids=["VIN001", "VIN002"], extra_tel=[])
        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")
        table = rmd._st(STAGE, "telemetry")

        # Simulate checkpoint from a prior partial run: VIN002 is done, VIN001 is not.
        # (VIN001 was being processed when the crash happened.)
        rmd._cp_save("telemetry", {"completed_ids": ["VIN002"], "deleted_count": 5})

        with Stubber(ddb) as s:
            # VIN001 must be re-queried (not skipped)
            s.add_response(
                "query",
                _query_resp([{"vehicleId": {"S": "VIN001"}, "timestamp": {"N": "999"}}]),
                expected_params={
                    "TableName": table,
                    "KeyConditionExpression": "vehicleId = :pk",
                    "ExpressionAttributeValues": {":pk": {"S": "VIN001"}},
                    "ProjectionExpression": "vehicleId,#sk_alias",
                    "ExpressionAttributeNames": {"#sk_alias": "timestamp"},
                },
            )
            s.add_response(
                "batch_write_item", _bw_resp(),
                {"RequestItems": {table: [
                    {"DeleteRequest": {"Key": {"vehicleId": {"S": "VIN001"}, "timestamp": {"N": "999"}}}}
                ]}},
            )
            for seg in range(rmd.TELEMETRY_PARALLEL_SEGMENTS):
                s.add_response("scan", _count_resp(100 if seg == 0 else 0),
                               {"TableName": table, "Select": "COUNT",
                                "Segment": seg, "TotalSegments": rmd.TELEMETRY_PARALLEL_SEGMENTS})
            result = rmd._process_telemetry(ddb, STAGE, ids, mode="apply")
            s.assert_no_pending_responses()
        # VIN001 deleted in this run; VIN002 was already done (5 + 1 = 6 total)
        self.assertEqual(result.deleted, 6)


# ─── 35. W2: fleet-enrollment guard refuses non-partner vehicle ───────────────
class TestFleetEnrollmentSkVehicleGuard(_IsolatedTestCase):
    def test_non_partner_vehicle_in_partner_fleet_is_refused(self):
        """W2: SK vehicle must be on the partner list; non-partner vehicle is refused."""
        ids = _make_ids(vehicle_ids=["VIN001"])
        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")
        table = rmd._st(STAGE, "fleet-enrollment")
        good_pk = f"FLEET#{rmd.FLEET_ID}"

        with Stubber(ddb) as s:
            # Fleet PK query returns VIN001 (partner) and NON_PARTNER (not on list)
            s.add_response(
                "query",
                _query_resp([
                    {"PK": {"S": good_pk}, "SK": {"S": "VEHICLE#VIN001"},
                     "vehicleId": {"S": "VIN001"}, "fleetId": {"S": rmd.FLEET_ID}},
                    {"PK": {"S": good_pk}, "SK": {"S": "VEHICLE#NON_PARTNER"},
                     "vehicleId": {"S": "NON_PARTNER"}, "fleetId": {"S": rmd.FLEET_ID}},
                ]),
                expected_params={
                    "TableName": table,
                    "KeyConditionExpression": "#pk = :pk",
                    "ExpressionAttributeValues": {":pk": {"S": good_pk}},
                    "ExpressionAttributeNames": {"#pk": "PK", "#sk": "SK"},
                    "ProjectionExpression": "#pk,#sk,vehicleId,fleetId",
                },
            )
            # vehicleId-index query for VIN001 (vid_list has only VIN001)
            s.add_response(
                "query",
                _query_resp([]),
                expected_params={
                    "TableName": table,
                    "IndexName": "vehicleId-index",
                    "KeyConditionExpression": "vehicleId = :vid",
                    "ExpressionAttributeValues": {":vid": {"S": "VIN001"}},
                    "ExpressionAttributeNames": {"#pk": "PK", "#sk": "SK"},
                    "ProjectionExpression": "#pk,#sk,vehicleId,fleetId",
                },
            )
            s.add_response("scan", _count_resp(2), {"TableName": table, "Select": "COUNT"})
            # No batch_write_item queued — guard fires on NON_PARTNER, table aborted
            result = rmd._process_fleet_enrollment(ddb, STAGE, ids, mode="apply")
            s.assert_no_pending_responses()
        self.assertEqual(result.refused, 1)
        self.assertEqual(result.deleted, 0)


# ─── 36. W2: _find_fleet_enrollment also queries vehicleId-index ─────────────
class TestFleetEnrollmentGsiQuery(_IsolatedTestCase):
    def test_also_queries_vehicleid_index(self):
        """W2: _find_fleet_enrollment deduplicates and returns items from both queries."""
        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")
        table = rmd._st(STAGE, "fleet-enrollment")
        good_pk = f"FLEET#{rmd.FLEET_ID}"
        other_pk = "FLEET#other-fleet"

        with Stubber(ddb) as s:
            # Fleet PK query: VIN001 in partner fleet
            s.add_response(
                "query",
                _query_resp([{"PK": {"S": good_pk}, "SK": {"S": "VEHICLE#VIN001"},
                              "vehicleId": {"S": "VIN001"}, "fleetId": {"S": rmd.FLEET_ID}}]),
                expected_params={
                    "TableName": table,
                    "KeyConditionExpression": "#pk = :pk",
                    "ExpressionAttributeValues": {":pk": {"S": good_pk}},
                    "ExpressionAttributeNames": {"#pk": "PK", "#sk": "SK"},
                    "ProjectionExpression": "#pk,#sk,vehicleId,fleetId",
                },
            )
            # vehicleId-index for VIN001: same item (already seen, deduplicated)
            s.add_response(
                "query",
                _query_resp([{"PK": {"S": good_pk}, "SK": {"S": "VEHICLE#VIN001"},
                              "vehicleId": {"S": "VIN001"}, "fleetId": {"S": rmd.FLEET_ID}}]),
                expected_params={
                    "TableName": table,
                    "IndexName": "vehicleId-index",
                    "KeyConditionExpression": "vehicleId = :vid",
                    "ExpressionAttributeValues": {":vid": {"S": "VIN001"}},
                    "ExpressionAttributeNames": {"#pk": "PK", "#sk": "SK"},
                    "ProjectionExpression": "#pk,#sk,vehicleId,fleetId",
                },
            )
            # vehicleId-index for VIN002: NEW item in other fleet
            s.add_response(
                "query",
                _query_resp([{"PK": {"S": other_pk}, "SK": {"S": "VEHICLE#VIN002"},
                              "vehicleId": {"S": "VIN002"}, "fleetId": {"S": "other-fleet"}}]),
                expected_params={
                    "TableName": table,
                    "IndexName": "vehicleId-index",
                    "KeyConditionExpression": "vehicleId = :vid",
                    "ExpressionAttributeValues": {":vid": {"S": "VIN002"}},
                    "ExpressionAttributeNames": {"#pk": "PK", "#sk": "SK"},
                    "ProjectionExpression": "#pk,#sk,vehicleId,fleetId",
                },
            )
            items = rmd._find_fleet_enrollment(ddb, table, vid_list=["VIN001", "VIN002"])

        # Should be 2 unique items (VIN001 from fleet PK; VIN002 from GSI, not duplicate VIN001)
        self.assertEqual(len(items), 2)
        sks = {(item.get("SK") or {}).get("S") for item in items}
        self.assertIn("VEHICLE#VIN001", sks)
        self.assertIn("VEHICLE#VIN002", sks)


# ─── 37. W5: build-list refuses to overwrite without --rebaseline ─────────────
class TestBuildListRefusesOverwrite(_IsolatedTestCase):
    def test_refuses_to_overwrite_existing_file(self):
        """W5/N26: If PARTNER_IDS_PATH already exists, cmd_build_list must exit before any call."""
        with open(rmd.PARTNER_IDS_PATH, "w") as f:
            f.write("{}")
        ddb, _stub = _no_call_client()
        with self.assertRaises(SystemExit) as ctx:
            rmd.cmd_build_list(ddb, STAGE, rebaseline=False)
        self.assertIn("already exists", str(ctx.exception.code))
        with open(rmd.PARTNER_IDS_PATH) as f:
            self.assertEqual(f.read(), "{}", "existing list must be left untouched")

    def test_allows_overwrite_with_rebaseline(self):
        """W5: rebaseline=True bypasses the write-once check."""
        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")
        # 48-vehicle list to satisfy count assertion
        vehicle_items = [{"vehicleId": {"S": f"VIN_{i}"}, "vin": {"S": f"VIN_{i}"}}
                         for i in range(48)]
        extra_ids = [f"uuid-{i}" for i in range(57)]
        with Stubber(ddb) as s:
            s.add_response(
                "scan",
                _scan_resp(vehicle_items),
                expected_params={
                    "TableName": rmd._st(STAGE, "vehicles"),
                    "FilterExpression": "fleetId = :f",
                    "ExpressionAttributeValues": {":f": {"S": rmd.FLEET_ID}},
                    "ProjectionExpression": "vehicleId,#v",
                    "ExpressionAttributeNames": {"#v": "vin"},
                },
            )
            with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as tf:
                tf.write("{}")
                existing_path = tf.name
            extra_f = tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False)
            json.dump(extra_ids, extra_f)
            extra_f.close()
            try:
                with patch.object(rmd, "PARTNER_IDS_PATH", existing_path), \
                     patch.object(rmd, "EXTRA_TEL_PATH", extra_f.name):
                    rmd.cmd_build_list(ddb, STAGE, rebaseline=True)  # must not raise
            finally:
                os.unlink(existing_path)
                os.unlink(extra_f.name)


# ─── 38. W5: _load_ids checks sha256 hash ─────────────────────────────────────
class TestLoadIdsHashCheck(_IsolatedTestCase):
    def _write_ids(self, path, data):
        with open(path, "w") as f:
            json.dump(data, f)

    def test_load_ids_rejects_tampered_hash(self):
        """W5: If sha256 doesn't match the list content, _load_ids must exit."""
        vehicle_ids = [f"VIN_{i}" for i in range(48)]
        extra_ids = [f"uuid_{i}" for i in range(57)]
        data = {
            "vehicle_ids": vehicle_ids,
            "vins": vehicle_ids,
            "extra_telemetry_ids": extra_ids,
            "fleet_id": rmd.FLEET_ID,
            "sha256": "sha256:WRONGHASH",  # deliberately wrong
        }
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as tf:
            path = tf.name
        self._write_ids(path, data)
        try:
            with patch.object(rmd, "PARTNER_IDS_PATH", path):
                with self.assertRaises(SystemExit):
                    rmd._load_ids()
        finally:
            os.unlink(path)

    def test_load_ids_accepts_correct_hash(self):
        """W5: Correct sha256 passes _load_ids without error."""
        vehicle_ids = [f"VIN_{i}" for i in range(48)]
        extra_ids = [f"uuid_{i}" for i in range(57)]
        data = {
            "vehicle_ids": vehicle_ids,
            "vins": vehicle_ids,
            "extra_telemetry_ids": extra_ids,
            "fleet_id": rmd.FLEET_ID,
        }
        data["sha256"] = rmd._list_hash(data)
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as tf:
            path = tf.name
        self._write_ids(path, data)
        try:
            with patch.object(rmd, "PARTNER_IDS_PATH", path):
                loaded = rmd._load_ids()
        finally:
            os.unlink(path)
        self.assertEqual(len(loaded["vehicle_ids"]), 48)


# ─── 39. W5: _load_ids checks vehicle count ───────────────────────────────────
class TestLoadIdsCountCheck(_IsolatedTestCase):
    def test_wrong_vehicle_count_exits(self):
        """W5: Wrong vehicle count causes SystemExit."""
        data = {
            "vehicle_ids": ["VIN_001"],  # only 1, expected 48
            "vins": ["VIN_001"],
            "extra_telemetry_ids": [f"uuid_{i}" for i in range(57)],
            "fleet_id": rmd.FLEET_ID,
            "sha256": "placeholder",
        }
        # Compute real hash so hash check passes (but count check should fire first)
        data["sha256"] = rmd._list_hash(data)
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as tf:
            json.dump(data, tf)
            path = tf.name
        try:
            with patch.object(rmd, "PARTNER_IDS_PATH", path):
                with self.assertRaises(SystemExit):
                    rmd._load_ids()
        finally:
            os.unlink(path)


# ─── 40. W6: _guard_env refuses wrong account ─────────────────────────────────
class TestEnvGuard(_IsolatedTestCase):
    def test_refuses_wrong_account(self):
        """W6/C1: If STS returns a different account, _guard_env must exit."""
        mock_sts = MagicMock()
        mock_sts.get_caller_identity.return_value = {"Account": "000000000000", "UserId": "x", "Arn": "arn:aws:..."}
        mock_session = MagicMock()
        mock_session.client.return_value = mock_sts
        with patch("boto3.Session", return_value=mock_session):
            with self.assertRaises(SystemExit):
                rmd._guard_env(expected_account="123456789012")

    def test_accepts_correct_account(self):
        """W6/C1: Correct account passes _guard_env."""
        mock_sts = MagicMock()
        mock_sts.get_caller_identity.return_value = {
            "Account": "123456789012", "UserId": "x", "Arn": "arn:aws:..."
        }
        mock_session = MagicMock()
        mock_session.region_name = rmd.REGION
        mock_session.client.return_value = mock_sts
        with patch("boto3.Session", return_value=mock_session):
            rmd._guard_env(expected_account="123456789012")  # must not raise

    def test_refuses_wrong_region(self):
        """W1: _guard_env refuses any region other than us-west-2, before any AWS call."""
        with patch("boto3.Session") as session_cls:
            with self.assertRaises(SystemExit) as ctx:
                rmd._guard_env(expected_account="123456789012", expected_region="us-east-1")
        self.assertIn("region", str(ctx.exception.code))
        session_cls.assert_not_called()

    def test_refuses_empty_expected_account(self):
        """C1/R3: _guard_env must refuse an empty expected_account before any AWS call."""
        with patch("boto3.Session") as session_cls:
            with self.assertRaises(SystemExit) as ctx:
                rmd._guard_env(expected_account="")
        self.assertIn("--expected-account is required", str(ctx.exception.code))
        session_cls.assert_not_called()

    def test_main_passes_region_flag_to_guard(self):
        """W1/R2: main must hand --region to the guard, so --region us-east-1 is refused.

        Passing the REGION constant instead would let the guard pass and build
        a session (and the DynamoDB client) in us-east-1.
        """
        argv = ["script", "--stage", "staging", "--expected-account", "123456789012",
                "--region", "us-east-1"]
        with patch("sys.argv", argv), patch("boto3.Session") as session_cls, \
             patch.object(rmd, "cmd_dry_run") as dry:
            with self.assertRaises(SystemExit) as ctx:
                rmd.main()
        self.assertIn("region", str(ctx.exception.code))
        session_cls.assert_not_called()
        dry.assert_not_called()


# ─── 41. C1: cmd_apply refuses without completion marker ─────────────────────
class TestApplyRefusesWithoutMarker(_IsolatedTestCase):
    def test_apply_exits_when_no_marker(self):
        """C1/N4: cmd_apply must refuse if completion marker is missing, before any call."""
        ddb, _stub = _no_call_client()
        ids = _full_ids()
        with patch.object(rmd, "_load_ids", return_value=ids):
            with self.assertRaises(SystemExit) as ctx:
                rmd.cmd_apply(ddb, STAGE, logs=MagicMock(), cfn=MagicMock())
        self.assertIn("Completion marker not found", str(ctx.exception.code))


# ─── 42. C1: cmd_dry_run refuses to overwrite baseline ───────────────────────
class TestDryRunRefusesOverwrite(_IsolatedTestCase):
    def test_refuses_when_baseline_exists(self):
        """C1/N6: dry-run must exit before any call if a baseline exists and no --rebaseline."""
        with open(rmd.BASELINE_PATH, "w") as f:
            f.write("{}")
        ids = _full_ids()
        ddb, _stub = _no_call_client()
        with patch.object(rmd, "_load_ids", return_value=ids):
            with self.assertRaises(SystemExit) as ctx:
                rmd.cmd_dry_run(ddb, STAGE, rebaseline=False)
        self.assertIn("Baseline already exists", str(ctx.exception.code))
        with open(rmd.BASELINE_PATH) as f:
            self.assertEqual(f.read(), "{}", "existing baseline must be left untouched")

    def test_refuses_when_only_marker_exists(self):
        """C1: an existing marker alone also blocks a dry run without --rebaseline."""
        with open(rmd.BASELINE_MARKER_PATH, "w") as f:
            f.write("{}")
        ddb, _stub = _no_call_client()
        with patch.object(rmd, "_load_ids", return_value=_full_ids()):
            with self.assertRaises(SystemExit):
                rmd.cmd_dry_run(ddb, STAGE, rebaseline=False)


# ─── 43. C1: cmd_verify fails on missing key file ────────────────────────────
class TestVerifyFailsOnMissingKeyFile(_IsolatedTestCase):
    def test_missing_key_file_fails(self):
        """C1/I8: verify must fail (not skip) on a missing key file, before any scan.

        The marker is otherwise complete and its list_hash is correct, so the
        only failure is the missing file (cycle 3 C4: the old version exited on
        a fake list_hash instead).
        """
        ids = _full_ids()
        _write_baseline_set(ids)
        os.remove(rmd._nk_path("vehicles"))
        ddb, _stub = _no_call_client()
        err = io.StringIO()
        with patch.object(rmd, "_load_ids", return_value=ids), \
             contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as ctx:
                rmd.cmd_verify(ddb, STAGE)
        self.assertEqual(ctx.exception.code, 1)
        self.assertIn("vehicles: key file missing", err.getvalue())
        self.assertNotIn("list_hash", err.getvalue())


# ─── 44. C1: cmd_verify fails on negative non-partner delta ──────────────────
class TestVerifyFailsOnNegativeDelta(_IsolatedTestCase):
    def test_negative_delta_fails(self):
        """C1/N3: non-partner count below baseline fails verify, for that reason only."""
        ids = _full_ids()
        _write_baseline_set(ids, baseline={k: 100 for k in ALL_KEYS})
        ddb, _stub = _no_call_client()
        err = io.StringIO()
        # total 100 everywhere except vehicles (50): only vehicles has a negative delta
        def _count(_ddb, tname, *_a, **_k):
            return 50 if tname == rmd._st(STAGE, "vehicles") else 100
        with patch.object(rmd, "_load_ids", return_value=ids), \
             patch.object(rmd, "_verify_scan_partner_rows",
                          return_value={k: 0 for k in ALL_KEYS}), \
             patch.object(rmd, "_exact_count", side_effect=_count), \
             patch.object(rmd, "_verify_non_partner_keys", return_value=(0, 0)), \
             patch.object(rmd, "_ext_verify", return_value=[]), \
             contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as ctx:
                rmd.cmd_verify(ddb, STAGE, ext=_fake_ext())
        self.assertEqual(ctx.exception.code, 1)
        self.assertIn("vehicles", err.getvalue())
        self.assertIn("negative delta -50", err.getvalue())


# ─── 45. C2: _verify_scan_partner_rows finds partner rows ─────────────────────
class TestVerifyScanPartnerRows(_IsolatedTestCase):
    def test_finds_partner_vehicle_in_vehicles_table(self):
        """C2: Full scan of vehicles table finds partner vehicleId."""
        ids = _make_ids(vehicle_ids=["VIN001"], extra_tel=[])
        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")

        # We mock _verify_scan_partner_rows to only scan vehicles (real function scans 10 tables)
        # Instead, test the actual function with a stubbed DDB that scans all tables
        # Stub all 10 tables; only vehicles returns a partner row
        with Stubber(ddb) as s:
            # telemetry
            s.add_response("scan", _scan_resp([]), {"TableName": rmd._st(STAGE, "telemetry"),
                                                     "ProjectionExpression": "vehicleId"})
            # dtc_history
            s.add_response("scan", _scan_resp([]), {"TableName": rmd._st(STAGE, "dtc-history"),
                                                     "ProjectionExpression": "vehicleId"})
            # service_history
            s.add_response("scan", _scan_resp([]), {"TableName": rmd._st(STAGE, "service-history"),
                                                     "ProjectionExpression": "vehicleId"})
            # trips, safety-events, maintenance-alerts, warranty-claims
            for suffix in ["trips", "safety-events", "maintenance-alerts", "warranty-claims"]:
                s.add_response("scan", _scan_resp([]),
                               {"TableName": rmd._st(STAGE, suffix), "ProjectionExpression": "vehicleId"})
            # fleet-enrollment
            s.add_response("scan", _scan_resp([]),
                           {"TableName": rmd._st(STAGE, "fleet-enrollment"),
                            "ExpressionAttributeNames": {"#pk": "PK", "#sk": "SK"},
                            "ProjectionExpression": "#pk,#sk"})
            # vehicles: partner row present
            s.add_response("scan",
                           _scan_resp([{"vehicleId": {"S": "VIN001"}}]),
                           {"TableName": rmd._st(STAGE, "vehicles"), "ProjectionExpression": "vehicleId"})
            # fleets
            s.add_response("scan", _scan_resp([]),
                           {"TableName": rmd._st(STAGE, "fleets"), "ProjectionExpression": "fleetId"})

            violations = rmd._verify_scan_partner_rows(ddb, STAGE, ids)
            s.assert_no_pending_responses()

        self.assertEqual(violations["vehicles"], 1)
        self.assertEqual(violations["telemetry"], 0)
        self.assertEqual(violations["fleets"], 0)


# ─── 47. W1: _process_gsi_table uses full 105-ID list ────────────────────────
class TestGsiTableUsesFullIdList(_IsolatedTestCase):
    def test_extra_tel_ids_are_queried_in_gsi(self):
        """W1: extra_telemetry_ids must appear in the GSI vehicleId queries."""
        extra = ["uuid-extra-001"]
        ids = _make_ids(vehicle_ids=["VIN001"], extra_tel=extra)
        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")
        table = rmd._st(STAGE, "trips")

        with Stubber(ddb) as s:
            # GSI query for VIN001
            s.add_response(
                "query",
                _query_resp([]),
                expected_params={
                    "TableName": table,
                    "IndexName": "vehicleId-index",
                    "KeyConditionExpression": "vehicleId = :vid",
                    "ExpressionAttributeValues": {":vid": {"S": "VIN001"}},
                    "ProjectionExpression": "tripId,vehicleId",
                },
            )
            # GSI query for extra ID must ALSO be issued
            s.add_response(
                "query",
                _query_resp([{"tripId": {"S": "TRIP-EXTRA"}, "vehicleId": {"S": "uuid-extra-001"}}]),
                expected_params={
                    "TableName": table,
                    "IndexName": "vehicleId-index",
                    "KeyConditionExpression": "vehicleId = :vid",
                    "ExpressionAttributeValues": {":vid": {"S": "uuid-extra-001"}},
                    "ProjectionExpression": "tripId,vehicleId",
                },
            )
            s.add_response("scan", _count_resp(50), {"TableName": table, "Select": "COUNT"})
            result = rmd._process_gsi_table(ddb, STAGE, ids, mode="dry",
                                             key="trips", suffix="trips", base_pk_attr="tripId")
            s.assert_no_pending_responses()
        self.assertEqual(result.found, 1)  # only the extra ID's trip found


# ─── 48. _process_fleet_enrollment apply-mode deletes partner row ─────────────
class TestFleetEnrollmentApplyDeletes(_IsolatedTestCase):
    def test_apply_deletes_partner_enrollment(self):
        """apply mode: partner fleet + partner vehicle → BatchWriteItem called."""
        ids = _make_ids()  # vehicle_ids=["VIN001", "VIN002"]
        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")
        table = rmd._st(STAGE, "fleet-enrollment")
        good_pk = f"FLEET#{rmd.FLEET_ID}"

        with Stubber(ddb) as s:
            s.add_response(
                "query",
                _query_resp([{"PK": {"S": good_pk}, "SK": {"S": "VEHICLE#VIN001"},
                              "vehicleId": {"S": "VIN001"}, "fleetId": {"S": rmd.FLEET_ID}}]),
                expected_params={
                    "TableName": table,
                    "KeyConditionExpression": "#pk = :pk",
                    "ExpressionAttributeValues": {":pk": {"S": good_pk}},
                    "ExpressionAttributeNames": {"#pk": "PK", "#sk": "SK"},
                    "ProjectionExpression": "#pk,#sk,vehicleId,fleetId",
                },
            )
            # vehicleId-index for VIN001 returns same item (SK already in seen_sks, deduplicated)
            s.add_response(
                "query", _query_resp([
                    {"PK": {"S": good_pk}, "SK": {"S": "VEHICLE#VIN001"},
                     "vehicleId": {"S": "VIN001"}, "fleetId": {"S": rmd.FLEET_ID}}
                ]),
                expected_params={
                    "TableName": table,
                    "IndexName": "vehicleId-index",
                    "KeyConditionExpression": "vehicleId = :vid",
                    "ExpressionAttributeValues": {":vid": {"S": "VIN001"}},
                    "ExpressionAttributeNames": {"#pk": "PK", "#sk": "SK"},
                    "ProjectionExpression": "#pk,#sk,vehicleId,fleetId",
                },
            )
            # vehicleId-index for VIN002 returns empty (not enrolled)
            s.add_response(
                "query", _query_resp([]),
                expected_params={
                    "TableName": table,
                    "IndexName": "vehicleId-index",
                    "KeyConditionExpression": "vehicleId = :vid",
                    "ExpressionAttributeValues": {":vid": {"S": "VIN002"}},
                    "ExpressionAttributeNames": {"#pk": "PK", "#sk": "SK"},
                    "ProjectionExpression": "#pk,#sk,vehicleId,fleetId",
                },
            )
            s.add_response("scan", _count_resp(1), {"TableName": table, "Select": "COUNT"})
            # W1: the publisher's VIN is resolved and the drain checkpoint saved first
            s.add_response(
                "get_item", _get_item_resp({"vin": {"S": "1ABCDEFGH00XYZ789"}}),
                {"TableName": rmd._st(STAGE, "vehicles"),
                 "Key": {"vehicleId": {"S": "VIN001"}}, "ProjectionExpression": "vin"},
            )
            s.add_response(
                "batch_write_item", _bw_resp(),
                {"RequestItems": {table: [
                    {"DeleteRequest": {"Key": {
                        "PK": {"S": good_pk}, "SK": {"S": "VEHICLE#VIN001"},
                    }}}
                ]}},
            )
            result = rmd._process_fleet_enrollment(ddb, STAGE, ids, mode="apply")
            s.assert_no_pending_responses()
        self.assertEqual(result.deleted, 1)
        self.assertEqual(result.refused, 0)
        self.assertEqual(rmd._cp_load(rmd.DRAIN_CP_KEY)["vehicles"], {"VIN001": "XYZ789"})


# ═══════════════════════════════════════════════════════════════════════════════
# CYCLE 2 FIX TESTS — catching all 36 surviving mutations
# ═══════════════════════════════════════════════════════════════════════════════

# ─── G8: fleet-enrollment fleet half of guard (fleet NOT on list, vehicle IS) ─
class TestFleetEnrollmentFleetHalfGuard(_IsolatedTestCase):
    """G8: removing the fleet_id check must cause this test to fail."""

    def test_non_partner_fleet_with_partner_vehicle_is_refused(self):
        """W2/G8: vehicle IS on list but fleet is NOT → whole row refused."""
        ids = _make_ids(vehicle_ids=["VIN001"])
        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")
        table = rmd._st(STAGE, "fleet-enrollment")
        wrong_pk = "FLEET#wrong-fleet"
        good_pk = f"FLEET#{rmd.FLEET_ID}"

        with Stubber(ddb) as s:
            s.add_response(
                "query",
                _query_resp([{"PK": {"S": wrong_pk}, "SK": {"S": "VEHICLE#VIN001"},
                              "vehicleId": {"S": "VIN001"}, "fleetId": {"S": "wrong-fleet"}}]),
                expected_params={
                    "TableName": table,
                    "KeyConditionExpression": "#pk = :pk",
                    "ExpressionAttributeValues": {":pk": {"S": good_pk}},
                    "ExpressionAttributeNames": {"#pk": "PK", "#sk": "SK"},
                    "ProjectionExpression": "#pk,#sk,vehicleId,fleetId",
                },
            )
            s.add_response(
                "query", _query_resp([]),
                expected_params={
                    "TableName": table, "IndexName": "vehicleId-index",
                    "KeyConditionExpression": "vehicleId = :vid",
                    "ExpressionAttributeValues": {":vid": {"S": "VIN001"}},
                    "ExpressionAttributeNames": {"#pk": "PK", "#sk": "SK"},
                    "ProjectionExpression": "#pk,#sk,vehicleId,fleetId",
                },
            )
            s.add_response("scan", _count_resp(1), {"TableName": table, "Select": "COUNT"})
            result = rmd._process_fleet_enrollment(ddb, STAGE, ids, mode="apply")
            s.assert_no_pending_responses()
        self.assertEqual(result.refused, 1)
        self.assertEqual(result.deleted, 0)


# ─── G9: gsi delete when refused (elif→if) ──────────────────────────────────
class TestGsiDeleteWhenRefused(_IsolatedTestCase):
    """G9: elif→if in _process_gsi_table — mixed batch must catch this."""

    def test_mixed_batch_gsi_refused_aborts_no_delete(self):
        """G9: good row + intruder in apply mode; intruder causes refusal; no delete."""
        ids = _make_ids(vehicle_ids=["VIN001"], extra_tel=[])
        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")
        table = rmd._st(STAGE, "trips")

        with Stubber(ddb) as s:
            s.add_response(
                "query",
                _query_resp([
                    {"tripId": {"S": "TRIP1"}, "vehicleId": {"S": "VIN001"}},
                    {"tripId": {"S": "TRIP9"}, "vehicleId": {"S": "INTRUDER"}},
                ]),
                expected_params={
                    "TableName": table, "IndexName": "vehicleId-index",
                    "KeyConditionExpression": "vehicleId = :vid",
                    "ExpressionAttributeValues": {":vid": {"S": "VIN001"}},
                    "ProjectionExpression": "tripId,vehicleId",
                },
            )
            s.add_response("scan", _count_resp(50), {"TableName": table, "Select": "COUNT"})
            # batch_write_item NOT queued — Stubber raises if called (catches elif→if)
            result = rmd._process_gsi_table(ddb, STAGE, ids, mode="apply",
                                             key="trips", suffix="trips", base_pk_attr="tripId")
            s.assert_no_pending_responses()
        self.assertEqual(result.refused, 1)
        self.assertEqual(result.deleted, 0)


# ─── G12: vehicles delete when refused (elif→if) ────────────────────────────
class TestVehiclesDeleteWhenRefused(_IsolatedTestCase):
    """G12: elif→if in _process_vehicles — mixed batch catches this."""

    def test_mixed_vehicles_refused_aborts_no_delete(self):
        """G12: VIN001 passes GetItem, VIN002 returns INTRUDER → refused; no delete."""
        ids = _make_ids(vehicle_ids=["VIN001", "VIN002"])
        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")
        table = rmd._st(STAGE, "vehicles")

        with Stubber(ddb) as s:
            # VIN001 → exists on list (would be in reqs)
            s.add_response(
                "get_item",
                _get_item_resp({"vehicleId": {"S": "VIN001"}}),
                {"TableName": table, "Key": {"vehicleId": {"S": "VIN001"}},
                 "ProjectionExpression": "vehicleId"},
            )
            # VIN002 → returns INTRUDER (not on list) → refused=1
            s.add_response(
                "get_item",
                _get_item_resp({"vehicleId": {"S": "INTRUDER"}}),
                {"TableName": table, "Key": {"vehicleId": {"S": "VIN002"}},
                 "ProjectionExpression": "vehicleId"},
            )
            s.add_response("scan", _count_resp(10), {"TableName": table, "Select": "COUNT"})
            # batch_write_item NOT queued — Stubber raises if called
            result = rmd._process_vehicles(ddb, STAGE, ids, mode="apply")
            s.assert_no_pending_responses()
        self.assertEqual(result.refused, 1)
        self.assertEqual(result.deleted, 0)


# ─── G13: fleets delete when refused (elif→if) ──────────────────────────────
class TestFleetsDeleteWhenRefused(_IsolatedTestCase):
    """G13: elif→if in _process_fleets — mixed batch catches this."""

    def test_mixed_fleets_refused_aborts_no_delete(self):
        """G13: _find_fleet returns [good_fleet, bad_fleet]; bad refuses whole table; no delete."""
        ids = _make_ids(vehicle_ids=["VIN001"])
        ddb = MagicMock()  # use mock so we can inject two items from _find_fleet
        # S2: a delete must fail fast, not loop on a truthy MagicMock response
        ddb.batch_write_item.side_effect = AssertionError("batch_write_item must not be called")
        # Inject mixed items: partner fleet (good) and intruder fleet (bad)
        with patch.object(rmd, "_find_fleet",
                          return_value=[
                              {"fleetId": {"S": rmd.FLEET_ID}},
                              {"fleetId": {"S": "intruder-fleet"}},
                          ]), \
             patch.object(rmd, "_exact_count", return_value=5):
            result = rmd._process_fleets(ddb, STAGE, ids, mode="apply")

        # refused=1, reqs=[good_fleet]; with elif→if, _batch_delete called → ddb.batch_write_item used
        # But ddb is a mock; assert it was NOT called (correct code refuses entire table)
        self.assertEqual(result.refused, 1)
        self.assertEqual(result.deleted, 0)
        ddb.batch_write_item.assert_not_called()


# ─── D5: fleet-enrollment dry run deletes ───────────────────────────────────
class TestFleetEnrollmentDryRun(_IsolatedTestCase):
    def test_dry_run_no_batch_write(self):
        """D5: fleet-enrollment in dry mode must not call BatchWriteItem."""
        ids = _make_ids()
        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")
        table = rmd._st(STAGE, "fleet-enrollment")
        good_pk = f"FLEET#{rmd.FLEET_ID}"

        with Stubber(ddb) as s:
            s.add_response(
                "query",
                _query_resp([{"PK": {"S": good_pk}, "SK": {"S": "VEHICLE#VIN001"},
                              "vehicleId": {"S": "VIN001"}, "fleetId": {"S": rmd.FLEET_ID}}]),
                expected_params={
                    "TableName": table,
                    "KeyConditionExpression": "#pk = :pk",
                    "ExpressionAttributeValues": {":pk": {"S": good_pk}},
                    "ExpressionAttributeNames": {"#pk": "PK", "#sk": "SK"},
                    "ProjectionExpression": "#pk,#sk,vehicleId,fleetId",
                },
            )
            for vid in ids["vehicle_ids"]:
                s.add_response(
                    "query", _query_resp([]),
                    expected_params={
                        "TableName": table, "IndexName": "vehicleId-index",
                        "KeyConditionExpression": "vehicleId = :vid",
                        "ExpressionAttributeValues": {":vid": {"S": vid}},
                        "ExpressionAttributeNames": {"#pk": "PK", "#sk": "SK"},
                        "ProjectionExpression": "#pk,#sk,vehicleId,fleetId",
                    },
                )
            s.add_response("scan", _count_resp(1), {"TableName": table, "Select": "COUNT"})
            result = rmd._process_fleet_enrollment(ddb, STAGE, ids, mode="dry")
            s.assert_no_pending_responses()
        self.assertEqual(result.found, 1)
        self.assertEqual(result.deleted, 0)


# ─── D7: fleets dry run deletes ─────────────────────────────────────────────
class TestFleetsDryRun(_IsolatedTestCase):
    def test_dry_run_no_batch_write(self):
        """D7: fleets in dry mode must not call BatchWriteItem."""
        ids = _make_ids()
        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")
        table = rmd._st(STAGE, "fleets")

        with Stubber(ddb) as s:
            s.add_response(
                "get_item",
                _get_item_resp({"fleetId": {"S": rmd.FLEET_ID}}),
                {"TableName": table, "Key": {"fleetId": {"S": rmd.FLEET_ID}},
                 "ProjectionExpression": "fleetId"},
            )
            s.add_response("scan", _count_resp(1), {"TableName": table, "Select": "COUNT"})
            result = rmd._process_fleets(ddb, STAGE, ids, mode="dry")
            s.assert_no_pending_responses()
        self.assertEqual(result.found, 1)
        self.assertEqual(result.deleted, 0)


# ─── C1/C1b: crash during delete leaves vehicle uncheckpointed ──────────────
class TestTelemetryCrashLeavesVehicleUncheckpointed(_IsolatedTestCase):
    """C1: checkpoint must be saved AFTER delete, not before."""

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()
        self._orig_dir = rmd.CHECKPOINT_DIR
        rmd.CHECKPOINT_DIR = self._tmpdir

    def tearDown(self):
        rmd.CHECKPOINT_DIR = self._orig_dir

    def test_batch_write_error_leaves_vid_uncheckpointed(self):
        """C1: if batch_write_item fails, VIN001 must NOT appear in checkpoint.

        With C1 mutation (cp_save before _batch_delete): VIN001 IS saved first,
        so after the crash the checkpoint says it's done and resume skips it.
        """
        ids = _make_ids(vehicle_ids=["VIN001"], extra_tel=[])
        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")
        table = rmd._st(STAGE, "telemetry")

        with Stubber(ddb) as s:
            s.add_response(
                "query",
                _query_resp([{"vehicleId": {"S": "VIN001"}, "timestamp": {"N": "999"}}]),
                expected_params={
                    "TableName": table,
                    "KeyConditionExpression": "vehicleId = :pk",
                    "ExpressionAttributeValues": {":pk": {"S": "VIN001"}},
                    "ProjectionExpression": "vehicleId,#sk_alias",
                    "ExpressionAttributeNames": {"#sk_alias": "timestamp"},
                },
            )
            s.add_client_error(
                "batch_write_item",
                service_error_code="ProvisionedThroughputExceededException",
            )
            with self.assertRaises(Exception):
                rmd._process_telemetry(ddb, STAGE, ids, mode="apply")

        cp = rmd._cp_load("telemetry")
        completed = set((cp or {}).get("completed_ids", []))
        self.assertNotIn("VIN001", completed,
                         "VIN001 must not be checkpointed when delete failed (C1 mutation check)")


class TestPkSkCrashLeavesVehicleUncheckpointed(_IsolatedTestCase):
    """C1b: same as C1 but for _process_pk_with_sk_table (dtc-history)."""

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()
        self._orig_dir = rmd.CHECKPOINT_DIR
        rmd.CHECKPOINT_DIR = self._tmpdir

    def tearDown(self):
        rmd.CHECKPOINT_DIR = self._orig_dir

    def test_batch_write_error_leaves_vid_uncheckpointed(self):
        """C1b: dtc-history batch_write_item error → VIN001 not in checkpoint."""
        ids = _make_ids(vehicle_ids=["VIN001"], extra_tel=[])
        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")
        table = rmd._st(STAGE, "dtc-history")

        with Stubber(ddb) as s:
            s.add_response(
                "query",
                _query_resp([{"vehicleId": {"S": "VIN001"}, "timestamp": {"N": "100"}}]),
                expected_params={
                    "TableName": table,
                    "KeyConditionExpression": "vehicleId = :pk",
                    "ExpressionAttributeValues": {":pk": {"S": "VIN001"}},
                    "ProjectionExpression": "vehicleId,#sk_alias",
                    "ExpressionAttributeNames": {"#sk_alias": "timestamp"},
                },
            )
            s.add_client_error("batch_write_item",
                               service_error_code="ProvisionedThroughputExceededException")
            with self.assertRaises(Exception):
                rmd._process_pk_with_sk_table(
                    ddb, STAGE, ids, mode="apply",
                    key="dtc_history", suffix="dtc-history",
                    pk_attr="vehicleId", pk_type="S",
                    sk_attr="timestamp", sk_type="N", sk_reserved=True,
                )

        cp = rmd._cp_load("dtc_history")
        completed = set((cp or {}).get("completed_ids", []))
        self.assertNotIn("VIN001", completed)


# ─── V1: _verify_non_partner_keys reports missing ───────────────────────────
class TestVerifyNonPartnerKeysReportsMissing(_IsolatedTestCase):
    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()
        self._orig_dir = rmd.BASELINE_KEYS_DIR
        rmd.BASELINE_KEYS_DIR = self._tmpdir

    def tearDown(self):
        rmd.BASELINE_KEYS_DIR = self._orig_dir

    def test_missing_item_increments_missing_count(self):
        """V1: GetItem returning no Item must be counted as missing."""
        key = "vehicles"
        with open(rmd._nk_path(key), "w") as f:
            f.write(json.dumps({"vehicleId": {"S": "VEH-SAFE-001"}}) + "\n")

        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")
        table = rmd._st(STAGE, "vehicles")
        with Stubber(ddb) as s:
            s.add_response(
                "get_item",
                _get_item_resp(None),  # item not found
                {"TableName": table, "Key": {"vehicleId": {"S": "VEH-SAFE-001"}},
                 "ProjectionExpression": "vehicleId"},
            )
            checked, missing = rmd._verify_non_partner_keys(ddb, key, table, ["vehicleId"])
            s.assert_no_pending_responses()
        self.assertEqual(checked, 1)
        self.assertEqual(missing, 1)

    def test_present_item_not_counted_as_missing(self):
        """V1: GetItem returning the item must give missing=0."""
        key = "vehicles"
        with open(rmd._nk_path(key), "w") as f:
            f.write(json.dumps({"vehicleId": {"S": "VEH-SAFE-001"}}) + "\n")

        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")
        table = rmd._st(STAGE, "vehicles")
        with Stubber(ddb) as s:
            s.add_response(
                "get_item",
                _get_item_resp({"vehicleId": {"S": "VEH-SAFE-001"}}),
                {"TableName": table, "Key": {"vehicleId": {"S": "VEH-SAFE-001"}},
                 "ProjectionExpression": "vehicleId"},
            )
            checked, missing = rmd._verify_non_partner_keys(ddb, key, table, ["vehicleId"])
        self.assertEqual(checked, 1)
        self.assertEqual(missing, 0)


# ─── V2: cmd_verify partner rows fail when all 11 key files present ──────────
class TestCmdVerifyPartnerRowsWithAllKeyFiles(_IsolatedTestCase):
    """V2/N3: a complete, valid baseline set, so each test fails only on its property."""

    def _verify(self, ids, violations, count, err):
        ddb, _stub = _no_call_client()
        with patch.object(rmd, "_load_ids", return_value=ids), \
             patch.object(rmd, "_verify_scan_partner_rows", return_value=violations), \
             patch.object(rmd, "_exact_count", return_value=count), \
             patch.object(rmd, "_verify_non_partner_keys", return_value=(0, 0)), \
             patch.object(rmd, "_ext_verify", return_value=[]), \
             contextlib.redirect_stdout(err):
            with self.assertRaises(SystemExit) as ctx:
                rmd.cmd_verify(ddb, STAGE, ext=_fake_ext())
        return ctx.exception.code

    def test_partner_rows_fail_regardless_of_key_files(self):
        """V2: violations in 'telemetry' must cause sys.exit(1).

        _exact_count returns baseline+violations so non_partner_now == baseline
        (no negative delta), so only the partner check can fail.
        """
        ids = _full_ids()
        _write_baseline_set(ids)
        violations = {k: 0 for k in ALL_KEYS}
        violations["telemetry"] = 3
        out = io.StringIO()
        self.assertEqual(self._verify(ids, violations, 13, out), 1)
        self.assertIn("(a) Partner rows = 0:              FAIL — ['telemetry']", out.getvalue())
        self.assertIn("(b) Non-partner keys all present:  PASS", out.getvalue())

    def test_negative_delta_fails_when_all_key_files_present(self):
        """N3: count 50 vs baseline 100 with no partner rows → every table FAILs (b)."""
        ids = _full_ids()
        _write_baseline_set(ids, baseline={k: 100 for k in ALL_KEYS})
        out = io.StringIO()
        self.assertEqual(self._verify(ids, {k: 0 for k in ALL_KEYS}, 50, out), 1)
        self.assertIn("(a) Partner rows = 0:              PASS", out.getvalue())
        self.assertIn("(b) Non-partner keys all present:  FAIL", out.getvalue())


# ─── N2: key-file/marker count mismatch causes verify to fail ────────────────
class TestVerifyKeyFileCountMismatch(_IsolatedTestCase):
    def test_key_file_line_count_mismatch_fails(self):
        """N2/I4: marker expects 5 vehicles keys, file has 0 → verify fails before any scan."""
        ids = _full_ids()
        marker = _write_baseline_set(ids)
        marker["table_key_counts"]["vehicles"] = 5
        _rewrite_marker(marker)
        ddb, _stub = _no_call_client()
        err = io.StringIO()
        with patch.object(rmd, "_load_ids", return_value=ids), contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as ctx:
                rmd.cmd_verify(ddb, STAGE)
        self.assertEqual(ctx.exception.code, 1)
        self.assertIn("vehicles: key file has 0 lines, marker expects 5", err.getvalue())


# ─── W4/W2: the shared integrity gate, one failure mode per test ─────────────
class TestIntegrityGate(_IsolatedTestCase):
    """Each test starts from a valid set and breaks exactly one thing (W2, cycle 3)."""

    def setUp(self):
        self.ids = _full_ids()
        self.marker = _write_baseline_set(self.ids, baseline={k: i for i, k in enumerate(ALL_KEYS)})

    def _gate_fails_with(self, expected_msg, marker=None, ids=None):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as ctx:
                rmd._check_baseline_integrity(marker or self.marker, ids or self.ids)
        self.assertEqual(ctx.exception.code, 1)
        self.assertIn(expected_msg, err.getvalue())
        return err.getvalue()

    def test_valid_set_passes_and_returns_baseline(self):
        baseline = rmd._check_baseline_integrity(self.marker, self.ids)
        self.assertEqual(baseline, {k: i for i, k in enumerate(ALL_KEYS)})

    def test_missing_list_hash_fails(self):
        m = dict(self.marker)
        del m["list_hash"]
        self._gate_fails_with("marker has no list_hash", marker=m)

    def test_empty_list_hash_fails(self):
        self._gate_fails_with("marker has no list_hash", marker=dict(self.marker, list_hash=""))

    def test_wrong_list_hash_fails(self):
        self._gate_fails_with("list_hash does not match",
                              marker=dict(self.marker, list_hash="sha256:wrong"))

    def test_changed_partner_list_fails(self):
        ids = dict(self.ids, vehicle_ids=self.ids["vehicle_ids"][:-1] + ["OTHER"])
        self._gate_fails_with("list_hash does not match", ids=ids)

    def test_missing_baseline_file_fails(self):
        os.remove(rmd.BASELINE_PATH)
        self._gate_fails_with("baseline missing")

    def test_missing_baseline_hash_fails(self):
        m = dict(self.marker)
        del m["baseline_sha256"]
        self._gate_fails_with("marker has no baseline_sha256", marker=m)

    def test_modified_baseline_fails(self):
        """The cycle 3 C3 overwrite: a 1-table baseline replacing the 11-table one."""
        with open(rmd.BASELINE_PATH, "w") as f:
            json.dump({"vehicles": 5}, f)
        out = self._gate_fails_with("baseline modified since the marker was written")
        self.assertIn("baseline has no count for", out)

    def test_baseline_missing_a_table_fails(self):
        """A baseline without 'fleets' fails even when its hash is re-recorded to match."""
        bl = {k: 1 for k in ALL_KEYS if k != "fleets"}
        with open(rmd.BASELINE_PATH, "w") as f:
            json.dump(bl, f)
        m = dict(self.marker, baseline_sha256=_sha(rmd.BASELINE_PATH))
        out = self._gate_fails_with("baseline has no count for ['fleets']", marker=m)
        self.assertNotIn("baseline modified", out)

    def test_missing_key_file_fails(self):
        os.remove(rmd._nk_path("trips"))
        self._gate_fails_with("trips: key file missing")

    def test_missing_key_count_fails(self):
        m = json.loads(json.dumps(self.marker))
        del m["table_key_counts"]["fleets"]
        self._gate_fails_with("fleets: marker has no key count", marker=m)

    def test_key_count_mismatch_fails(self):
        m = json.loads(json.dumps(self.marker))
        m["table_key_counts"]["telemetry"] = 7
        out = self._gate_fails_with("telemetry: key file has 0 lines, marker expects 7", marker=m)
        self.assertNotIn("modified", out)

    def test_missing_key_hash_fails(self):
        m = json.loads(json.dumps(self.marker))
        del m["table_key_sha256"]["warranty_claims"]
        self._gate_fails_with("warranty_claims: marker has no key-file sha256", marker=m)

    def test_key_file_swapped_same_line_count_fails(self):
        """Same number of lines, different keys: only the hash can tell."""
        ids = self.ids
        marker = _write_baseline_set(ids, key_rows={"vehicles": [{"vehicleId": {"S": "A"}}]})
        with open(rmd._nk_path("vehicles"), "w") as f:
            f.write(json.dumps({"vehicleId": {"S": "B"}}) + "\n")
        out = self._gate_fails_with("vehicles: key file modified since the marker was written",
                                    marker=marker)
        self.assertNotIn("lines, marker expects", out)


# ─── N5: cmd_verify requires marker ─────────────────────────────────────────
class TestVerifyRequiresMarker(_IsolatedTestCase):
    def test_verify_exits_without_marker(self):
        """N5: cmd_verify must refuse if completion marker is missing, before any call."""
        ids = _full_ids()
        _write_baseline_set(ids)
        os.remove(rmd.BASELINE_MARKER_PATH)
        ddb, _stub = _no_call_client()
        with patch.object(rmd, "_load_ids", return_value=ids):
            with self.assertRaises(SystemExit) as ctx:
                rmd.cmd_verify(ddb, STAGE)
        self.assertIn("Completion marker not found", str(ctx.exception.code))


# ─── I2: cmd_verify runs the gate before scanning ───────────────────────────
class TestVerifyRunsGateFirst(_IsolatedTestCase):
    def test_gate_failure_stops_verify_before_any_scan(self):
        """I2: a broken baseline set must stop verify before the partner scan."""
        ids = _full_ids()
        _write_baseline_set(ids, marker_overrides={"list_hash": "sha256:stale"})
        ddb, _stub = _no_call_client()
        err = io.StringIO()
        with patch.object(rmd, "_load_ids", return_value=ids), \
             patch.object(rmd, "_verify_scan_partner_rows",
                          side_effect=AssertionError("scan ran before the gate")), \
             contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as ctx:
                rmd.cmd_verify(ddb, STAGE)
        self.assertEqual(ctx.exception.code, 1)
        self.assertIn("Baseline integrity check failed", err.getvalue())


# ─── N7: dry-run marker written AFTER key collection ────────────────────────
class TestDryRunMarkerAfterKeys(_IsolatedTestCase):
    def setUp(self):
        self.ext_dry = patch.object(rmd, "_ext_dry_run", return_value=_minimal_ext_baseline()).start()
        self.addCleanup(patch.stopall)

    def test_save_keys_called_before_write_marker(self):
        """N7: _save_non_partner_keys must complete before _write_marker is called."""
        call_log = []
        ids = _full_ids()

        def _fake_save_keys(*a, **k):
            call_log.append("save_keys")
            return {k: 0 for k in ALL_KEYS}

        def _fake_write_marker(*a, **k):
            call_log.append("write_marker")

        ddb, _stub = _no_call_client()
        with patch.object(rmd, "_load_ids", return_value=ids), \
             patch.object(rmd, "_collect_all",
                          return_value=[rmd.TableResult(k, k, 0, 10, 0, 0) for k in ALL_KEYS]), \
             patch.object(rmd, "_save_non_partner_keys", side_effect=_fake_save_keys), \
             patch.object(rmd, "_write_marker", side_effect=_fake_write_marker):
            rmd.cmd_dry_run(ddb, STAGE, rebaseline=True, ext=_fake_ext())
        self.assertEqual(call_log, ["save_keys", "write_marker"],
                         "save_keys must precede write_marker (N7 mutation check)")


def _fake_save_keys_writing(rows_per_table=1):
    """A _save_non_partner_keys stand-in that writes real key files."""
    def _save(_ddb, _stage, _ids):
        os.makedirs(rmd.BASELINE_KEYS_DIR, exist_ok=True)
        counts = {}
        for k in ALL_KEYS:
            with open(rmd._nk_path(k), "w") as f:
                for i in range(rows_per_table):
                    f.write(json.dumps({"k": {"S": f"{k}-{i}"}}) + "\n")
            counts[k] = rows_per_table
        return counts
    return _save


# ─── N8/N9/W5/I7: dry-run mode, guard, marker contents ───────────────────────
class TestDryRunModeAndGuard(_IsolatedTestCase):
    def setUp(self):
        self.ext_dry = patch.object(rmd, "_ext_dry_run", return_value=_minimal_ext_baseline()).start()
        self.addCleanup(patch.stopall)

    def _results(self):
        return [rmd.TableResult(k, k, 1, 10, 0, 0) for k in ALL_KEYS]

    def test_collect_all_called_with_dry_mode(self):
        """N8: _collect_all must be called with mode='dry', not 'apply'."""
        ids = _full_ids()
        captured_mode = []

        def _capture_collect(ddb, stage, ids_, mode):
            captured_mode.append(mode)
            return self._results()

        ddb, _stub = _no_call_client()
        with patch.object(rmd, "_load_ids", return_value=ids), \
             patch.object(rmd, "_collect_all", side_effect=_capture_collect), \
             patch.object(rmd, "_save_non_partner_keys", side_effect=_fake_save_keys_writing()):
            rmd.cmd_dry_run(ddb, STAGE, rebaseline=True, ext=_fake_ext())
        self.assertEqual(captured_mode, ["dry"], "_collect_all must receive mode='dry' (N8)")

    def test_readonly_guard_installed(self):
        """N9: readonly_guard must be installed on the client before collection."""
        ids = _full_ids()
        order = []
        real_install = readonly_guard.install_on_client

        def _record_install(client):
            order.append("install")
            real_install(client)

        def _collect(*a, **k):
            order.append("collect")
            return self._results()

        ddb, _stub = _no_call_client()
        with patch.object(rmd, "_load_ids", return_value=ids), \
             patch.object(rmd, "_collect_all", side_effect=_collect), \
             patch.object(rmd, "_save_non_partner_keys", side_effect=_fake_save_keys_writing()), \
             patch.object(readonly_guard, "install_on_client", side_effect=_record_install):
            rmd.cmd_dry_run(ddb, STAGE, rebaseline=True, ext=_fake_ext())
        self.assertEqual(order, ["install"] * 4 + ["collect"])  # ddb, s3, lambda, pipes

    def test_forced_write_during_dry_run_raises_readonly_violation(self):
        """W5: a dry-run code path that tries to write must hit ReadOnlyViolation.

        The Stubber is activated after cmd_dry_run installs the guard and has a
        delete response queued, so only the guard can stop the write.
        """
        ids = _full_ids()
        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")
        table = rmd._st(STAGE, "vehicles")

        def _collect_that_writes(client, stage, ids_, mode):
            stub = Stubber(client)
            stub.add_response("batch_write_item", _bw_resp())
            stub.activate()
            client.batch_write_item(RequestItems={table: [
                {"DeleteRequest": {"Key": {"vehicleId": {"S": "V0"}}}}]})
            return self._results()

        with patch.object(rmd, "_load_ids", return_value=ids), \
             patch.object(rmd, "_collect_all", side_effect=_collect_that_writes):
            with self.assertRaises(readonly_guard.ReadOnlyViolation):
                rmd.cmd_dry_run(ddb, STAGE, rebaseline=True, ext=_fake_ext())

    def test_dry_run_fails_closed_on_import_error(self):
        """W5/W5a: ImportError on readonly_guard must exit before any AWS call."""
        ids = _full_ids()
        ddb, _stub = _no_call_client()
        with patch.object(rmd, "_load_ids", return_value=ids), \
             patch.dict(sys.modules, {"readonly_guard": None}):
            with self.assertRaises(SystemExit) as ctx:
                rmd.cmd_dry_run(ddb, STAGE, rebaseline=True, ext=_fake_ext())
        self.assertIn("readonly_guard not importable", str(ctx.exception.code))

    def test_marker_round_trips_through_the_gate(self):
        """I7: the marker a dry run writes carries the real list_hash and passes the gate."""
        ids = _full_ids()
        ddb, _stub = _no_call_client()
        with patch.object(rmd, "_load_ids", return_value=ids), \
             patch.object(rmd, "_collect_all", return_value=self._results()), \
             patch.object(rmd, "_save_non_partner_keys", side_effect=_fake_save_keys_writing(2)):
            rmd.cmd_dry_run(ddb, STAGE, rebaseline=True, ext=_fake_ext())
        marker = _read_marker_file()
        self.assertEqual(marker["list_hash"], ids["sha256"])
        self.assertEqual(marker["baseline_sha256"], _sha(rmd.BASELINE_PATH))
        self.assertEqual(marker["table_key_counts"], {k: 2 for k in ALL_KEYS})
        self.assertEqual(marker["table_key_sha256"],
                         {k: _sha(rmd._nk_path(k)) for k in ALL_KEYS})
        baseline = rmd._check_baseline_integrity(marker, ids)
        self.assertEqual(baseline, {k: 9 for k in ALL_KEYS})

    def test_write_marker_refuses_empty_list_hash(self):
        """I7/W2: _write_marker must not write a marker the gate cannot check."""
        _fake_save_keys_writing()(None, STAGE, None)
        with open(rmd.BASELINE_PATH, "w") as f:
            json.dump({k: 1 for k in ALL_KEYS}, f)
        with self.assertRaises(SystemExit):
            rmd._write_marker({k: 1 for k in ALL_KEYS}, {k: 1 for k in ALL_KEYS}, "")
        self.assertFalse(os.path.exists(rmd.BASELINE_MARKER_PATH))

    def test_write_marker_refuses_missing_table(self):
        """W2: _write_marker must not write a marker that leaves a table out."""
        _fake_save_keys_writing()(None, STAGE, None)
        with open(rmd.BASELINE_PATH, "w") as f:
            json.dump({k: 1 for k in ALL_KEYS}, f)
        counts = {k: 1 for k in ALL_KEYS if k != "fleets"}
        with self.assertRaises(SystemExit):
            rmd._write_marker(counts, {k: 1 for k in ALL_KEYS}, "sha256:x")
        self.assertFalse(os.path.exists(rmd.BASELINE_MARKER_PATH))

    def test_rebaseline_removes_old_marker_before_collecting(self):
        """An interrupted --rebaseline run must not leave the old marker behind."""
        ids = _full_ids()
        _write_baseline_set(ids)
        ddb, _stub = _no_call_client()
        with patch.object(rmd, "_load_ids", return_value=ids), \
             patch.object(rmd, "_collect_all", side_effect=RuntimeError("interrupted")):
            with self.assertRaises(RuntimeError):
                rmd.cmd_dry_run(ddb, STAGE, rebaseline=True, ext=_fake_ext())
        self.assertFalse(os.path.exists(rmd.BASELINE_MARKER_PATH))

    def test_resolves_publisher_log_group_under_the_guard(self):
        """W1: the dry run exercises the drain read path, and only with read calls."""
        ids = _full_ids()
        ddb, _stub = _no_call_client()
        session = boto3.Session(region_name="us-west-2")
        cfn, logs = session.client("cloudformation"), session.client("logs")
        with patch.object(rmd, "_load_ids", return_value=ids), \
             patch.object(rmd, "_collect_all", return_value=self._results()), \
             patch.object(rmd, "_save_non_partner_keys", side_effect=_fake_save_keys_writing()), \
             patch.object(rmd, "_publisher_log_group", return_value="/aws/lambda/x") as plg:
            rmd.cmd_dry_run(ddb, STAGE, rebaseline=True, logs=logs, cfn=cfn, ext=_fake_ext())
        plg.assert_called_once_with(cfn, logs, STAGE)
        ext = _fake_ext()
        with patch.object(rmd, "_load_ids", return_value=ids), \
             patch.object(rmd, "_collect_all", return_value=self._results()), \
             patch.object(rmd, "_save_non_partner_keys", side_effect=_fake_save_keys_writing()), \
             patch.object(rmd, "install_athena_guard") as iag:
            rmd.cmd_dry_run(ddb, STAGE, rebaseline=True, ext=ext)
        iag.assert_called_once_with(ext.athena)
        # both clients now carry the guard: a write raises before reaching AWS
        with self.assertRaises(readonly_guard.ReadOnlyViolation):
            logs.delete_log_group(logGroupName="/aws/lambda/x")
        with self.assertRaises(readonly_guard.ReadOnlyViolation):
            cfn.delete_stack(StackName="cms-staging-storage")

    def test_publisher_lookup_failure_keeps_old_marker(self):
        """W1: a failed publisher lookup exits before the old marker is removed."""
        ids = _full_ids()
        _write_baseline_set(ids)
        ddb, _stub = _no_call_client()
        with patch.object(rmd, "_load_ids", return_value=ids), \
             patch.object(rmd, "_publisher_log_group", side_effect=SystemExit("[ABORT] x")), \
             patch.object(rmd, "_collect_all", side_effect=AssertionError("collected")):
            with self.assertRaises(SystemExit):
                rmd.cmd_dry_run(ddb, STAGE, rebaseline=True, logs=MagicMock(), cfn=MagicMock(), ext=_fake_ext())
        self.assertTrue(os.path.exists(rmd.BASELINE_MARKER_PATH))


# ─── N10-N15, N17: verify scan counts each table type ───────────────────────
class TestVerifyScanAllTableTypes(_IsolatedTestCase):
    """N10-N15, N17: each table type must be counted in _verify_scan_partner_rows."""

    def _stub_empty_except(self, s, stage, except_table, items, expect_params):
        """Queue empty scan responses for all tables except the specified one."""
        all_tables = {
            rmd._st(stage, "telemetry"): {"ProjectionExpression": "vehicleId"},
            rmd._st(stage, "dtc-history"): {"ProjectionExpression": "vehicleId"},
            rmd._st(stage, "service-history"): {"ProjectionExpression": "vehicleId"},
            rmd._st(stage, "trips"): {"ProjectionExpression": "vehicleId"},
            rmd._st(stage, "safety-events"): {"ProjectionExpression": "vehicleId"},
            rmd._st(stage, "maintenance-alerts"): {"ProjectionExpression": "vehicleId"},
            rmd._st(stage, "warranty-claims"): {"ProjectionExpression": "vehicleId"},
            rmd._st(stage, "fleet-enrollment"): {
                "ExpressionAttributeNames": {"#pk": "PK", "#sk": "SK"},
                "ProjectionExpression": "#pk,#sk",
            },
            rmd._st(stage, "vehicles"): {"ProjectionExpression": "vehicleId"},
            rmd._st(stage, "fleets"): {"ProjectionExpression": "fleetId"},
        }
        for tname, params in all_tables.items():
            if tname == except_table:
                s.add_response("scan", _scan_resp(items), {**{"TableName": tname}, **expect_params})
            else:
                s.add_response("scan", _scan_resp([]), {**{"TableName": tname}, **params})

    def _run_scan(self, ddb, ids):
        return rmd._verify_scan_partner_rows(ddb, STAGE, ids)

    def test_extra_telemetry_id_counted_in_telemetry(self):
        """N10: extras (uuid) in telemetry must be counted."""
        ids = _make_ids(vehicle_ids=["VIN001"], extra_tel=["UUID-EXTRA-001"])
        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")
        with Stubber(ddb) as s:
            self._stub_empty_except(s, STAGE, rmd._st(STAGE, "telemetry"),
                                    [{"vehicleId": {"S": "UUID-EXTRA-001"}}],
                                    {"ProjectionExpression": "vehicleId"})
            v = self._run_scan(ddb, ids)
            s.assert_no_pending_responses()
        self.assertEqual(v["telemetry"], 1)

    def test_fleet_enrollment_sk_vehicle_counted(self):
        """N11: fleet-enrollment with partner vehicle (SK match) must count."""
        ids = _make_ids(vehicle_ids=["VIN001"])
        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")
        # Row with non-partner fleet PK but partner SK vehicle
        row = {"PK": {"S": "FLEET#other"}, "SK": {"S": "VEHICLE#VIN001"}}
        with Stubber(ddb) as s:
            self._stub_empty_except(
                s, STAGE, rmd._st(STAGE, "fleet-enrollment"), [row],
                {"ExpressionAttributeNames": {"#pk": "PK", "#sk": "SK"},
                 "ProjectionExpression": "#pk,#sk"},
            )
            v = self._run_scan(ddb, ids)
            s.assert_no_pending_responses()
        self.assertEqual(v["fleet_enrollment"], 1)

    def test_dtc_history_partner_rows_counted(self):
        """N12: vehicleId-PK tables (dtc_history) must be counted."""
        ids = _make_ids(vehicle_ids=["VIN001"])
        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")
        with Stubber(ddb) as s:
            self._stub_empty_except(s, STAGE, rmd._st(STAGE, "dtc-history"),
                                    [{"vehicleId": {"S": "VIN001"}}],
                                    {"ProjectionExpression": "vehicleId"})
            v = self._run_scan(ddb, ids)
            s.assert_no_pending_responses()
        self.assertEqual(v["dtc_history"], 1)

    def test_trips_partner_rows_counted(self):
        """N13: GSI tables (trips) must be counted."""
        ids = _make_ids(vehicle_ids=["VIN001"])
        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")
        with Stubber(ddb) as s:
            self._stub_empty_except(s, STAGE, rmd._st(STAGE, "trips"),
                                    [{"vehicleId": {"S": "VIN001"}}],
                                    {"ProjectionExpression": "vehicleId"})
            v = self._run_scan(ddb, ids)
            s.assert_no_pending_responses()
        self.assertEqual(v["trips"], 1)

    def test_fleet_enrollment_fleet_match_counted(self):
        """N15: fleet-enrollment with partner fleet (PK match) must count."""
        ids = _make_ids(vehicle_ids=["VIN001"])
        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")
        row = {"PK": {"S": f"FLEET#{rmd.FLEET_ID}"}, "SK": {"S": "VEHICLE#SAFE"}}
        with Stubber(ddb) as s:
            self._stub_empty_except(
                s, STAGE, rmd._st(STAGE, "fleet-enrollment"), [row],
                {"ExpressionAttributeNames": {"#pk": "PK", "#sk": "SK"},
                 "ProjectionExpression": "#pk,#sk"},
            )
            v = self._run_scan(ddb, ids)
            s.assert_no_pending_responses()
        self.assertEqual(v["fleet_enrollment"], 1)

    def test_fleets_partner_rows_counted(self):
        """N17: fleets table must be counted."""
        ids = _make_ids(vehicle_ids=["VIN001"])
        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")
        with Stubber(ddb) as s:
            self._stub_empty_except(s, STAGE, rmd._st(STAGE, "fleets"),
                                    [{"fleetId": {"S": rmd.FLEET_ID}}],
                                    {"ProjectionExpression": "fleetId"})
            v = self._run_scan(ddb, ids)
            s.assert_no_pending_responses()
        self.assertEqual(v["fleets"], 1)


# ─── N18/N19/N21: processors use full 105-ID list ───────────────────────────
class TestTelemetryUsesFullIdList(_IsolatedTestCase):
    def test_extra_tel_id_queried_in_telemetry(self):
        """N18: extra telemetry IDs must be queried in _process_telemetry."""
        extra = ["UUID-EXTRA-001"]
        ids = _make_ids(vehicle_ids=["VIN001"], extra_tel=extra)
        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")
        table = rmd._st(STAGE, "telemetry")

        with Stubber(ddb) as s:
            # VIN001 query
            s.add_response(
                "query", _query_resp([]),
                expected_params={
                    "TableName": table,
                    "KeyConditionExpression": "vehicleId = :pk",
                    "ExpressionAttributeValues": {":pk": {"S": "VIN001"}},
                    "ProjectionExpression": "vehicleId,#sk_alias",
                    "ExpressionAttributeNames": {"#sk_alias": "timestamp"},
                },
            )
            # UUID-EXTRA-001 must also be queried (N18: full list)
            s.add_response(
                "query",
                _query_resp([{"vehicleId": {"S": "UUID-EXTRA-001"},
                              "timestamp": {"N": "1"}}]),
                expected_params={
                    "TableName": table,
                    "KeyConditionExpression": "vehicleId = :pk",
                    "ExpressionAttributeValues": {":pk": {"S": "UUID-EXTRA-001"}},
                    "ProjectionExpression": "vehicleId,#sk_alias",
                    "ExpressionAttributeNames": {"#sk_alias": "timestamp"},
                },
            )
            for seg in range(rmd.TELEMETRY_PARALLEL_SEGMENTS):
                s.add_response("scan", _count_resp(0 if seg > 0 else 100),
                               {"TableName": table, "Select": "COUNT",
                                "Segment": seg,
                                "TotalSegments": rmd.TELEMETRY_PARALLEL_SEGMENTS})
            result = rmd._process_telemetry(ddb, STAGE, ids, mode="dry")
            s.assert_no_pending_responses()
        self.assertEqual(result.found, 1)  # extra ID row found


class TestPkSkTableUsesFullIdList(_IsolatedTestCase):
    def test_extra_tel_id_queried_in_service_history(self):
        """N19: extra telemetry IDs must be queried in _process_pk_with_sk_table."""
        extra = ["UUID-EXTRA-001"]
        ids = _make_ids(vehicle_ids=["VIN001"], extra_tel=extra)
        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")
        table = rmd._st(STAGE, "service-history")

        with Stubber(ddb) as s:
            s.add_response(
                "query", _query_resp([]),
                expected_params={
                    "TableName": table,
                    "KeyConditionExpression": "vehicleId = :pk",
                    "ExpressionAttributeValues": {":pk": {"S": "VIN001"}},
                    "ProjectionExpression": "vehicleId,serviceDate",
                },
            )
            s.add_response(
                "query",
                _query_resp([{"vehicleId": {"S": "UUID-EXTRA-001"},
                              "serviceDate": {"S": "2024-01"}}]),
                expected_params={
                    "TableName": table,
                    "KeyConditionExpression": "vehicleId = :pk",
                    "ExpressionAttributeValues": {":pk": {"S": "UUID-EXTRA-001"}},
                    "ProjectionExpression": "vehicleId,serviceDate",
                },
            )
            s.add_response("scan", _count_resp(50), {"TableName": table, "Select": "COUNT"})
            result = rmd._process_pk_with_sk_table(
                ddb, STAGE, ids, mode="dry",
                key="service_history", suffix="service-history",
                pk_attr="vehicleId", pk_type="S",
                sk_attr="serviceDate", sk_type="S", sk_reserved=False,
            )
            s.assert_no_pending_responses()
        self.assertEqual(result.found, 1)


# ─── N27/N28: build-list exits on wrong counts ──────────────────────────────
class TestBuildListCountExits(_IsolatedTestCase):
    def test_exits_if_vehicle_count_wrong(self):
        """N27: cmd_build_list must exit if fleet scan returns != 48 vehicles."""
        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")
        # Only 1 vehicle (not 48)
        vehicle_items = [{"vehicleId": {"S": "VIN001"}, "vin": {"S": "VIN001"}}]
        extra_ids = [f"uuid-{i}" for i in range(57)]

        extra_f = tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False)
        json.dump(extra_ids, extra_f)
        extra_f.close()
        try:
            with Stubber(ddb) as s, patch.object(rmd, "EXTRA_TEL_PATH", extra_f.name):
                s.add_response(
                    "scan", _scan_resp(vehicle_items),
                    expected_params={
                        "TableName": rmd._st(STAGE, "vehicles"),
                        "FilterExpression": "fleetId = :f",
                        "ExpressionAttributeValues": {":f": {"S": rmd.FLEET_ID}},
                        "ProjectionExpression": "vehicleId,#v",
                        "ExpressionAttributeNames": {"#v": "vin"},
                    },
                )
                with self.assertRaises(SystemExit):
                    rmd.cmd_build_list(ddb, STAGE, rebaseline=True)
        finally:
            os.unlink(extra_f.name)

    def test_exits_if_extras_count_wrong(self):
        """N28: cmd_build_list must exit if extra_telemetry_ids file has != 57 entries."""
        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")
        vehicle_items = [{"vehicleId": {"S": f"VIN_{i}"}, "vin": {"S": f"VIN_{i}"}}
                         for i in range(48)]
        extra_ids = [f"uuid-{i}" for i in range(10)]  # wrong: only 10, expected 57

        extra_f = tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False)
        json.dump(extra_ids, extra_f)
        extra_f.close()
        try:
            with Stubber(ddb) as s:
                s.add_response("scan", _scan_resp(vehicle_items),
                               {"TableName": rmd._st(STAGE, "vehicles"),
                                "FilterExpression": "fleetId = :f",
                                "ExpressionAttributeValues": {":f": {"S": rmd.FLEET_ID}},
                                "ProjectionExpression": "vehicleId,#v",
                                "ExpressionAttributeNames": {"#v": "vin"}})
                with patch.object(rmd, "EXTRA_TEL_PATH", extra_f.name):
                    with self.assertRaises(SystemExit):
                        rmd.cmd_build_list(ddb, STAGE, rebaseline=True)
        finally:
            os.unlink(extra_f.name)


# ─── N30/N31: _load_ids extras and fleet_id checks ──────────────────────────
class TestLoadIdsExtrasAndFleet(_IsolatedTestCase):
    def _write_ids_file(self, path, data):
        with open(path, "w") as f:
            json.dump(data, f)

    def test_wrong_extras_count_exits(self):
        """N30: _load_ids must exit if extra_telemetry_ids count != 57."""
        vehicle_ids = [f"VIN_{i}" for i in range(48)]
        data = {
            "vehicle_ids": vehicle_ids, "vins": vehicle_ids,
            "extra_telemetry_ids": [f"u{i}" for i in range(10)],  # wrong: 10
            "fleet_id": rmd.FLEET_ID,
        }
        data["sha256"] = rmd._list_hash(data)
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as tf:
            path = tf.name
        self._write_ids_file(path, data)
        try:
            with patch.object(rmd, "PARTNER_IDS_PATH", path):
                with self.assertRaises(SystemExit):
                    rmd._load_ids()
        finally:
            os.unlink(path)

    def test_wrong_fleet_id_exits(self):
        """N31: _load_ids must exit if fleet_id doesn't match FLEET_ID."""
        vehicle_ids = [f"VIN_{i}" for i in range(48)]
        extra_ids = [f"u{i}" for i in range(57)]
        data = {
            "vehicle_ids": vehicle_ids, "vins": vehicle_ids,
            "extra_telemetry_ids": extra_ids,
            "fleet_id": "wrong-fleet",  # wrong fleet
        }
        data["sha256"] = rmd._list_hash(data)
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as tf:
            path = tf.name
        self._write_ids_file(path, data)
        try:
            with patch.object(rmd, "PARTNER_IDS_PATH", path):
                with self.assertRaises(SystemExit):
                    rmd._load_ids()
        finally:
            os.unlink(path)


# ─── N34/N35: main guard env called; --stage required ───────────────────────
class TestMainGuardsEnforced(_IsolatedTestCase):
    def test_stage_is_required(self):
        """N35: --stage must be required; no default."""
        with patch("sys.argv", ["script", "--expected-account", "123456789012"]):
            with self.assertRaises(SystemExit):
                rmd.main()

    def test_expected_account_is_required(self):
        """C1: --expected-account must be required."""
        with patch("sys.argv", ["script", "--stage", "staging"]):
            with self.assertRaises(SystemExit):
                rmd.main()

    def test_guard_env_called_from_main(self):
        """N34: main must call _guard_env; skipping it means no account check."""
        guard_calls = []

        def _fake_guard(profile=None, expected_account="", expected_region=rmd.REGION):
            guard_calls.append(expected_account)

        with patch("sys.argv",
                   ["script", "--stage", "staging", "--expected-account", "123456789012",
                    "--build-list"]), \
             patch.object(rmd, "_guard_stage"), \
             patch.object(rmd, "_guard_env", side_effect=_fake_guard), \
             patch.object(rmd, "cmd_build_list"):
            rmd.main()
        self.assertIn("123456789012", guard_calls,
                      "_guard_env must be called with the expected account (N34 mutation check)")


# ─── cmd_apply ordering, gates and drain (N36-N38, A1, I1, I6, W1) ──────────
class TestCmdApplyBehavior(_IsolatedTestCase):
    """cmd_apply with the collectors and drain helpers replaced by recorders."""

    LOG_GROUP = "/aws/lambda/cms-staging-storage-FleetMembershipPublisher-x"

    def setUp(self):
        self.ids = _full_ids()
        _write_baseline_set(self.ids)
        self.log = []
        self.logs, self.cfn = MagicMock(name="logs"), MagicMock(name="cfn")
        self.ext = _fake_ext()
        self.confirm_args = None

    def _apply(self, pre=None, veh=None, remaining=None, drain_cp=None,
               confirm_effect=None, plg_effect=None, logs="default", preflight_effect=None,
               present=48, drifted=0, **kw):
        pre = pre if pre is not None else [rmd.TableResult("fleet_enrollment", "t", 0, 0, 0, 0)]
        veh = veh if veh is not None else [rmd.TableResult("vehicles", "t", 48, 155, 0, 48)]
        if drain_cp is not None:
            rmd._cp_save(rmd.DRAIN_CP_KEY, drain_cp)

        def _plg(*a, **k):
            self.log.append("log_group")
            if plg_effect:
                raise plg_effect
            return self.LOG_GROUP

        def _pre(*a, **k):
            self.log.append("pre")
            return pre

        def _find(*a, **k):
            self.log.append("remaining")
            return remaining or []

        def _confirm(*a, **k):
            self.log.append("confirm")
            self.confirm_args = a
            if confirm_effect:
                raise confirm_effect

        def _veh(*a, **k):
            self.log.append("vehicles")
            return veh

        def _pre_ext(*a, **k):
            self.log.append("ext_preflight")
            if preflight_effect:
                raise preflight_effect

        def _ext(*a, **k):
            self.log.append("ext")
            return [rmd.TableResult("cvx_findings", "t", 1, 2, 0, 1)]

        with patch.object(rmd, "_load_ids", return_value=self.ids), \
             patch.object(rmd, "_first_run_vehicle_check", side_effect=lambda *a, **k: (present, drifted)), \
             patch.object(rmd, "_ext_preflight", side_effect=_pre_ext), \
             patch.object(rmd, "_ext_apply", side_effect=_ext), \
             patch.object(rmd, "_publisher_log_group", side_effect=_plg), \
             patch.object(rmd, "_collect_pre_vehicle", side_effect=_pre), \
             patch.object(rmd, "_find_fleet_enrollment", side_effect=_find), \
             patch.object(rmd, "_confirm_enrollment_drain", side_effect=_confirm), \
             patch.object(rmd, "_collect_vehicle_tables", side_effect=_veh), \
             patch("time.sleep", side_effect=AssertionError("cmd_apply must not sleep")):
            kw.setdefault("ext", self.ext)
            rmd.cmd_apply(MagicMock(name="ddb"), STAGE,
                          logs=self.logs if logs == "default" else logs, cfn=self.cfn, **kw)

    def _cp(self):
        return {"started_at": time.time() - 30, "vehicles": {"V0": "ABC123"}}

    def test_happy_path_order(self):
        """N37/W1: log group, pre-vehicle, remaining check, drain confirm, then vehicles."""
        self._apply(pre=[rmd.TableResult("fleet_enrollment", "t", 48, 155, 0, 48)],
                    drain_cp=self._cp())
        self.assertEqual(self.log, ["log_group", "ext_preflight", "pre", "remaining", "confirm", "vehicles", "ext"])

    def test_confirm_receives_checkpoint_timeout_and_log_group(self):
        cp = self._cp()
        self._apply(pre=[rmd.TableResult("fleet_enrollment", "t", 1, 1, 0, 1)], drain_cp=cp,
                    drain_timeout=123, poll_interval=4)
        self.assertEqual(self.confirm_args, (self.logs, self.LOG_GROUP, cp, 123, 4))

    def test_gate_failure_stops_before_any_delete(self):
        """I1/I6: a failing integrity gate stops apply before the log group and any delete."""
        marker = _read_marker_file()
        marker["list_hash"] = "sha256:stale"
        _rewrite_marker(marker)
        with self.assertRaises(SystemExit) as ctx:
            self._apply()
        self.assertEqual(ctx.exception.code, 1)
        self.assertEqual(self.log, [])

    def test_publisher_lookup_runs_before_any_delete(self):
        """W1: an unresolvable publisher log group stops apply before anything is deleted."""
        with self.assertRaises(SystemExit):
            self._apply(plg_effect=SystemExit("[ABORT] no publisher"))
        self.assertEqual(self.log, ["log_group"])

    def test_requires_external_clients_before_any_delete(self):
        with self.assertRaises(SystemExit) as ctx:
            self._apply(ext=None)
        self.assertIn("needs the external", str(ctx.exception.code))
        self.assertEqual(self.log, ["log_group"])

    def test_external_preflight_failure_stops_before_any_delete(self):
        with self.assertRaises(SystemExit):
            self._apply(preflight_effect=SystemExit("[ABORT] no backup"))
        self.assertEqual(self.log, ["log_group", "ext_preflight"])

    def test_first_run_requires_every_listed_vehicle(self):
        """S9: a drifted list (a vehicle renamed or re-keyed) stops before any delete."""
        with self.assertRaises(SystemExit) as ctx:
            self._apply(present=47)
        self.assertIn("only 47 of 48 listed vehicles exist", str(ctx.exception.code))
        self.assertNotIn("pre", self.log)
        with self.assertRaises(SystemExit) as ctx:
            self._apply(drifted=1)
        self.assertIn("1 have a VIN off the list", str(ctx.exception.code))
        self.assertNotIn("pre", self.log)

    def test_resume_skips_the_first_run_vehicle_check(self):
        rmd._cp_save("telemetry", {"completed_ids": [], "deleted_count": 0})
        self._apply(present=0)
        self.assertIn("vehicles", self.log)

    def test_first_run_vehicle_check_reads_vins_from_the_vehicles_table(self):
        vt = rmd._st(STAGE, "vehicles")
        rows = [{"vehicleId": _s(v), "vin": _s(v), "fleetId": _s("x")} for v in TEST_VINS]
        ddb = FakeDdb({vt: rows})
        self.assertEqual(rmd._first_run_vehicle_check(ddb, STAGE, self.ids), (48, 0))
        self.assertEqual({c[1] for c in ddb.calls if c[0] == "get_item"}, {vt})
        rows[3]["vin"] = _s("NONPARTNERVIN0003")  # vin moved off the list, vehicleId kept
        del rows[5]["vin"]
        rows[7]["vin"] = _s(TEST_VINS[8])  # another listed VIN: still not this vehicle's
        self.assertEqual(rmd._first_run_vehicle_check(FakeDdb({vt: rows}), STAGE, self.ids), (48, 3))
        self.assertEqual(rmd._first_run_vehicle_check(FakeDdb({vt: rows[:40]}), STAGE, self.ids)[0], 40)

    def test_vehicle_refusal_skips_external_steps(self):
        with self.assertRaises(SystemExit) as ctx:
            self._apply(veh=[rmd.TableResult("vehicles", "t", 0, 10, 1, 0)])
        self.assertEqual(ctx.exception.code, 1)
        self.assertNotIn("ext", self.log)

    def test_lake_delete_is_the_only_statement_the_athena_guard_lets_through(self):
        self._apply()
        calls = self.ext.athena.meta.events.register_first.call_args_list
        sql_hook = [c for c in calls if c.args[0].startswith("before-parameter-build")][0].args[1]
        sql_hook(params={"QueryString": rmd._lake_delete_sql(STAGE, sorted(TEST_VINS))})
        with self.assertRaises(rmd.AthenaStatementRefused):
            sql_hook(params={"QueryString": "DELETE FROM dms_staging.repair_orders"})

    def test_requires_logs_and_cfn_clients(self):
        with self.assertRaises(SystemExit) as ctx:
            self._apply(logs=None)
        self.assertIn("needs logs and cloudformation clients", str(ctx.exception.code))
        self.assertEqual(self.log, [])

    def test_pre_vehicle_refusal_stops_before_vehicles(self):
        """A1/W3: a refused pre-vehicle table stops apply before the drain and vehicles."""
        with self.assertRaises(SystemExit) as ctx:
            self._apply(pre=[rmd.TableResult("telemetry", "t", 0, 10, 1, 0)])
        self.assertIn("Guard failure on pre-vehicle tables", str(ctx.exception.code))
        self.assertNotIn("vehicles", self.log)
        self.assertNotIn("confirm", self.log)

    def test_remaining_partner_enrollment_stops_before_vehicles(self):
        """W3: a partner enrollment row still present stops apply before vehicles."""
        row = {"PK": {"S": f"FLEET#{rmd.FLEET_ID}"}, "SK": {"S": "VEHICLE#V0"}}
        with self.assertRaises(SystemExit) as ctx:
            self._apply(remaining=[row], drain_cp=self._cp())
        self.assertIn("partner fleet-enrollment row(s) remain", str(ctx.exception.code))
        self.assertNotIn("vehicles", self.log)
        self.assertNotIn("confirm", self.log)

    def test_enrollment_deleted_without_checkpoint_stops(self):
        """A2: deleted enrollment rows with no drain checkpoint must not reach vehicles."""
        with self.assertRaises(SystemExit) as ctx:
            self._apply(pre=[rmd.TableResult("fleet_enrollment", "t", 5, 10, 0, 5)])
        self.assertIn("no drain checkpoint", str(ctx.exception.code))
        self.assertNotIn("vehicles", self.log)

    def test_nothing_deleted_and_no_checkpoint_skips_confirm(self):
        self._apply()
        self.assertEqual(self.log, ["log_group", "ext_preflight", "pre", "remaining", "vehicles", "ext"])

    def test_resume_confirms_checkpoint_from_earlier_run(self):
        """A3/A4: a resume that deletes no enrollment rows still confirms the saved drain."""
        cp = self._cp()
        self._apply(drain_cp=cp)  # pre returns enrollment deleted=0
        self.assertEqual(self.log, ["log_group", "ext_preflight", "pre", "remaining", "confirm", "vehicles", "ext"])
        self.assertEqual(self.confirm_args[2], cp)

    def test_unconfirmed_drain_stops_before_vehicles(self):
        with self.assertRaises(SystemExit):
            self._apply(drain_cp=self._cp(), confirm_effect=SystemExit("[ABORT] not drained"))
        self.assertNotIn("vehicles", self.log)

    def test_apply_exits_1_on_vehicle_table_refusal(self):
        """N38: a refused vehicles/fleets table makes apply exit 1."""
        with self.assertRaises(SystemExit) as ctx:
            self._apply(veh=[rmd.TableResult("vehicles", "t", 0, 10, 1, 0)])
        self.assertEqual(ctx.exception.code, 1)


# ─── W1: drain checkpoint written by the fleet-enrollment processor ─────────
class TestFleetEnrollmentDrainCheckpoint(_IsolatedTestCase):
    TABLE = rmd._st(STAGE, "fleet-enrollment")
    VEHICLES = rmd._st(STAGE, "vehicles")
    PK = f"FLEET#{rmd.FLEET_ID}"
    VIN = "1ABCDEFGH00XYZ789"

    def _queue_find_and_count(self, s, vids):
        s.add_response("query", _query_resp([
            {"PK": {"S": self.PK}, "SK": {"S": f"VEHICLE#{v}"},
             "vehicleId": {"S": v}, "fleetId": {"S": rmd.FLEET_ID}} for v in vids]))
        for _ in vids:
            s.add_response("query", _query_resp([]))
        s.add_response("scan", _count_resp(len(vids)), {"TableName": self.TABLE, "Select": "COUNT"})

    def _queue_vin(self, s, vid, vin):
        item = {"vin": {"S": vin}} if vin else None
        s.add_response("get_item", _get_item_resp(item),
                       {"TableName": self.VEHICLES, "Key": {"vehicleId": {"S": vid}},
                        "ProjectionExpression": "vin"})

    def test_checkpoint_saved_before_delete_survives_a_crash(self):
        """W1/A2: the checkpoint exists even when the delete itself fails."""
        ids = _make_ids(vehicle_ids=["VIN001"])
        ddb = boto3.Session(region_name="us-west-2").client("dynamodb")
        before = time.time()
        with Stubber(ddb) as s:
            self._queue_find_and_count(s, ["VIN001"])
            self._queue_vin(s, "VIN001", self.VIN)
            s.add_client_error("batch_write_item", "InternalServerError")
            with self.assertRaises(ClientError):
                rmd._process_fleet_enrollment(ddb, STAGE, ids, mode="apply")
        cp = rmd._cp_load(rmd.DRAIN_CP_KEY)
        self.assertIsNotNone(cp, "drain checkpoint must be saved before the delete")
        self.assertEqual(cp["vehicles"], {"VIN001": "XYZ789"})
        self.assertGreaterEqual(cp["started_at"], before)

    def test_missing_vin_refuses_before_any_delete(self):
        """W1: a vehicle the publisher cannot resolve stops the enrollment delete."""
        ids = _make_ids(vehicle_ids=["VIN001"])
        ddb = boto3.Session(region_name="us-west-2").client("dynamodb")
        with Stubber(ddb) as s:
            self._queue_find_and_count(s, ["VIN001"])
            self._queue_vin(s, "VIN001", None)
            with self.assertRaises(SystemExit) as ctx:
                rmd._process_fleet_enrollment(ddb, STAGE, ids, mode="apply")
            s.assert_no_pending_responses()
        self.assertIn("no usable vin", str(ctx.exception.code))
        self.assertIsNone(rmd._cp_load(rmd.DRAIN_CP_KEY))

    def test_resume_keeps_earliest_start_and_unions_vehicles(self):
        rmd._cp_save(rmd.DRAIN_CP_KEY, {"started_at": 1000.0, "vehicles": {"VIN000": "AAAAAA"}})
        ids = _make_ids(vehicle_ids=["VIN001"])
        ddb = boto3.Session(region_name="us-west-2").client("dynamodb")
        with Stubber(ddb) as s:
            self._queue_find_and_count(s, ["VIN001"])
            self._queue_vin(s, "VIN001", self.VIN)
            s.add_response("batch_write_item", _bw_resp())
            result = rmd._process_fleet_enrollment(ddb, STAGE, ids, mode="apply")
        self.assertEqual(result.deleted, 1)
        cp = rmd._cp_load(rmd.DRAIN_CP_KEY)
        self.assertEqual(cp["started_at"], 1000.0)
        self.assertEqual(cp["vehicles"], {"VIN000": "AAAAAA", "VIN001": "XYZ789"})

    def test_dry_run_writes_no_checkpoint(self):
        ids = _make_ids(vehicle_ids=["VIN001"])
        ddb = boto3.Session(region_name="us-west-2").client("dynamodb")
        with Stubber(ddb) as s:
            self._queue_find_and_count(s, ["VIN001"])
            rmd._process_fleet_enrollment(ddb, STAGE, ids, mode="dry")
            s.assert_no_pending_responses()
        self.assertIsNone(rmd._cp_load(rmd.DRAIN_CP_KEY))


# ─── W2 (cycle 3 E1-E3): enrollment guard trusts the key, not the attributes ─
class TestFleetEnrollmentKeyDerivedGuard(_IsolatedTestCase):
    """Rows whose attributes name a partner but whose key does not (or vice versa)."""

    TABLE = rmd._st(STAGE, "fleet-enrollment")
    GOOD_PK = f"FLEET#{rmd.FLEET_ID}"

    def _run(self, fleet_rows, gsi_rows):
        ids = _make_ids(vehicle_ids=["VIN001"])
        ddb = boto3.Session(region_name="us-west-2").client("dynamodb")
        with Stubber(ddb) as s:
            s.add_response("query", _query_resp(fleet_rows))
            s.add_response("query", _query_resp(gsi_rows))
            s.add_response("scan", _count_resp(2), {"TableName": self.TABLE, "Select": "COUNT"})
            # nothing else queued: a vin lookup or a delete raises
            result = rmd._process_fleet_enrollment(ddb, STAGE, ids, mode="apply")
            s.assert_no_pending_responses()
        return result

    def _good_row(self):
        return {"PK": {"S": self.GOOD_PK}, "SK": {"S": "VEHICLE#VIN001"},
                "vehicleId": {"S": "VIN001"}, "fleetId": {"S": rmd.FLEET_ID}}

    def test_partner_vehicle_attribute_with_non_partner_sk_is_refused(self):
        """E1 (the cycle 2 demo row): vehicleId attr is a partner, SK is not."""
        bad = {"PK": {"S": self.GOOD_PK}, "SK": {"S": "VEHICLE#NON_PARTNER"},
               "vehicleId": {"S": "VIN001"}, "fleetId": {"S": rmd.FLEET_ID}}
        result = self._run([self._good_row(), bad], [])
        self.assertEqual((result.refused, result.deleted), (1, 0))

    def test_partner_fleet_attribute_with_non_partner_pk_is_refused(self):
        """E2: fleetId attr is the partner fleet, PK is another fleet."""
        bad = {"PK": {"S": "FLEET#other-fleet"}, "SK": {"S": "VEHICLE#VIN001"},
               "vehicleId": {"S": "VIN001"}, "fleetId": {"S": rmd.FLEET_ID}}
        result = self._run([], [bad])
        self.assertEqual((result.refused, result.deleted), (1, 0))

    def test_vehicle_attribute_disagreeing_with_partner_sk_is_refused(self):
        """E3: SK is a partner vehicle but the vehicleId attribute names another."""
        bad = {"PK": {"S": self.GOOD_PK}, "SK": {"S": "VEHICLE#VIN001"},
               "vehicleId": {"S": "NON_PARTNER"}, "fleetId": {"S": rmd.FLEET_ID}}
        result = self._run([bad], [])
        self.assertEqual((result.refused, result.deleted), (1, 0))


# ─── W1: publisher log parsing and drain confirmation ───────────────────────
def _pub_event(suffix, fleet=rmd.FLEET_ID, action="unenrolled"):
    """A FilterLogEvents event in the real publisher format (sampled 2026-10-02)."""
    return {
        "logStreamName": "2026/10/02/[$LATEST]abc", "timestamp": 1, "ingestionTime": 1,
        "eventId": "e1",
        "message": ("[INFO]\t2026-10-02T21:00:00.000Z\t0f1b2b7e-e3fa-4ee9-83e6-97d819eb0688\t"
                    f"Published fleet-membership: action={action} vin=***{suffix} "
                    f"fleet_id={fleet}\n"),
    }


def _skip_event(vid, fleet=rmd.FLEET_ID, action="unenrolled"):
    return {
        "logStreamName": "2026/10/02/[$LATEST]abc", "timestamp": 1, "ingestionTime": 1,
        "eventId": "e2",
        "message": ("[WARNING]\t2026-10-02T21:00:00.000Z\t8780e4be-eae3-46f2-b313-759a76b0a653\t"
                    f"Skipping pair — VIN not resolved: vehicle_id={vid} fleet_id={fleet} "
                    f"action={action}\n"),
    }


def _fle_resp(events, token=None):
    r = {"events": events, **_resp_meta()}
    if token:
        r["nextToken"] = token
    return r


class TestScanPublisherLogs(_IsolatedTestCase):
    LG = "/aws/lambda/pub"

    def _logs(self):
        return boto3.Session(region_name="us-west-2").client("logs")

    def test_follows_next_token_and_filters_by_fleet_and_action(self):
        logs = self._logs()
        base = {"logGroupName": self.LG, "startTime": 1000, "endTime": 2000,
                "filterPattern": f'"fleet_id={rmd.FLEET_ID}"'}
        with Stubber(logs) as s:
            s.add_response("filter_log_events",
                           _fle_resp([_pub_event("AAAAAA"), _pub_event("BBBBBB", action="enrolled"),
                                      _pub_event("CCCCCC", fleet="other-fleet")], token="t1"),
                           base)
            s.add_response("filter_log_events",
                           _fle_resp([_pub_event("DDDDDD"), _skip_event("V7")]),
                           dict(base, nextToken="t1"))
            unenrolled, unresolved = rmd._scan_publisher_logs(logs, self.LG, 1000, 2000, rmd.FLEET_ID)
            s.assert_no_pending_responses()
        self.assertEqual(unenrolled, {"AAAAAA", "DDDDDD"})
        self.assertEqual(unresolved, {"V7"})

    def test_repeated_token_raises(self):
        logs = self._logs()
        with Stubber(logs) as s:
            s.add_response("filter_log_events", _fle_resp([], token="t1"))
            s.add_response("filter_log_events", _fle_resp([], token="t1"))
            with self.assertRaises(RuntimeError):
                rmd._scan_publisher_logs(logs, self.LG, 1, 2, rmd.FLEET_ID)

    def test_page_cap_raises(self):
        logs = self._logs()
        with Stubber(logs) as s, patch.object(rmd, "MAX_LOG_PAGES", 2):
            s.add_response("filter_log_events", _fle_resp([], token="t1"))
            s.add_response("filter_log_events", _fle_resp([], token="t2"))
            with self.assertRaises(RuntimeError):
                rmd._scan_publisher_logs(logs, self.LG, 1, 2, rmd.FLEET_ID)

    def test_non_dict_page_raises_instead_of_looping(self):
        with self.assertRaises(TypeError):
            rmd._scan_publisher_logs(MagicMock(), self.LG, 1, 2, rmd.FLEET_ID)


class TestConfirmEnrollmentDrain(_IsolatedTestCase):
    LG = "/aws/lambda/pub"

    def setUp(self):
        self.started = time.time() - 60
        self.cp = {"started_at": self.started,
                   "vehicles": {"V0": "AAAAAA", "V1": "BBBBBB"}}
        self.logs = boto3.Session(region_name="us-west-2").client("logs")
        self.stub = Stubber(self.logs)
        self.stub.activate()

    def tearDown(self):
        self.stub.deactivate()

    def _queue(self, events):
        from botocore.stub import ANY
        self.stub.add_response("filter_log_events", _fle_resp(events), {
            "logGroupName": self.LG,
            "startTime": int((self.started - rmd.DRAIN_LOG_SLACK_SECONDS) * 1000),
            "endTime": ANY,
            "filterPattern": f'"fleet_id={rmd.FLEET_ID}"',
        })

    def _confirm(self, timeout=0, poll=7):
        rmd._confirm_enrollment_drain(self.logs, self.LG, self.cp, timeout, poll)

    def test_returns_when_every_vehicle_is_unenrolled(self):
        self._queue([_pub_event("AAAAAA"), _pub_event("BBBBBB")])
        with patch("time.sleep", side_effect=AssertionError("no wait needed")):
            self._confirm()
        self.stub.assert_no_pending_responses()

    def test_polls_until_the_last_vehicle_appears(self):
        self._queue([_pub_event("AAAAAA")])
        self._queue([_pub_event("AAAAAA"), _pub_event("BBBBBB")])
        sleeps = []
        with patch("time.sleep", side_effect=sleeps.append):
            self._confirm(timeout=600)
        self.assertEqual(sleeps, [7])
        self.stub.assert_no_pending_responses()

    def test_times_out_without_deleting(self):
        self._queue([_pub_event("AAAAAA")])
        with patch("time.sleep", side_effect=AssertionError("must not wait past the deadline")):
            with self.assertRaises(SystemExit) as ctx:
                self._confirm(timeout=0)
        self.assertIn("drain not confirmed", str(ctx.exception.code))
        self.assertIn("1 of 2", str(ctx.exception.code))

    def test_enrolled_and_other_fleet_lines_do_not_count(self):
        self._queue([_pub_event("AAAAAA"), _pub_event("BBBBBB", action="enrolled"),
                     _pub_event("BBBBBB", fleet="other-fleet")])
        with self.assertRaises(SystemExit) as ctx:
            self._confirm(timeout=0)
        self.assertIn("drain not confirmed", str(ctx.exception.code))

    def test_unresolved_vin_for_a_recorded_vehicle_stops(self):
        self._queue([_pub_event("AAAAAA"), _pub_event("BBBBBB"), _skip_event("V1")])
        with self.assertRaises(SystemExit) as ctx:
            self._confirm(timeout=600)
        self.assertIn("could not resolve a VIN", str(ctx.exception.code))

    def test_unresolved_vin_for_another_vehicle_is_ignored(self):
        self._queue([_pub_event("AAAAAA"), _pub_event("BBBBBB"), _skip_event("OTHER")])
        self._confirm()

    def test_malformed_checkpoint_stops_before_reading_logs(self):
        for cp in ({"started_at": self.started}, {"vehicles": {"V0": "AAAAAA"}},
                   {"started_at": "yesterday", "vehicles": {"V0": "AAAAAA"}}):
            with self.assertRaises(SystemExit) as ctx:
                rmd._confirm_enrollment_drain(self.logs, self.LG, cp, 0, 0)
            self.assertIn("malformed", str(ctx.exception.code))

    def test_shared_suffix_stops(self):
        cp = {"started_at": self.started, "vehicles": {"V0": "AAAAAA", "V1": "AAAAAA"}}
        with self.assertRaises(SystemExit) as ctx:
            rmd._confirm_enrollment_drain(self.logs, self.LG, cp, 0, 0)
        self.assertIn("share a VIN suffix", str(ctx.exception.code))


class TestPublisherLogGroup(_IsolatedTestCase):
    ARN = ("arn:aws:lambda:us-west-2:123456789012:function:"
           "cms-staging-storage-FleetMembershipPublisher2AAD54-AbCdEf")
    LG = "/aws/lambda/cms-staging-storage-FleetMembershipPublisher2AAD54-AbCdEf"

    def _clients(self):
        session = boto3.Session(region_name="us-west-2")
        cfn, logs = session.client("cloudformation"), session.client("logs")
        # guard first, so the test also proves both calls are reads
        readonly_guard.install_on_client(cfn)
        readonly_guard.install_on_client(logs)
        return cfn, logs

    def _stack(self, outputs):
        return {"Stacks": [{"StackName": "cms-staging-storage", "CreationTime": "2026-01-01",
                            "StackStatus": "UPDATE_COMPLETE", "Outputs": outputs}],
                **_resp_meta()}

    def test_resolves_log_group_from_stack_output(self):
        cfn, logs = self._clients()
        with Stubber(cfn) as sc, Stubber(logs) as sl:
            sc.add_response("describe_stacks", self._stack([
                {"OutputKey": "DmsAlertPublisherArn", "OutputValue": "arn:aws:lambda:x:function:y"},
                {"OutputKey": "FleetMembershipPublisherArn", "OutputValue": self.ARN}]),
                {"StackName": "cms-staging-storage"})
            sl.add_response("describe_log_groups",
                            {"logGroups": [{"logGroupName": self.LG}], **_resp_meta()},
                            {"logGroupNamePrefix": self.LG})
            self.assertEqual(rmd._publisher_log_group(cfn, logs, STAGE), self.LG)

    def test_missing_output_stops_before_logs_call(self):
        cfn, logs = self._clients()
        with Stubber(cfn) as sc, Stubber(logs):
            sc.add_response("describe_stacks", self._stack([]))
            with self.assertRaises(SystemExit) as ctx:
                rmd._publisher_log_group(cfn, logs, STAGE)
        self.assertIn("FleetMembershipPublisherArn", str(ctx.exception.code))

    def test_missing_log_group_stops(self):
        cfn, logs = self._clients()
        with Stubber(cfn) as sc, Stubber(logs) as sl:
            sc.add_response("describe_stacks", self._stack([
                {"OutputKey": "FleetMembershipPublisherArn", "OutputValue": self.ARN}]))
            sl.add_response("describe_log_groups",
                            {"logGroups": [{"logGroupName": self.LG + "-other"}], **_resp_meta()})
            with self.assertRaises(SystemExit) as ctx:
                rmd._publisher_log_group(cfn, logs, STAGE)
        self.assertIn("not found", str(ctx.exception.code))


# ─── W5 (RG:W5b/W5c): the read-only guard itself ────────────────────────────
class TestReadonlyGuard(_IsolatedTestCase):
    def test_write_raises_even_with_a_queued_response(self):
        """RG:W5b/W5c: guard registered first stops a write the Stubber would answer."""
        ddb = boto3.Session(region_name="us-west-2").client("dynamodb")
        readonly_guard.install_on_client(ddb)
        with Stubber(ddb) as s:
            s.add_response("batch_write_item", _bw_resp())
            with self.assertRaises(readonly_guard.ReadOnlyViolation):
                ddb.batch_write_item(RequestItems={"t": [
                    {"DeleteRequest": {"Key": {"vehicleId": {"S": "V0"}}}}]})

    def test_reads_pass_through(self):
        ddb = boto3.Session(region_name="us-west-2").client("dynamodb")
        readonly_guard.install_on_client(ddb)
        with Stubber(ddb) as s:
            s.add_response("scan", _scan_resp([]))
            s.add_response("get_item", _get_item_resp(None))
            ddb.scan(TableName="t")
            ddb.get_item(TableName="t", Key={"vehicleId": {"S": "V0"}})
            s.assert_no_pending_responses()

    def test_classification(self):
        for op in ("Scan", "Query", "GetItem", "BatchGetItem", "DescribeTable",
                   "DescribeStacks", "DescribeLogGroups", "GetCallerIdentity", "ListTables"):
            self.assertTrue(readonly_guard._is_read(op), op)
        for op in ("BatchWriteItem", "DeleteItem", "PutItem", "UpdateItem",
                   "TransactWriteItems", "DeleteTable", "CreateBackup",
                   "DeleteLogGroup", "DeleteStack"):
            self.assertFalse(readonly_guard._is_read(op), op)

    def test_session_install_covers_clients_created_later(self):
        session = boto3.Session(region_name="us-west-2")
        readonly_guard.install(session)
        ddb = session.client("dynamodb")
        with Stubber(ddb) as s:
            s.add_response("delete_item", {**_resp_meta()})
            with self.assertRaises(readonly_guard.ReadOnlyViolation):
                ddb.delete_item(TableName="t", Key={"vehicleId": {"S": "V0"}})


# ─── main(): every mode but --apply runs on a guarded session ───────────────
class TestMainReadOnlyModes(_IsolatedTestCase):
    ARGV = ["script", "--stage", "staging", "--expected-account", "123456789012"]

    def _attempt_write(self, ddb):
        s = Stubber(ddb)
        s.add_response("batch_write_item", _bw_resp())
        s.activate()
        ddb.batch_write_item(RequestItems={"t": [
            {"DeleteRequest": {"Key": {"vehicleId": {"S": "V0"}}}}]})

    def _main(self, extra, target):
        with patch("sys.argv", self.ARGV + extra), patch.object(rmd, "_guard_env"), \
             patch.object(rmd, target, side_effect=lambda ddb, *a, **k: self._attempt_write(ddb)) as cmd:
            rmd.main()
        return cmd

    def test_dry_run_session_is_guarded(self):
        with self.assertRaises(readonly_guard.ReadOnlyViolation):
            self._main([], "cmd_dry_run")

    def test_verify_session_is_guarded(self):
        with self.assertRaises(readonly_guard.ReadOnlyViolation):
            self._main(["--verify"], "cmd_verify")

    def test_build_list_session_is_guarded(self):
        with self.assertRaises(readonly_guard.ReadOnlyViolation):
            self._main(["--build-list"], "cmd_build_list")

    def test_apply_session_is_not_guarded_and_gets_drain_clients(self):
        cmd = self._main(["--apply", "--drain-timeout", "321"], "cmd_apply")
        kwargs = cmd.call_args.kwargs
        self.assertEqual(kwargs["drain_timeout"], 321)
        self.assertEqual(kwargs["logs"].meta.service_model.service_name, "logs")
        self.assertEqual(kwargs["cfn"].meta.service_model.service_name, "cloudformation")


# ─── C3: the isolation itself ───────────────────────────────────────────────
class TestIsolation(_IsolatedTestCase):
    def test_path_constants_redirected(self):
        for name in _PATH_CONSTANTS:
            value = getattr(rmd, name)
            self.assertTrue(value.startswith(self.isolated_tmp + os.sep), f"{name}={value}")
            self.assertNotIn("/tmp/oem1", value)

    def test_aws_env_is_dummy_and_endpoint_is_closed(self):
        self.assertEqual(os.environ["AWS_ACCESS_KEY_ID"], "testing")
        self.assertNotIn("AWS_PROFILE", os.environ)
        self.assertNotIn("AWS_SESSION_TOKEN", os.environ)
        client = boto3.Session(region_name="us-west-2").client("dynamodb")
        self.assertEqual(client.meta.endpoint_url, _DEAD_ENDPOINT)

    def test_every_test_class_is_isolated(self):
        module = sys.modules[__name__]
        for obj in vars(module).values():
            if isinstance(obj, type) and issubclass(obj, unittest.TestCase):
                self.assertTrue(issubclass(obj, _IsolatedTestCase), obj.__name__)
        loose = [n for n, o in vars(module).items() if n.startswith("test") and callable(o)]
        self.assertEqual(loose, [], "module-level test functions bypass the isolation")

    def test_standalone_unittest_run_is_isolated(self):
        """C3: run this file with plain unittest (no pytest, no conftest)."""
        import subprocess
        here = os.path.abspath(__file__)
        r = subprocess.run(
            [sys.executable, here,
             "TestIsolation.test_path_constants_redirected",
             "TestIsolation.test_aws_env_is_dummy_and_endpoint_is_closed"],
            capture_output=True, text=True, timeout=120, cwd=os.path.dirname(here))
        self.assertEqual(r.returncode, 0, r.stderr[-2000:])
        self.assertIn("OK", r.stderr)


# ═══ Scope extension: DMS fleet membership, DMS repair orders, lake, CVX ═════
class FakeDdb:
    """Keyword-only DynamoDB fake: key-condition queries, scans, batch deletes, backups."""

    def __init__(self, tables, page=2):
        self.tables = {t: [dict(i) for i in items] for t, items in tables.items()}
        self.page, self.deletes, self.calls = page, [], []
        self.backups, self.stream_arn = {}, "arn:aws:dynamodb:us-west-2:123456789012:table/x/stream/1"

    def _page(self, items, start):
        i = int(start["__i"]["N"]) if start else 0
        out = {"Items": items[i:i + self.page], "Count": len(items[i:i + self.page])}
        if i + self.page < len(items):
            out["LastEvaluatedKey"] = {"__i": {"N": str(i + self.page)}}
        return out

    @staticmethod
    def _project(items, proj, names):
        """Apply a ProjectionExpression the way DynamoDB does (review cycle 5 C1)."""
        if not proj:
            return items
        keep = [(names or {}).get(a.strip(), a.strip()) for a in proj.split(",")]
        return [{k: v for k, v in i.items() if k in keep} for i in items]

    def query(self, *, TableName, KeyConditionExpression, ExpressionAttributeValues,
              IndexName=None, ProjectionExpression=None, ExpressionAttributeNames=None,
              ExclusiveStartKey=None):
        self.calls.append(("query", TableName, IndexName))
        attr = KeyConditionExpression.split(" = ")[0]
        val = ExpressionAttributeValues[":v"]
        matched = [i for i in self.tables[TableName] if i.get(attr) == val]
        return self._page(self._project(matched, ProjectionExpression, ExpressionAttributeNames),
                          ExclusiveStartKey)

    def scan(self, *, TableName, Select=None, ProjectionExpression=None,
             ExpressionAttributeNames=None, ExclusiveStartKey=None, **_):
        self.calls.append(("scan", TableName, Select))
        if Select == "COUNT":
            return {"Count": len(self.tables[TableName])}
        return self._page(self._project(self.tables[TableName], ProjectionExpression,
                                        ExpressionAttributeNames), ExclusiveStartKey)

    def get_item(self, *, TableName, Key, ProjectionExpression=None, **_):
        self.calls.append(("get_item", TableName, tuple(sorted(Key))))
        for i in self.tables.get(TableName, []):
            if all(i.get(k) == v for k, v in Key.items()):
                return {"Item": self._project([i], ProjectionExpression, None)[0]}
        return {}

    def batch_write_item(self, *, RequestItems):
        for table, reqs in RequestItems.items():
            for r in reqs:
                key = r["DeleteRequest"]["Key"]
                self.deletes.append((table, key))
                self.calls.append(("delete", table, None))
                self.tables[table] = [i for i in self.tables[table]
                                      if any(i.get(k) != v for k, v in key.items())]
        return {"UnprocessedItems": {}}

    def describe_table(self, *, TableName):
        return {"Table": {"LatestStreamArn": self.stream_arn}}

    def list_backups(self, *, TableName, BackupType, ExclusiveStartBackupArn=None):
        self.calls.append(("list_backups", TableName, BackupType))
        return {"BackupSummaries": self.backups.get(TableName, [])}

    def create_backup(self, *, TableName, BackupName):
        self.calls.append(("backup", TableName, None))
        return {"BackupDetails": {"BackupArn": f"arn:x:table/{TableName}/backup/1"}}

    def describe_backup(self, *, BackupArn):
        return {"BackupDescription": {"BackupDetails": {"BackupStatus": "AVAILABLE"}}}


BACKUP_TABLES = [  # literal on purpose (review cycle 4 C1)
    "cms-staging-storage-telemetry", "cms-staging-storage-dtc-history",
    "cms-staging-storage-service-history", "cms-staging-storage-trips",
    "cms-staging-storage-safety-events", "cms-staging-storage-maintenance-alerts",
    "cms-staging-storage-warranty-claims", "cms-staging-storage-fleet-enrollment",
    "cms-staging-storage-vehicles", "cms-staging-storage-fleets",
    "dms-staging-fleet-membership",
    "dms-staging-repair-orders", "vsa-staging-avx-findings",
]


def _with_backups(ddb, skip=None, status="AVAILABLE"):
    for n in BACKUP_TABLES:
        if n != skip:
            ddb.backups[n] = [{"BackupName": f"oem1-removal-{n}", "BackupStatus": status}]
    return ddb


def _vin(i):
    return {"S": TEST_VINS[i]}


def _s(v):
    return {"S": v}


def _ids():
    return _full_ids()


class TestExtVinList(_IsolatedTestCase):
    def test_accepts_the_48_vins(self):
        self.assertEqual(rmd._validated_vins(_ids()), sorted(TEST_VINS))

    def test_rejects_quote_wrong_count_duplicates_and_bad_letters(self):
        for vins in (TEST_VINS[:-1] + ["1ZZTESTVN0000000'"], TEST_VINS[:-1],
                     TEST_VINS[:-1] + [TEST_VINS[0]], TEST_VINS[:-1] + ["1ZZTESTVI00000099"]):
            with self.assertRaises(SystemExit):
                rmd._validated_vins(dict(_ids(), vins=vins))

    def test_sql_list_refuses_unvalidated_values(self):
        with self.assertRaises(ValueError):
            rmd._vin_sql_list(["x' OR '1'='1"])
        self.assertEqual(rmd._vin_sql_list(TEST_VINS[:2]), f"'{TEST_VINS[0]}', '{TEST_VINS[1]}'")


class TestExtFleetMembership(_IsolatedTestCase):
    T = rmd._fm_table(STAGE)

    def _row(self, i, fleet=rmd.FLEET_ID):
        return {"vehicle_vin": _vin(i), "fleet_id": _s(fleet)}

    def test_dry_run_counts_and_never_deletes(self):
        ddb = FakeDdb({self.T: [self._row(0), self._row(1), {"vehicle_vin": _s("OTHERVIN"),
                                                                "fleet_id": _s("f")}]})
        r = rmd._process_ext_fm(ddb, STAGE, _ids(), mode="dry")
        self.assertEqual((r.found, r.total, r.refused, r.deleted), (2, 3, 0, 0))
        self.assertEqual(ddb.deletes, [])

    def test_apply_waits_for_the_publisher_then_deletes_residue_only(self):
        ddb = FakeDdb({self.T: [self._row(0), self._row(1), {"vehicle_vin": _s("OTHERVIN"),
                                                                "fleet_id": _s("f")}]})
        polls, clock = [], [1000.0]

        def _sleep(s):  # the publisher clears one row while we wait; the other stays
            polls.append(s)
            clock[0] += s
            ddb.tables[self.T] = [i for i in ddb.tables[self.T] if i["vehicle_vin"] != _vin(0)]

        with patch("time.sleep", side_effect=_sleep), patch("time.time", side_effect=lambda: clock[0]):
            r = rmd._process_ext_fm(ddb, STAGE, _ids(), mode="apply", timeout=12, poll=5)
        self.assertEqual(polls, [5, 5, 5])
        self.assertEqual(ddb.deletes, [(self.T, {"vehicle_vin": _vin(1),
                                                 "fleet_id": _s(rmd.FLEET_ID)})])
        self.assertEqual(r.deleted, 1)

    def test_listed_vin_in_another_fleet_refuses_and_deletes_nothing(self):
        ddb = FakeDdb({self.T: [self._row(0), self._row(1, fleet="other-fleet")]})
        r = rmd._process_ext_fm(ddb, STAGE, _ids(), mode="apply", timeout=0, poll=0)
        self.assertEqual((r.refused, r.deleted), (1, 0))
        self.assertEqual(ddb.deletes, [])

    def test_unlisted_vin_returned_by_the_query_refuses(self):
        """X8: a partner-fleet row whose VIN is not on the list must not be deleted."""
        ddb = FakeDdb({self.T: [self._row(0)]})
        with patch.object(rmd, "_find_fm", return_value=[
                self._row(0), {"vehicle_vin": _s("NONPARTNERVIN0001"), "fleet_id": _s(rmd.FLEET_ID)}]):
            r = rmd._process_ext_fm(ddb, STAGE, _ids(), mode="apply", timeout=0, poll=0)
        self.assertEqual((r.refused, r.deleted), (1, 0))
        self.assertEqual(ddb.deletes, [])

    def test_query_shape_against_the_service_model(self):
        ddb = boto3.Session(region_name="us-west-2").client("dynamodb")
        with Stubber(ddb) as s:
            s.add_response("query", _query_resp([]), {
                "TableName": self.T, "KeyConditionExpression": "vehicle_vin = :v",
                "ExpressionAttributeValues": {":v": _vin(0)},
                "ProjectionExpression": "vehicle_vin,fleet_id"})
            self.assertEqual(rmd._find_fm(ddb, STAGE, [TEST_VINS[0]]), [])


class TestExtRepairOrders(_IsolatedTestCase):
    T = rmd._ro_table(STAGE)

    def test_apply_deletes_partner_ros_by_ro_id_across_pages(self):
        rows = [{"ro_id": _s(f"RO-{i}"), "vehicle_vin": _vin(i % 2)} for i in range(5)]
        rows.append({"ro_id": _s("RO-KEEP"), "vehicle_vin": _s("NONPARTNERVIN0001")})
        ddb = FakeDdb({self.T: rows}, page=2)
        r = rmd._process_ext_ro(ddb, STAGE, _ids(), mode="apply")
        self.assertEqual(r.deleted, 5)
        self.assertEqual([i["ro_id"]["S"] for i in ddb.tables[self.T]], ["RO-KEEP"])
        self.assertEqual({k["ro_id"]["S"] for _, k in ddb.deletes}, {f"RO-{i}" for i in range(5)})
        self.assertTrue(all(list(k) == ["ro_id"] for _, k in ddb.deletes))

    def test_index_returning_another_vin_refuses_whole_table(self):
        ddb = FakeDdb({self.T: [{"ro_id": _s("RO-1"), "vehicle_vin": _vin(0)}]})
        with patch.object(rmd, "_find_ro", return_value=[
                {"ro_id": _s("RO-1"), "vehicle_vin": _vin(0)},
                {"ro_id": _s("RO-X"), "vehicle_vin": _s("NONPARTNERVIN0001")}]):
            r = rmd._process_ext_ro(ddb, STAGE, _ids(), mode="apply")
        self.assertEqual((r.refused, r.deleted), (1, 0))
        self.assertEqual(ddb.deletes, [])

    def test_dry_run_never_deletes(self):
        ddb = FakeDdb({self.T: [{"ro_id": _s("RO-1"), "vehicle_vin": _vin(0)}]})
        r = rmd._process_ext_ro(ddb, STAGE, _ids(), mode="dry")
        self.assertEqual((r.found, r.deleted), (1, 0))
        self.assertEqual(ddb.deletes, [])

    def test_query_shape_against_the_service_model(self):
        ddb = boto3.Session(region_name="us-west-2").client("dynamodb")
        with Stubber(ddb) as s:
            s.add_response("query", _query_resp([]), {
                "TableName": self.T, "IndexName": "vin-index",
                "KeyConditionExpression": "vehicle_vin = :v",
                "ExpressionAttributeValues": {":v": _vin(0)},
                "ProjectionExpression": "ro_id,vehicle_vin"})
            self.assertEqual(rmd._find_ro(ddb, STAGE, [TEST_VINS[0]]), [])


def _esm(filters):
    m = {"FunctionArn": "arn:aws:lambda:us-west-2:123456789012:function:broker"}
    if filters is not None:
        m["FilterCriteria"] = {"Filters": [{"Pattern": json.dumps(p)} for p in filters]}
    return m


class TestExtFindingsConsumers(_IsolatedTestCase):
    def _check(self, mappings, pipes=()):
        lam, pp = MagicMock(), MagicMock()
        lam.list_event_source_mappings.return_value = {"EventSourceMappings": mappings}
        pp.list_pipes.return_value = {"Pipes": list(pipes)}
        return rmd._check_findings_consumers(FakeDdb({}), lam, pp, STAGE)

    def test_insert_modify_filter_passes(self):
        self.assertIn("1 consumer", self._check([_esm([{"eventName": ["INSERT", "MODIFY"]}])]))

    def test_unfiltered_consumer_stops(self):
        with self.assertRaises(SystemExit):
            self._check([_esm(None)])

    def test_filter_that_admits_remove_stops(self):
        for pats in ([{"eventName": ["INSERT", "REMOVE"]}],
                     [{"eventName": ["INSERT"]}, {"dynamodb": {"Keys": {}}}],
                     [{"eventName": [{"anything-but": ["INSERT"]}]}]):
            with self.assertRaises(SystemExit, msg=pats):
                self._check([_esm(pats)])

    def test_pipe_on_the_stream_stops(self):
        with self.assertRaises(SystemExit):
            self._check([_esm([{"eventName": ["INSERT"]}])], pipes=[{"Name": "p"}])

    def test_follows_next_marker(self):
        lam, pp = MagicMock(), MagicMock()
        lam.list_event_source_mappings.side_effect = [
            {"EventSourceMappings": [_esm([{"eventName": ["INSERT"]}])], "NextMarker": "m"},
            {"EventSourceMappings": [_esm(None)]}]
        pp.list_pipes.return_value = {"Pipes": []}
        with self.assertRaises(SystemExit):
            rmd._check_findings_consumers(FakeDdb({}), lam, pp, STAGE)


class TestExtFindings(_IsolatedTestCase):
    T = rmd._findings_table(STAGE)

    def _ext(self):
        e = _fake_ext()
        e.lam.list_event_source_mappings.return_value = {
            "EventSourceMappings": [_esm([{"eventName": ["INSERT", "MODIFY"]}])]}
        e.pipes.list_pipes.return_value = {"Pipes": []}
        return e

    def _f(self, fid, i, scope_vin="same"):
        row = {"finding_id": _s(fid), "vin": _vin(i)}
        if scope_vin is not None:
            row["scope"] = {"M": {"vin": _vin(i) if scope_vin == "same" else _s(scope_vin)}}
        return row

    def test_apply_backs_up_then_deletes_and_records_the_time(self):
        ddb = FakeDdb({self.T: [self._f("F1", 0), self._f("F2", 1, scope_vin=None),
                                {"finding_id": _s("F-KEEP"), "vin": _s("NONPARTNERVIN0001")}]})
        before = time.time()
        r = rmd._process_ext_findings(ddb, self._ext(), STAGE, _ids(), mode="apply")
        self.assertEqual(r.deleted, 2)
        kinds = [c[0] for c in ddb.calls]
        self.assertLess(kinds.index("backup"), kinds.index("delete"))
        self.assertEqual([i["finding_id"]["S"] for i in ddb.tables[self.T]], ["F-KEEP"])
        self.assertGreaterEqual(rmd._cp_load("ext_cvx")["deleted_at"], before)

    def test_scope_vin_disagreeing_refuses_and_deletes_nothing(self):
        ddb = FakeDdb({self.T: [self._f("F1", 0), self._f("F2", 1, scope_vin="NONPARTNERVIN0001")]})
        r = rmd._process_ext_findings(ddb, self._ext(), STAGE, _ids(), mode="apply")
        self.assertEqual((r.refused, r.deleted), (1, 0))
        self.assertEqual(ddb.deletes, [])
        self.assertNotIn("backup", [c[0] for c in ddb.calls])
        self.assertIsNone(rmd._cp_load("ext_cvx"))

    def test_finding_found_by_vehicle_id_only_is_deleted(self):
        """S3: a finding with vehicle_id but no vin is found through by_vehicle."""
        ddb = FakeDdb({self.T: [{"finding_id": _s("FV"), "vehicle_id": _vin(3)},
                                {"finding_id": _s("F-KEEP"), "vin": _s("NONPARTNERVIN0001")}]})
        r = rmd._process_ext_findings(ddb, self._ext(), STAGE, _ids(), mode="apply")
        self.assertEqual(r.deleted, 1)
        self.assertEqual([i["finding_id"]["S"] for i in ddb.tables[self.T]], ["F-KEEP"])

    def test_vehicle_id_disagreeing_with_vin_refuses(self):
        ddb = FakeDdb({self.T: [{"finding_id": _s("F1"), "vin": _vin(0), "vehicle_id": _vin(1)}]})
        r = rmd._process_ext_findings(ddb, self._ext(), STAGE, _ids(), mode="apply")
        self.assertEqual((r.refused, r.deleted), (1, 0))

    def test_vehicle_id_outside_the_list_refuses_through_the_projection(self):
        """C1: the fake applies ProjectionExpression, so dropping vehicle_id from it fails here."""
        ddb = FakeDdb({self.T: [{"finding_id": _s("F1"), "vin": _vin(0),
                                 "vehicle_id": _s("NONPARTNERVIN0001"), "detail": _s("x")}]})
        r = rmd._process_ext_findings(ddb, self._ext(), STAGE, _ids(), mode="apply")
        self.assertEqual((r.refused, r.deleted), (1, 0))

    def test_projection_names_exactly_the_guarded_fields(self):
        items = rmd._find_findings(FakeDdb({self.T: [dict(self._f("F1", 0), detail=_s("x"),
                                                          vehicle_id=_vin(0))]}), STAGE, [TEST_VINS[0]])
        self.assertEqual(sorted(items[0]), ["finding_id", "scope", "vehicle_id", "vin"])

    def test_index_returning_an_unlisted_vin_refuses(self):
        ddb = FakeDdb({self.T: [self._f("F1", 0)]})
        with patch.object(rmd, "_find_findings", return_value=[
                self._f("F1", 0), {"finding_id": _s("FX"), "vin": _s("NONPARTNERVIN0001")}]):
            r = rmd._process_ext_findings(ddb, self._ext(), STAGE, _ids(), mode="apply")
        self.assertEqual((r.refused, r.deleted), (1, 0))
        self.assertEqual(ddb.deletes, [])

    def test_bad_consumer_stops_before_any_delete(self):
        ddb = FakeDdb({self.T: [self._f("F1", 0)]})
        e = self._ext()
        e.lam.list_event_source_mappings.return_value = {"EventSourceMappings": [_esm(None)]}
        with self.assertRaises(SystemExit):
            rmd._process_ext_findings(ddb, e, STAGE, _ids(), mode="apply")
        self.assertEqual(ddb.deletes, [])

    def test_dry_run_neither_backs_up_nor_deletes(self):
        ddb = FakeDdb({self.T: [self._f("F1", 0)]})
        r = rmd._process_ext_findings(ddb, self._ext(), STAGE, _ids(), mode="dry")
        self.assertEqual((r.found, r.deleted), (1, 0))
        self.assertEqual([c[0] for c in ddb.calls if c[0] in ("backup", "delete")], [])

    def test_fresh_backup_waits_for_available_and_times_out(self):
        ddb = MagicMock()
        ddb.create_backup.return_value = {"BackupDetails": {"BackupArn": "arn:b"}}
        ddb.describe_backup.side_effect = [
            {"BackupDescription": {"BackupDetails": {"BackupStatus": "CREATING"}}},
            {"BackupDescription": {"BackupDetails": {"BackupStatus": "AVAILABLE"}}}]
        with patch("time.sleep"):
            self.assertEqual(rmd._fresh_backup(ddb, self.T, timeout=60, poll=1), "arn:b")
        ddb.describe_backup.side_effect = None
        ddb.describe_backup.return_value = {
            "BackupDescription": {"BackupDetails": {"BackupStatus": "CREATING"}}}
        with patch("time.sleep"), self.assertRaises(SystemExit):
            rmd._fresh_backup(ddb, self.T, timeout=0, poll=1)


def _gz_lines(*recs, trailing=True):
    body = "\n".join(json.dumps(r) for r in recs) + ("\n" if trailing else "")
    return gzip.compress(body.encode(), mtime=0)


class FakeS3:
    def __init__(self, objects, versioned=True, bucket="dms-staging-export-us-west-2-123456789012"):
        self.bucket, self.versioned = bucket, versioned
        self.objects = {k: {"Body": b, "ETag": f'"e{n}"', "VersionId": f"v{n}"}
                        for n, (k, b) in enumerate(objects.items())}
        self.puts, self.n = [], 100

    def list_buckets(self):
        return {"Buckets": [{"Name": self.bucket}, {"Name": "other"}]}

    def get_bucket_versioning(self, *, Bucket):
        return {"Status": "Enabled"} if self.versioned else {}

    def list_objects_v2(self, *, Bucket, Prefix, ContinuationToken=None):
        return {"Contents": [{"Key": k} for k in sorted(self.objects) if k.startswith(Prefix)],
                "IsTruncated": False}

    def get_object(self, *, Bucket, Key):
        o = self.objects[Key]
        return {"Body": io.BytesIO(o["Body"]), "ETag": o["ETag"], "VersionId": o["VersionId"],
                "ContentType": "application/octet-stream", "ContentEncoding": "gzip"}

    def put_object(self, *, Bucket, Key, Body, IfMatch, ContentType, ContentEncoding=None):
        if IfMatch != self.objects[Key]["ETag"]:
            raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
        self.n += 1
        self.puts.append({"Key": Key, "IfMatch": IfMatch, "ContentEncoding": ContentEncoding,
                          "ContentType": ContentType})
        self.objects[Key] = {"Body": Body, "ETag": f'"e{self.n}"', "VersionId": f"v{self.n}"}
        return {"VersionId": f"v{self.n}"}


RO_PFX, FM_PFX = "dms-staging-repair-orders/", "dms-staging-fleet-membership/"


def _ro_rec(ro, i, kind="INSERT"):
    return {"_change_kind": kind, "_seq_no": "0" * 40, "ro_id": ro, "vehicle_vin": TEST_VINS[i]}


def _keep(ro):
    return {"_change_kind": "INSERT", "_seq_no": "0" * 40, "ro_id": ro,
            "vehicle_vin": "NONPARTNERVIN0001"}


class TestSplitPartnerLines(_IsolatedTestCase):
    def test_drops_only_partner_lines_and_keeps_the_rest_byte_for_byte(self):
        keep1, keep2 = json.dumps(_keep("A")), '{"weird":  "spacing", "vehicle_vin": "X"}'
        raw = "\n".join([keep1, json.dumps(_ro_rec("P", 0)), keep2, ""]).encode()
        new, removed, kept = rmd.split_partner_lines(gzip.compress(raw), set(TEST_VINS))
        self.assertEqual(gzip.decompress(new), (keep1 + "\n" + keep2 + "\n").encode())
        self.assertEqual(([r["ro_id"] for r in removed], kept), (["P"], 2))

    def test_all_partner_file_becomes_empty(self):
        new, removed, kept = rmd.split_partner_lines(
            _gz_lines(_ro_rec("P1", 0), _ro_rec("P2", 1)), set(TEST_VINS))
        self.assertEqual((gzip.decompress(new), len(removed), kept), (b"", 2, 0))

    def test_partner_vin_outside_the_vin_field_raises(self):
        rec = dict(_keep("A"), note=f"was {TEST_VINS[3]}")
        with self.assertRaises(rmd.PartnerMentionOutsideVinField):
            rmd.split_partner_lines(_gz_lines(rec), set(TEST_VINS))

    def test_plain_body_stays_plain(self):
        new, removed, _ = rmd.split_partner_lines(
            (json.dumps(_ro_rec("P", 0)) + "\n").encode(), set(TEST_VINS))
        self.assertEqual((new, len(removed)), (b"", 1))


class TestExtRaw(_IsolatedTestCase):
    def _baseline(self, ro_ids=("P1",), fm=()):
        b = _minimal_ext_baseline()
        b["dms_repair_orders"]["partner_ro_ids"] = list(ro_ids)
        b["dms_fleet_membership"]["partner_keys"] = [list(k) for k in fm]
        return b

    def test_export_bucket_must_be_unique_and_versioned(self):
        self.assertEqual(rmd._export_bucket(FakeS3({}), STAGE),
                         "dms-staging-export-us-west-2-123456789012")
        with self.assertRaises(SystemExit):
            rmd._export_bucket(FakeS3({}, versioned=False), STAGE)
        with self.assertRaises(SystemExit):
            rmd._export_bucket(FakeS3({}, bucket="unrelated"), STAGE)
        two = FakeS3({})
        two.list_buckets = lambda: {"Buckets": [{"Name": two.bucket}, {"Name": two.bucket + "-2"}]}
        with self.assertRaises(SystemExit):
            rmd._export_bucket(two, STAGE)

    def test_partner_record_landing_during_the_rewrite_stops(self):
        s3 = FakeS3({RO_PFX + "a.gz": _gz_lines(_ro_rec("P1", 0, "REMOVE"))})
        real_put = s3.put_object

        def _put(**kw):
            out = real_put(**kw)
            s3.objects[RO_PFX + "late.gz"] = {"Body": _gz_lines(_ro_rec("P9", 1)),
                                              "ETag": '"el"', "VersionId": "vl"}
            return out
        s3.put_object = _put
        with self.assertRaises(SystemExit) as ctx:
            rmd._process_ext_raw(s3, STAGE, _ids(), self._baseline(), timeout=0, poll=1)
        self.assertIn("partner records remain", str(ctx.exception.code))

    def test_rewrites_only_partner_files_after_tombstones_land(self):
        s3 = FakeS3({RO_PFX + "a.gz": _gz_lines(_keep("K1"), _ro_rec("P1", 0)),
                     RO_PFX + "b.gz": _gz_lines(_keep("K2")),
                     RO_PFX + "c.gz": _gz_lines(_ro_rec("P1", 0, "REMOVE")),
                     "dms-staging-warranty-claims/x.gz": _gz_lines(_keep("W"))})
        before_b = s3.objects[RO_PFX + "b.gz"]["Body"]
        with patch("time.sleep", side_effect=AssertionError("no wait needed")):
            r = rmd._process_ext_raw(s3, STAGE, _ids(), self._baseline(), timeout=60, poll=1)
        self.assertEqual(sorted(p["Key"] for p in s3.puts), [RO_PFX + "a.gz", RO_PFX + "c.gz"])
        self.assertTrue(all(p["IfMatch"].startswith('"e') and p["ContentEncoding"] == "gzip"
                            for p in s3.puts))
        self.assertEqual(s3.objects[RO_PFX + "b.gz"]["Body"], before_b)
        self.assertEqual(gzip.decompress(s3.objects[RO_PFX + "a.gz"]["Body"]),
                         (json.dumps(_keep("K1")) + "\n").encode())
        self.assertEqual(r.deleted, 2)
        cp = rmd._cp_load("ext_raw")
        self.assertEqual(cp["objects"][RO_PFX + "a.gz"]["old_version"], "v0")
        self.assertEqual(cp["stripped_remove_keys"][RO_PFX], ["P1"])

    def test_waits_for_missing_tombstones_then_times_out_without_rewriting(self):
        s3 = FakeS3({RO_PFX + "a.gz": _gz_lines(_ro_rec("P1", 0))})
        with patch("time.sleep", side_effect=AssertionError("must not wait past the deadline")), \
             self.assertRaises(SystemExit) as ctx:
            rmd._process_ext_raw(s3, STAGE, _ids(), self._baseline(), timeout=0, poll=1)
        self.assertIn("REMOVE records have not reached", str(ctx.exception.code))
        self.assertEqual(s3.puts, [])

    def test_polls_until_firehose_lands_the_tombstone(self):
        s3 = FakeS3({RO_PFX + "a.gz": _gz_lines(_ro_rec("P1", 0))})

        def _land(_):
            s3.objects[RO_PFX + "z.gz"] = {"Body": _gz_lines(_ro_rec("P1", 0, "REMOVE")),
                                           "ETag": '"ez"', "VersionId": "vz"}
        with patch("time.sleep", side_effect=_land) as sl:
            rmd._process_ext_raw(s3, STAGE, _ids(), self._baseline(), timeout=60, poll=3)
        sl.assert_called_once_with(3)
        self.assertEqual(sorted(p["Key"] for p in s3.puts), [RO_PFX + "a.gz", RO_PFX + "z.gz"])

    def test_polls_until_the_fleet_membership_tombstone_lands(self):
        """C1 (N-R2): the FM REMOVE is awaited like the repair-order ones."""
        s3 = FakeS3({FM_PFX + "a.gz": _gz_lines({"_change_kind": "INSERT", "_seq_no": "0" * 40,
                                                 "vehicle_vin": TEST_VINS[2], "fleet_id": rmd.FLEET_ID})})

        def _land(_):
            s3.objects[FM_PFX + "z.gz"] = {"Body": _gz_lines({
                "_change_kind": "REMOVE", "_seq_no": "1" * 40, "vehicle_vin": TEST_VINS[2],
                "fleet_id": rmd.FLEET_ID}), "ETag": '"ez"', "VersionId": "vz"}
        with patch("time.sleep", side_effect=_land) as sl:
            rmd._process_ext_raw(s3, STAGE, _ids(),
                                 self._baseline(ro_ids=(), fm=[(TEST_VINS[2], rmd.FLEET_ID)]),
                                 timeout=60, poll=3)
        sl.assert_called_once_with(3)
        self.assertEqual(sorted(p["Key"] for p in s3.puts), [FM_PFX + "a.gz", FM_PFX + "z.gz"])

    def test_crash_after_the_put_still_resumes(self):
        """W1: the stripped REMOVE keys are checkpointed before the PUT."""
        s3 = FakeS3({RO_PFX + "a.gz": _gz_lines(_keep("K1"), _ro_rec("P1", 0, "REMOVE"))})
        real_put = s3.put_object

        def _put_then_crash(**kw):
            real_put(**kw)
            raise ConnectionError("network dropped after the PUT")
        s3.put_object = _put_then_crash
        with self.assertRaises(ConnectionError):
            rmd._process_ext_raw(s3, STAGE, _ids(), self._baseline(), timeout=0, poll=1)
        self.assertEqual(rmd._cp_load("ext_raw")["stripped_remove_keys"][RO_PFX], ["P1"])
        s3.put_object = real_put
        with patch("time.sleep", side_effect=AssertionError("resume must not wait")):
            r = rmd._process_ext_raw(s3, STAGE, _ids(), self._baseline(), timeout=0, poll=1)
        self.assertEqual(r.deleted, 0)

    def test_content_type_is_preserved(self):
        s3 = FakeS3({RO_PFX + "a.gz": _gz_lines(_keep("K1"), _ro_rec("P1", 0, "REMOVE"))})
        rmd._rewrite_raw_object(s3, s3.bucket, RO_PFX + "a.gz", set(TEST_VINS))
        self.assertEqual(s3.puts[0]["ContentType"], "application/octet-stream")

    def test_resume_counts_tombstones_already_stripped(self):
        rmd._cp_save("ext_raw", {"stripped_remove_keys": {RO_PFX: ["P1"]}, "objects": {}})
        s3 = FakeS3({RO_PFX + "a.gz": _gz_lines(_keep("K1"))})
        with patch("time.sleep", side_effect=AssertionError("must not wait")):
            r = rmd._process_ext_raw(s3, STAGE, _ids(), self._baseline(), timeout=60, poll=1)
        self.assertEqual((r.deleted, s3.puts), (0, []))

    def test_fleet_membership_tombstones_are_keyed_by_vin_and_fleet(self):
        fm_rec = {"_change_kind": "REMOVE", "_seq_no": "1" * 40, "vehicle_vin": TEST_VINS[2],
                  "fleet_id": rmd.FLEET_ID}
        s3 = FakeS3({FM_PFX + "f.gz": _gz_lines(fm_rec)})
        r = rmd._process_ext_raw(s3, STAGE, _ids(),
                                 self._baseline(ro_ids=(), fm=[(TEST_VINS[2], rmd.FLEET_ID)]),
                                 timeout=0, poll=1)
        self.assertEqual(r.deleted, 1)

    def test_readback_mismatch_stops(self):
        s3 = FakeS3({RO_PFX + "a.gz": _gz_lines(_keep("K"), _ro_rec("P1", 0, "REMOVE"))})
        real_get = s3.get_object
        calls = {"n": 0}

        def _get(**kw):
            calls["n"] += 1
            out = real_get(**kw)
            if s3.puts:  # after the put, pretend the store returned something else
                out["Body"] = io.BytesIO(b"tampered")
            return out
        s3.get_object = _get
        with self.assertRaises(SystemExit) as ctx:
            rmd._rewrite_raw_object(s3, s3.bucket, RO_PFX + "a.gz", set(TEST_VINS))
        self.assertIn("did not read back", str(ctx.exception.code))

    def test_concurrent_change_is_not_overwritten(self):
        s3 = FakeS3({RO_PFX + "a.gz": _gz_lines(_ro_rec("P1", 0))})
        real_get = s3.get_object

        def _get(**kw):
            out = real_get(**kw)
            s3.objects[kw["Key"]]["ETag"] = '"changed"'  # someone wrote after our read
            return out
        s3.get_object = _get
        with self.assertRaises(ClientError):
            rmd._rewrite_raw_object(s3, s3.bucket, RO_PFX + "a.gz", set(TEST_VINS))


class FakeAthena:
    """Answers the three statement shapes the script sends and records every SQL."""

    def __init__(self, partner=3, total=10, snapshot="123", delete_effect=None):
        self.partner, self.total, self.snapshot = partner, total, snapshot
        self.sql, self.delete_effect, self._q = [], delete_effect, {}

    def start_query_execution(self, *, QueryString, WorkGroup):
        self.sql.append(QueryString)
        qid = f"q{len(self.sql)}"
        if QueryString.startswith("DELETE"):
            (self.delete_effect or self._default_delete)()
            self._q[qid] = []
        elif "$snapshots" in QueryString:
            self._q[qid] = [[self.snapshot]] if self.snapshot else []
        else:
            self._q[qid] = [[str(self.partner), str(self.total)]]
        return {"QueryExecutionId": qid}

    def get_work_group(self, *, WorkGroup):
        return {"WorkGroup": {"Name": WorkGroup, "State": "ENABLED"}}

    def _default_delete(self):
        self.total -= self.partner
        self.partner = 0

    def get_query_execution(self, *, QueryExecutionId):
        return {"QueryExecution": {"Status": {"State": "SUCCEEDED"}}}

    def get_query_results(self, *, QueryExecutionId, NextToken=None):
        rows = [["h"] * 2] + self._q[QueryExecutionId]
        return {"ResultSet": {"Rows": [{"Data": [{"VarCharValue": c} for c in r]} for r in rows]}}


class TestExtLake(_IsolatedTestCase):
    def test_delete_by_list_checked_before_and_after(self):
        ath = FakeAthena(partner=3, total=10)
        r = rmd._process_ext_lake(ath, STAGE, _ids())
        self.assertEqual((r.found, r.deleted), (3, 3))
        self.assertEqual(ath.sql[2], rmd._lake_delete_sql(STAGE, sorted(TEST_VINS)))
        self.assertTrue(ath.sql[2].startswith("DELETE FROM dms_staging.repair_orders WHERE "
                                              "vehicle_vin IN ("))
        self.assertEqual(rmd._cp_load("ext_lake")["pre_delete_snapshot_id"], "123")

    def test_snapshot_recorded_before_the_delete(self):
        seen = {}
        ath = FakeAthena(delete_effect=lambda: seen.setdefault("cp", rmd._cp_load("ext_lake")))
        with self.assertRaises(SystemExit):  # the delete_effect leaves partner rows
            rmd._process_ext_lake(ath, STAGE, _ids())
        self.assertEqual(seen["cp"]["pre_delete_snapshot_id"], "123")

    def test_delete_that_touches_other_rows_stops(self):
        ath = FakeAthena(partner=3, total=10)

        def _bad():
            ath.partner, ath.total = 0, 5  # removed 3 partner + 2 others
        ath.delete_effect = _bad
        with self.assertRaises(SystemExit) as ctx:
            rmd._process_ext_lake(ath, STAGE, _ids())
        self.assertIn("non-partner rows 7 → 5", str(ctx.exception.code))

    def test_empty_snapshot_id_stops_before_the_delete(self):
        ath = FakeAthena(partner=3, total=10, snapshot=None)
        with self.assertRaises(SystemExit) as ctx:
            rmd._process_ext_lake(ath, STAGE, _ids())
        self.assertIn("no rollback point", str(ctx.exception.code))
        self.assertFalse(any(q.startswith("DELETE") for q in ath.sql))

    def test_earliest_snapshot_is_kept_on_a_second_delete(self):
        rmd._cp_save("ext_lake", {"pre_delete_snapshot_id": "first", "partner": 3, "non_partner": 7})
        rmd._process_ext_lake(FakeAthena(partner=2, total=9, snapshot="second"), STAGE, _ids())
        self.assertEqual(rmd._cp_load("ext_lake")["pre_delete_snapshot_id"], "first")

    def test_non_partner_growth_during_the_step_is_accepted(self):
        ath = FakeAthena(partner=3, total=10)

        def _merge_meanwhile():
            ath.total = ath.total - ath.partner + 2  # partner rows gone, MERGE added 2
            ath.partner = 0
        ath.delete_effect = _merge_meanwhile
        self.assertEqual(rmd._process_ext_lake(ath, STAGE, _ids()).deleted, 3)

    def test_no_partner_rows_sends_no_delete(self):
        ath = FakeAthena(partner=0, total=10)
        r = rmd._process_ext_lake(ath, STAGE, _ids())
        self.assertEqual(r.deleted, 0)
        self.assertFalse(any(q.startswith("DELETE") for q in ath.sql))

    def test_athena_query_pages_and_fails_loudly(self):
        ath = MagicMock()
        ath.start_query_execution.return_value = {"QueryExecutionId": "q"}
        ath.get_query_execution.return_value = {"QueryExecution": {"Status": {"State": "SUCCEEDED"}}}
        ath.get_query_results.side_effect = [
            {"ResultSet": {"Rows": [{"Data": [{"VarCharValue": "h"}]},
                                    {"Data": [{"VarCharValue": "1"}]}]}, "NextToken": "t"},
            {"ResultSet": {"Rows": [{"Data": [{"VarCharValue": "2"}]}]}}]
        self.assertEqual(rmd._athena_query(ath, "SELECT 1", "wg"), [["1"], ["2"]])
        ath.get_query_execution.return_value = {
            "QueryExecution": {"Status": {"State": "FAILED", "StateChangeReason": "boom"}}}
        with self.assertRaises(RuntimeError):
            rmd._athena_query(ath, "SELECT 1", "wg")


class TestAthenaGuard(_IsolatedTestCase):
    def _client(self, allowed=None):
        ath = boto3.Session(region_name=rmd.LAKE_REGION).client("athena")
        rmd.install_athena_guard(ath, allowed_delete=allowed)
        return ath

    def test_select_reaches_the_service(self):
        ath = self._client()
        with Stubber(ath) as s:
            s.add_response("start_query_execution", {"QueryExecutionId": "q"})
            ath.start_query_execution(QueryString="SELECT 1", WorkGroup="wg")

    def test_delete_refused_unless_exactly_allowed(self):
        ok = rmd._lake_delete_sql(STAGE, sorted(TEST_VINS))
        for allowed in (None, ok):
            ath = self._client(allowed)
            with Stubber(ath) as s:
                s.add_response("start_query_execution", {"QueryExecutionId": "q"})
                with self.assertRaises(rmd.AthenaStatementRefused):
                    ath.start_query_execution(QueryString="DELETE FROM dms_staging.repair_orders",
                                              WorkGroup="wg")
        ath = self._client(ok)
        with Stubber(ath) as s:
            s.add_response("start_query_execution", {"QueryExecutionId": "q"})
            ath.start_query_execution(QueryString=ok, WorkGroup="wg")

    def test_other_athena_calls_refused(self):
        ath = self._client()
        with Stubber(ath) as s:
            s.add_response("delete_work_group", {})
            with self.assertRaises(rmd.AthenaStatementRefused):
                ath.delete_work_group(WorkGroup="wg")


class TestExtPreflight(_IsolatedTestCase):
    def _ext(self):
        e = _fake_ext()
        e.s3 = FakeS3({})
        e.athena.get_work_group.return_value = {"WorkGroup": {"State": "ENABLED"}}
        e.lam.list_event_source_mappings.return_value = {"EventSourceMappings": []}
        e.pipes.list_pipes.return_value = {"Pipes": []}
        return e

    def _ddb(self, skip=None, status="AVAILABLE"):
        return _with_backups(FakeDdb({}), skip=skip, status=status)

    def test_passes_with_all_backups_and_checks_exactly_the_13_tables(self):
        ddb = self._ddb()
        rmd._ext_preflight(ddb, self._ext(), STAGE, _ids())
        asked = sorted(c[1] for c in ddb.calls if c[0] == "list_backups")
        self.assertEqual(asked, sorted(BACKUP_TABLES))
        self.assertTrue(all(c[2] == "USER" for c in ddb.calls if c[0] == "list_backups"))

    def test_each_missing_backup_stops(self):
        for table in BACKUP_TABLES:
            with self.assertRaises(SystemExit, msg=table) as ctx:
                rmd._ext_preflight(self._ddb(skip=table), self._ext(), STAGE, _ids())
            self.assertIn(table, str(ctx.exception.code))

    def test_missing_or_unavailable_backup_stops(self):
        with self.assertRaises(SystemExit) as ctx:
            rmd._ext_preflight(self._ddb(skip=rmd._findings_table(STAGE)), self._ext(), STAGE, _ids())
        self.assertIn(rmd._findings_table(STAGE), str(ctx.exception.code))
        with self.assertRaises(SystemExit):
            rmd._ext_preflight(self._ddb(status="CREATING"), self._ext(), STAGE, _ids())

    def test_unfiltered_findings_consumer_stops(self):
        e = self._ext()
        e.lam.list_event_source_mappings.return_value = {"EventSourceMappings": [_esm(None)]}
        with self.assertRaises(SystemExit):
            rmd._ext_preflight(self._ddb(), e, STAGE, _ids())

    def test_follows_backup_pages(self):
        ddb = self._ddb(skip=rmd._ro_table(STAGE))
        real = ddb.list_backups

        def _pages(*, TableName, BackupType, ExclusiveStartBackupArn=None):
            if TableName != rmd._ro_table(STAGE):
                return real(TableName=TableName, BackupType=BackupType)
            if ExclusiveStartBackupArn is None:
                return {"BackupSummaries": [{"BackupName": "other", "BackupStatus": "AVAILABLE"}],
                        "LastEvaluatedBackupArn": "arn:1"}
            return {"BackupSummaries": [{"BackupName": "oem1-removal-ro", "BackupStatus": "AVAILABLE"}]}
        ddb.list_backups = _pages
        rmd._ext_preflight(ddb, self._ext(), STAGE, _ids())

    def test_disabled_workgroup_and_unversioned_bucket_stop(self):
        e = self._ext()
        e.athena.get_work_group.return_value = {"WorkGroup": {"State": "DISABLED"}}
        with self.assertRaises(SystemExit):
            rmd._ext_preflight(self._ddb(), e, STAGE, _ids())
        e = self._ext()
        e.s3 = FakeS3({}, versioned=False)
        with self.assertRaises(SystemExit):
            rmd._ext_preflight(self._ddb(), e, STAGE, _ids())


class TestExtDryRun(_IsolatedTestCase):
    def test_inventory_shape(self):
        ddb = FakeDdb({
            rmd._fm_table(STAGE): [{"vehicle_vin": _vin(0), "fleet_id": _s(rmd.FLEET_ID)},
                                   {"vehicle_vin": _s("NONPARTNERVIN0001"), "fleet_id": _s("f")}],
            rmd._ro_table(STAGE): [{"ro_id": _s("RO-P"), "vehicle_vin": _vin(1)},
                                   {"ro_id": _s("RO-N"), "vehicle_vin": _s("NONPARTNERVIN0001")}],
            rmd._rollup_table(STAGE): [{"dealer_id": _s("d")}],
            rmd._findings_table(STAGE): [{"finding_id": _s("F"), "vin": _vin(2)}]})
        e = _fake_ext()
        e.lam.list_event_source_mappings.return_value = {"EventSourceMappings": []}
        e.pipes.list_pipes.return_value = {"Pipes": []}
        e.athena = FakeAthena(partner=1, total=4)
        e.s3 = FakeS3({RO_PFX + "a.gz": _gz_lines(_keep("K"), _ro_rec("RO-P", 1)),
                       "glue-scripts/x.py": b"print('hi')\n"})
        _with_backups(ddb)
        with contextlib.redirect_stdout(io.StringIO()):
            out = rmd._ext_dry_run(ddb, e, STAGE, _ids())
        self.assertIn(("list_backups", rmd._ro_table(STAGE), "USER"), ddb.calls)  # W5
        self.assertEqual(out["dms_lake_repair_orders"]["snapshot_id"], "123")
        self.assertIn("glue-scripts/", out["dms_raw_files"]["prefixes"])  # whole bucket read
        self.assertEqual(out["dms_fleet_membership"]["partner_keys"], [[TEST_VINS[0], rmd.FLEET_ID]])
        self.assertEqual((out["dms_repair_orders"]["partner_ro_ids"],
                          out["dms_repair_orders"]["non_partner_ro_ids"]), (["RO-P"], ["RO-N"]))
        self.assertEqual(out["dms_lake_repair_orders"], {"partner": 1, "non_partner": 3,
                                                         "snapshot_id": "123"})
        self.assertEqual(out["cvx_findings"], {"partner": 1, "non_partner": 0})
        raw = out["dms_raw_files"]["prefixes"][RO_PFX]
        self.assertEqual((raw["partner_records"], raw["non_partner_records"]), (1, 1))
        self.assertNotIn("partner_objects", raw)
        self.assertEqual(set(out), {"refused", *EXT_SECTIONS})
        self.assertEqual(ddb.deletes, [])
        self.assertFalse(any(q.startswith("DELETE") for q in e.athena.sql))
        self.assertEqual(e.s3.puts, [])


class TestExtApplyOrder(_IsolatedTestCase):
    def test_runs_in_order_and_stops_on_refusal(self):
        log = []

        def rec(name, refused=0):
            def _f(*a, **k):
                log.append(name)
                return rmd.TableResult(name, "t", 1, 1, refused, 0)
            return _f
        with patch.object(rmd, "_process_ext_fm", side_effect=rec("fm")), \
             patch.object(rmd, "_process_ext_ro", side_effect=rec("ro", refused=1)), \
             patch.object(rmd, "_process_ext_lake", side_effect=rec("lake")), \
             patch.object(rmd, "_process_ext_raw", side_effect=rec("raw")), \
             patch.object(rmd, "_process_ext_findings", side_effect=rec("cvx")):
            with self.assertRaises(SystemExit):
                rmd._ext_apply(None, _fake_ext(), STAGE, _ids(), {}, 1, 1, 1)
        self.assertEqual(log, ["fm", "ro"])

    def test_full_order(self):
        log = []
        with patch.object(rmd, "_process_ext_fm", side_effect=lambda *a, **k: log.append("fm") or rmd.TableResult("a", "t", 0, 0, 0, 0)), \
             patch.object(rmd, "_process_ext_ro", side_effect=lambda *a, **k: log.append("ro") or rmd.TableResult("a", "t", 0, 0, 0, 0)), \
             patch.object(rmd, "_process_ext_lake", side_effect=lambda *a, **k: log.append("lake") or rmd.TableResult("a", "t", 0, 0, 0, 0)), \
             patch.object(rmd, "_process_ext_raw", side_effect=lambda *a, **k: log.append("raw") or rmd.TableResult("a", "t", 0, 0, 0, 0)), \
             patch.object(rmd, "_process_ext_findings", side_effect=lambda *a, **k: log.append("cvx") or rmd.TableResult("a", "t", 0, 0, 0, 0)):
            rmd._ext_apply(None, _fake_ext(), STAGE, _ids(), {}, 1, 1, 1)
        self.assertEqual(log, ["fm", "ro", "raw", "lake", "cvx"])  # W2: raw before lake


class TestExtVerify(_IsolatedTestCase):
    """_ext_verify against fakes where every surface is clean, then one broken at a time."""

    def _setup(self, cvx_age=700, extra=None, base_prefixes=None):
        extra = extra or {}
        ddb = FakeDdb({rmd._fm_table(STAGE): extra.get("fm", []),
                       rmd._ro_table(STAGE): extra.get("ro", [{"ro_id": _s("RO-N1"),
                                                               "vehicle_vin": _s("NONPARTNERVIN0001")}]),
                       rmd._rollup_table(STAGE): extra.get("rollups", []),
                       rmd._findings_table(STAGE): extra.get("cvx", [])})
        e = _fake_ext()
        e.s3 = FakeS3(extra.get("raw", {RO_PFX + "a.gz": _gz_lines(_keep("K1"))}))
        e.athena = FakeAthena(partner=extra.get("lake_partner", 0), total=extra.get("lake_total", 5))
        if cvx_age is not None:
            rmd._cp_save("ext_cvx", {"deleted_at": time.time() - cvx_age})
        base = _minimal_ext_baseline()
        base["dms_raw_files"]["prefixes"] = base_prefixes or {RO_PFX: {"non_partner_records": 1}}
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            fails = rmd._ext_verify(ddb, e, STAGE, _ids(), base)
        return fails, out.getvalue()

    def test_clean_passes(self):
        self.assertEqual(self._setup()[0], [])

    def test_cvx_checked_too_early_fails(self):
        self.assertEqual(self._setup(cvx_age=60)[0], ["cvx_findings"])
        self.assertEqual(self._setup(cvx_age=None)[0], ["cvx_findings"])

    def test_each_surface_flags_its_own_residue(self):
        cases = {
            "dms_fleet_membership": {"fm": [{"vehicle_vin": _vin(0), "fleet_id": _s("x")}]},
            "dms_repair_orders": {"ro": [{"ro_id": _s("RO-N1"), "vehicle_vin": _s("NONPARTNERVIN0001")},
                                         {"ro_id": _s("RO-P"), "vehicle_vin": _vin(1)}]},
            "dms_ro_rollups": {"rollups": [{"dealer_id": _s("d"), "note": _vin(2)}]},
            "dms_lake_repair_orders": {"lake_partner": 1},
            "dms_raw_files": {"raw": {RO_PFX + "a.gz": _gz_lines(_keep("K1"), _ro_rec("P", 0)),
                                      "dms-staging-telematics-events/t.gz": _gz_lines(_keep("T"))}},
            "cvx_findings": {"cvx": [{"finding_id": _s("F"), "vin": _vin(0)}]},
        }
        cases_other = {
            "dms_raw_files": {"raw": {RO_PFX + "a.gz": _gz_lines(_keep("K1")),
                                      "dms-staging-telematics-events/t.gz": _gz_lines(_ro_rec("P", 3))}},
        }
        for surface, extra in cases_other.items():
            self.assertEqual(self._setup(extra=extra)[0], [surface], "partner record in another prefix")
        for surface, extra in cases.items():
            self.assertEqual(self._setup(extra=extra)[0], [surface], surface)

    def test_residue_only_a_scan_can_see_fails(self):
        """C1 (N-V1, N-V3, N-V5): the index lookups return nothing; the scans must still fail."""
        cases = {
            "dms_fleet_membership": ({"fm": [{"vehicle_vin": _s("NONPARTNERVIN0002"),
                                              "fleet_id": _s("f"), "note": _vin(4)}]}, "_find_fm"),
            "dms_repair_orders": ({"ro": [{"ro_id": _s("RO-N1"), "vehicle_vin": _s("NONPARTNERVIN0001")},
                                          {"ro_id": _s("RO-H"), "vehicle_vin": _vin(5)}]}, "_find_ro"),
            "cvx_findings": ({"cvx": [{"finding_id": _s("F"), "owner_id": _s("o"),
                                       "evidence": {"S": f"vehicle {TEST_VINS[6]}"}}]}, "_find_findings"),
        }
        for surface, (extra, finder) in cases.items():
            with patch.object(rmd, finder, return_value=[]):
                self.assertEqual(self._setup(extra=extra)[0], [surface], surface)

    def test_lost_non_partner_ro_fails(self):
        fails, out = self._setup(extra={"ro": []})
        self.assertEqual(fails, ["dms_repair_orders"])
        self.assertIn("non-partner ROs missing 1", out)

    def test_lake_losing_non_partner_rows_fails(self):
        fails, out = self._setup(extra={"lake_total": 3})
        self.assertEqual(fails, ["dms_lake_repair_orders"])

    def test_shrinking_prefix_this_script_never_touches_does_not_fail(self):
        """Review cycle 5 W1: glue-scripts/ getting shorter is not a lost record."""
        e_raw = {RO_PFX + "a.gz": _gz_lines(_keep("K1")), "glue-scripts/m.py": b"one\n"}
        fails, _ = self._setup(extra={"raw": e_raw}, base_prefixes={
            RO_PFX: {"non_partner_records": 1}, "glue-scripts/": {"non_partner_records": 255}})
        self.assertEqual(fails, [])

    def test_shrunk_raw_prefix_fails(self):
        fails, _ = self._setup(extra={"raw": {RO_PFX + "a.gz": _gz_lines()}})
        self.assertEqual(fails, ["dms_raw_files"])


class TestIntegrityGateExternal(_IsolatedTestCase):
    def setUp(self):
        self.ids = _full_ids()
        self.marker = _write_baseline_set(self.ids)

    def _fails_with(self, msg, marker=None):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
            rmd._check_baseline_integrity(marker or self.marker, self.ids)
        self.assertIn(msg, err.getvalue())

    def test_missing_external_baseline(self):
        os.remove(rmd.EXT_BASELINE_PATH)
        self._fails_with("external baseline missing")

    def test_missing_external_hash(self):
        m = dict(self.marker)
        del m["external_sha256"]
        self._fails_with("marker has no external_sha256", marker=m)

    def test_modified_external_baseline(self):
        with open(rmd.EXT_BASELINE_PATH, "a") as f:
            f.write(" ")
        self._fails_with("external baseline modified")

    def test_external_section_missing(self):
        ext = _minimal_ext_baseline()
        del ext["dms_raw_files"]
        m = _write_baseline_set(self.ids, ext=ext)
        self._fails_with("external baseline has no section for ['dms_raw_files']", marker=m)


class TestExternalBaselineShape(_IsolatedTestCase):
    def _fails_with(self, msg, mutate):
        ids = _full_ids()
        ext = _minimal_ext_baseline()
        mutate(ext)
        marker = _write_baseline_set(ids, ext=ext)
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
            rmd._check_baseline_integrity(marker, ids)
        self.assertIn(msg, err.getvalue())

    def test_recorded_refusal_stops(self):
        self._fails_with("external dry run recorded refusals", lambda e: e.update(refused=1))

    def test_non_integer_count_stops(self):
        self._fails_with("cvx_findings.partner is not an integer",
                         lambda e: e["cvx_findings"].update(partner="49"))

    def test_ro_id_list_shorter_than_count_stops(self):
        self._fails_with("partner_ro_ids does not match",
                         lambda e: e["dms_repair_orders"].update(partner_ro_ids=[]))

    def test_non_partner_ro_list_mismatch_stops(self):
        self._fails_with("non_partner_ro_ids does not match",
                         lambda e: e["dms_repair_orders"].update(non_partner=2))

    def test_fleet_keys_mismatch_stops(self):
        self._fails_with("partner_keys does not match",
                         lambda e: e["dms_fleet_membership"].update(partner_keys=[]))

    def test_missing_snapshot_stops(self):
        self._fails_with("has no snapshot_id",
                         lambda e: e["dms_lake_repair_orders"].pop("snapshot_id"))

    def test_missing_repair_orders_prefix_stops(self):
        self._fails_with("no inventory for dms-staging-repair-orders/",
                         lambda e: e["dms_raw_files"]["prefixes"].pop("dms-staging-repair-orders/"))

    def test_missing_refused_key_stops(self):
        self._fails_with("external dry run recorded refusals", lambda e: e.pop("refused"))

    def test_missing_raw_prefix_stops(self):
        self._fails_with("no inventory for dms-staging-fleet-membership/",
                         lambda e: e["dms_raw_files"]["prefixes"].pop("dms-staging-fleet-membership/"))


class TestMainExternalClients(_IsolatedTestCase):
    ARGV = ["script", "--stage", "staging", "--expected-account", "123456789012"]

    def test_dry_run_external_clients_are_guarded_and_lake_is_us_east_1(self):
        seen = {}
        with patch("sys.argv", self.ARGV), patch.object(rmd, "_guard_env"), \
             patch.object(rmd, "cmd_dry_run", side_effect=lambda ddb, *a, **k: seen.update(k)):
            rmd.main()
        ext = seen["ext"]
        self.assertEqual(ext.athena.meta.region_name, "us-east-1")
        for client, op, call in ((ext.s3, "delete_object", lambda c: c.delete_object(Bucket="b", Key="k")),
                                 (ext.lam, "delete_event_source_mapping",
                                  lambda c: c.delete_event_source_mapping(UUID="00000000-0000-0000-0000-000000000000")),
                                 (ext.pipes, "delete_pipe", lambda c: c.delete_pipe(Name="p"))):
            with Stubber(client) as s:
                s.add_response(op, {})  # queued, so only the guard can stop the call
                with self.assertRaises(readonly_guard.ReadOnlyViolation):
                    call(client)

    def test_apply_receives_external_clients_and_timeouts(self):
        seen = {}
        with patch("sys.argv", self.ARGV + ["--apply", "--fm-timeout", "11", "--raw-timeout", "22"]), \
             patch.object(rmd, "_guard_env"), \
             patch.object(rmd, "cmd_apply", side_effect=lambda ddb, *a, **k: seen.update(k)):
            rmd.main()
        self.assertEqual((seen["fm_timeout"], seen["raw_timeout"]), (11, 22))
        self.assertIsInstance(seen["ext"], rmd.ExtClients)


# ─── W2: attribute-disagrees-with-key check ─────────────────────────────────
class TestFleetEnrollmentAttributeKeyAgreement(_IsolatedTestCase):
    def test_pk_fleet_disagrees_with_fleetid_attr_is_refused(self):
        """W2: row where fleetId attribute != PK-derived fleet_id must be refused."""
        ids = _make_ids(vehicle_ids=["VIN001"])
        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")
        table = rmd._st(STAGE, "fleet-enrollment")
        good_pk = f"FLEET#{rmd.FLEET_ID}"

        with Stubber(ddb) as s:
            s.add_response(
                "query",
                _query_resp([{
                    "PK": {"S": good_pk},  # PK says partner fleet
                    "SK": {"S": "VEHICLE#VIN001"},
                    "vehicleId": {"S": "VIN001"},
                    "fleetId": {"S": "wrong-fleet"},  # attribute disagrees!
                }]),
                expected_params={
                    "TableName": table,
                    "KeyConditionExpression": "#pk = :pk",
                    "ExpressionAttributeValues": {":pk": {"S": good_pk}},
                    "ExpressionAttributeNames": {"#pk": "PK", "#sk": "SK"},
                    "ProjectionExpression": "#pk,#sk,vehicleId,fleetId",
                },
            )
            s.add_response("query", _query_resp([]),
                           expected_params={
                               "TableName": table, "IndexName": "vehicleId-index",
                               "KeyConditionExpression": "vehicleId = :vid",
                               "ExpressionAttributeValues": {":vid": {"S": "VIN001"}},
                               "ExpressionAttributeNames": {"#pk": "PK", "#sk": "SK"},
                               "ProjectionExpression": "#pk,#sk,vehicleId,fleetId",
                           })
            s.add_response("scan", _count_resp(1), {"TableName": table, "Select": "COUNT"})
            result = rmd._process_fleet_enrollment(ddb, STAGE, ids, mode="apply")
            s.assert_no_pending_responses()
        self.assertEqual(result.refused, 1)
        self.assertEqual(result.deleted, 0)




if __name__ == "__main__":
    unittest.main()
