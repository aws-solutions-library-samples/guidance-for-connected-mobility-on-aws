"""Unit tests for live_verify_fi_ground_book.py.

Spec: .kiro/specs/2026-11-02-fi-ground-book-return (AVX repo) Group 5 task 5.1.

WHAT IS TESTED
--------------
  guard_installed_before_client
      install_process_guard() is called before any boto3.resource/client exists.
      Mutant M1: move the guard call AFTER boto3.resource() → this test fails.

  no_real_aws_calls
      The script never calls boto3.resource/client at all when LIVE_TESTS is not set.

  skip_without_live_tests
      main() returns 2 when LIVE_TESTS env var is absent or not "1".

  pre parts:
      pre_finds_car_from_demo_fleets
          No --vehicle-id; finds a car via the open-groundings GSI and writes manifest.
      pre_finds_car_by_vehicle_id
          --vehicle-id supplied; queries pk=vehicleId directly.
      pre_no_grounding_found
          No eligible grounding → run_pre returns False and manifest unchanged.
      pre_no_booking_finding
          Grounding found but no book_fleet_service finding on by_vin → run_pre False.
      pre_no_booking_action
          Booking finding found but action missing → run_pre False.

  booked parts:
      booked_all_pass
          Grounding open, booking in_progress with target_ref, DMS RO correct.
      booked_grounding_closed
          Grounding row has returnedAt → booked fails "grounding_open".
      booked_status_not_in_progress
          Booking action status is "cancelled" → booked fails "booking_status".
          Mutant M3: change `bk_status == "in_progress"` to True → this test fails.
      booked_no_target_ref
          Booking action has no target_ref → booked fails "booking_has_target_ref".
      booked_dms_ro_missing
          No DMS RO for the target_ref → booked fails "dms_ro_exists".
      booked_wrong_avx_action_id
          DMS RO avx_action_id doesn't match → "ro_avx_action_id" FAIL.
      booked_no_need_id_line
          DMS RO has lines but none has need_id → "ro_need_id_line" FAIL.
      booked_missing_manifest
          Manifest empty → "booked.manifest" FAIL.

  advance parts:
      advance_skip_not_ready
          RO status "InProgress" → returns 2 (SKIP).
      advance_pass_ready
          RO status "Ready" → returns 0.
      advance_missing_manifest
          No ro_id in manifest → returns 1.

  repaired parts:
      repaired_all_pass
          Health view has repairRef=ro_id, repairedOn>=lastSeen for all codes.
      repaired_code_not_in_cache
          Code missing from health view → FAIL.
      repaired_wrong_repair_ref
          repairRef different → FAIL.
      repaired_repaired_before_last_seen
          repairedOn < lastSeen → FAIL.
      repaired_no_view
          S3 returns error → FAIL.

  returned parts:
      returned_all_pass
          Row closed by simulated-fleet-operator with evidence naming ro_id.
      returned_not_closed
          returnedAt absent → FAIL.
      returned_wrong_sub
          returnedBySub is a person's sub → FAIL.
      returned_evidence_missing_ro
          returnEvidence.codes has wrong repairRef → FAIL.

  negative_control parts:
      negative_control_unrepaired
          Car found with unrepaired code → fault_not_repaired → PASS.
      negative_control_no_candidate
          No other car found → FAIL.
      negative_control_all_repaired
          Health view shows all codes repaired → FAIL (no unrepaired code to test).

  manifest parts:
      manifest_resumes_booked
          booked works with manifest populated from a prior pre run.

  pure helper tests:
      decision_id_stable
          _decision_id reproduces fi_action_queue.decision_id output.
      dms_correlation_id_strips_prefix
          _dms_correlation_id returns bare UUID.
      vin_shard_range
          health_refresh.vin_shard returns 0..15.
      fault_repair_blockers_pass
          All codes repaired → (None, []).  Uses real health_source.fault_repair_blockers.
      fault_repair_blockers_unrepaired
          One code missing repairRef → ("fault_not_repaired", [code]).
      fault_repair_blockers_stale_cache
          computed_at too old → "health_cache_unavailable".

Mutant catching summary:
  M1  guard_installed_before_client catches: guard installed after boto3.resource.
  M2  booked_write_call_rejected catches: a write (update_item) added to run_booked.
  M3  booked_status_not_in_progress catches: status check always True.

All DynamoDB and S3 calls are serviced by inline fakes (MagicMock or plain dicts).
No real AWS calls; credentials are dummy (AWS_ENDPOINT_URL=http://127.0.0.1:1).

Run from deployment/:
    .venv/bin/python -m pytest scripts/test_live_verify_fi_ground_book.py -q
"""
from __future__ import annotations

import datetime
import hashlib
import importlib.util
import json
import os
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

_HERE = Path(__file__).parent
_SCRIPT = _HERE / "live_verify_fi_ground_book.py"

# ─── FI module imports (repo root on sys.path) ─────────────────────────────────
# Same path manipulation as measure_sim_operator_dry_run.py.  health_source and
# lifecycle_cache do no I/O at import time; boto3 is patched globally below.
sys.path.insert(0, str(_HERE.parents[1]))
from services.fleet_intelligence import health_source     # noqa: E402
from services.fleet_intelligence import lifecycle_cache   # noqa: E402
from services.fleet_intelligence import health_refresh    # noqa: E402

# ─── import module under test ─────────────────────────────────────────────────

_spec = importlib.util.spec_from_file_location("live_verify_fi_ground_book", str(_SCRIPT))
assert _spec is not None, f"{_SCRIPT} not found"
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)  # type: ignore[union-attr]

# ─── constants ────────────────────────────────────────────────────────────────

_STAGE = "staging"
_REGION = "us-west-2"
_VID = "vehicle-001"
_VIN = "TEST1234567890001"
_FLEET = "demo-lastmile-delivery"
_GND_FID = "FND-GND-0001"
_BK_FID = "FND-BKG-0001"
_GND_AID = "AVX-ACT-" + "a" * 8 + "-" + "b" * 4 + "-" + "c" * 4 + "-" + "d" * 4 + "-" + "e" * 12
_BK_AID = _mod._decision_id(_BK_FID)
_RO_ID = "RO-001-test"
_FAULT_CODES = ["P0AA6", "C1234"]

# ─── Global patch: prevent any real boto3 calls ───────────────────────────────

def _raise_real(*a, **kw):
    raise AssertionError(
        "boto3.resource/client called without a test injection; "
        "unit tests must never make real AWS calls."
    )


_boto3_resource_patcher = patch("boto3.resource", side_effect=_raise_real)
_boto3_client_patcher = patch("boto3.client", side_effect=_raise_real)
_PATCHERS = (_boto3_resource_patcher, _boto3_client_patcher)


def setUpModule():  # noqa: N802
    for p in _PATCHERS:
        p.start()


def tearDownModule():  # noqa: N802
    for p in _PATCHERS:
        p.stop()


# ─── test helpers ─────────────────────────────────────────────────────────────

_SIM_SUB = _mod._SIM_SUB
_SIM_KIND = _mod._SIM_KIND


def _grounding_row(*, returned: bool = False, sub: str = _SIM_SUB, kind: str = _SIM_KIND,
                   ro_id: str = _RO_ID, action_id: str = _GND_AID) -> dict:
    row = {
        "vehicleId": _VID, "vin": _VIN, "fleetId": _FLEET,
        "openFleetId": _FLEET, "actionId": action_id,
        "findingId": _GND_FID, "approverSub": "operator-sub-001",
        "reason": "fault", "faultCodes": _FAULT_CODES,
        "groundedAt": "2026-11-05T10:00:00Z",
    }
    if returned:
        row["returnedAt"] = "2026-11-07T06:00:00Z"
        row["returnedBySub"] = sub
        row["returnedByKind"] = kind
        row["returnEvidence"] = {
            "codes": {
                "P0AA6": {"repairRef": ro_id, "repairedOn": "2026-11-06", "lastSeen": "2026-11-02"},
                "C1234": {"repairRef": ro_id, "repairedOn": "2026-11-06", "lastSeen": "2026-11-02"},
            },
            "dataAsOf": "2026-11-06",
        }
    return row


def _booking_action(*, status: str = "in_progress", target_ref: str | None = _RO_ID) -> dict:
    row = {
        "action_id": _BK_AID, "finding_id": _BK_FID,
        "action_kind": "book_fleet_service", "target_system": "dms",
        "status": status,
    }
    if target_ref is not None:
        row["target_ref"] = target_ref
    return row


def _booking_finding() -> dict:
    return {
        "finding_id": _BK_FID, "vin": _VIN, "agent_id": _mod._FH_AGENT,
        "recommended_action": {
            "action_kind": "book_fleet_service",
            "parameters": {"needs": [{"need_id": f"fault:{c}"} for c in _FAULT_CODES]},
        },
    }


def _dms_ro(*, avx_action_id: str | None = None, status: str = "InProgress",
             need_id: str = "fault:P0AA6") -> dict:
    corr = _mod._dms_correlation_id(_BK_AID)
    ro = {
        "ro_id": _RO_ID, "status": status,
        "avx_action_id": avx_action_id if avx_action_id is not None else corr,
        "customer_type": "fleet",
        "lines": [{"need_id": need_id, "labor_op": "LAB-HVISO-01"}],
    }
    return ro


def _fresh_health_view(*, vin: str = _VIN, repaired: bool = True,
                       ro_id: str = _RO_ID, codes: list | None = None) -> dict:
    codes = codes or _FAULT_CODES
    computed = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=1)
    items = []
    for code in codes:
        item = {
            "vin": vin, "code": code, "status": "cleared" if repaired else "open",
            "lastSeen": "2026-11-02",
            "dataAsOf": computed.date().isoformat(),
        }
        if repaired:
            item["repairRef"] = ro_id
            item["repairedOn"] = "2026-11-06"
        items.append(item)
    return {"computed_at": computed.isoformat().replace("+00:00", "Z"), "items": items}


def _make_ddb_stub(
    *,
    grounding_row: dict | None = None,
    open_index_rows: list[dict] | None = None,
    booking_finding: dict | None = None,
    booking_action: dict | None = None,
    dms_ro: dict | None = None,
) -> MagicMock:
    """DynamoDB resource stub with Table() method."""
    ddb = MagicMock()

    def _table(name: str) -> MagicMock:
        t = MagicMock()

        def _query(**kw):
            idx = kw.get("IndexName")
            kce = str(kw.get("KeyConditionExpression") or "")
            if idx == _mod._OPEN_INDEX:
                rows = open_index_rows or (
                    [grounding_row] if grounding_row and not grounding_row.get("returnedAt")
                    else []
                )
                return {"Items": rows}
            if idx == _mod._BY_VIN_INDEX:
                return {"Items": [booking_finding] if booking_finding else []}
            # base table pk query
            rows = [grounding_row] if grounding_row else []
            return {"Items": rows}

        def _get_item(Key: dict | None = None, **_kw) -> dict:
            if Key is None:
                return {}
            if "action_id" in Key:
                return {"Item": booking_action} if booking_action else {}
            if "ro_id" in Key:
                return {"Item": dms_ro} if dms_ro else {}
            if "vehicleId" in Key and "actionId" in Key:
                # Base-table GetItem for returned check
                return {"Item": grounding_row} if grounding_row else {}
            return {}

        t.query.side_effect = _query
        t.get_item.side_effect = _get_item
        return t

    ddb.Table.side_effect = _table
    return ddb


def _make_manifest_file(*, data: dict | None = None) -> str:
    """Write a temp manifest and return its path."""
    fd, path = tempfile.mkstemp(suffix=".json")
    with os.fdopen(fd, "w") as f:
        json.dump(data or {}, f)
    return path


# ─── guard / smoke tests ──────────────────────────────────────────────────────

class TestGuardInstalledBeforeClient(unittest.TestCase):
    """install_process_guard() must be called before any boto3 resource/client.

    Mutant M1: moving the guard call after boto3.resource() fails this test.
    """

    def test_guard_installed_before_client_in_main(self):
        """main() imports readonly_guard before constructing any boto3 client.

        This is a simpler structural check: in the main() source code, the
        install_process_guard call appears before the first boto3. call.
        """
        import inspect  # noqa: PLC0415
        source = inspect.getsource(_mod.main)
        guard_pos = source.find("install_process_guard()")
        boto3_pos = source.find("boto3.")
        self.assertNotEqual(guard_pos, -1, "install_process_guard() not found in main()")
        self.assertNotEqual(boto3_pos, -1, "boto3. not found in main()")
        self.assertLess(
            guard_pos, boto3_pos,
            f"install_process_guard() at offset {guard_pos} is AFTER "
            f"first boto3. at offset {boto3_pos} — M1 mutation would ship"
        )


class TestSkipWithoutLiveTests(unittest.TestCase):
    def test_exits_2_when_no_live_tests(self):
        env = {k: v for k, v in os.environ.items() if k != "LIVE_TESTS"}
        with patch.dict(os.environ, env, clear=True):
            rc = _mod.main(["--part", "pre", "--manifest", "/tmp/x.json"])
        self.assertEqual(rc, 2)

    def test_exits_2_when_live_tests_not_1(self):
        with patch.dict(os.environ, {"LIVE_TESTS": "yes"}):
            rc = _mod.main(["--part", "pre", "--manifest", "/tmp/x.json"])
        self.assertEqual(rc, 2)


# ─── write-call mutant test ───────────────────────────────────────────────────

class TestNoWriteCallInAnyPart(unittest.TestCase):
    """No part may call a mutating method on a DynamoDB table.

    Mutant M2: adding update_item/put_item/delete_item to any part catches here.
    """

    def test_run_booked_makes_no_writes(self):
        """run_booked never calls update_item, put_item, or delete_item.

        Mutant M2: adding a write call (e.g. update_item) to run_booked is caught here.
        """
        written: list[str] = []

        # Build a table stub that records any write call.
        def _make_spy_table(inner_t: MagicMock) -> MagicMock:
            spy = MagicMock(wraps=inner_t)
            for method in ("update_item", "put_item", "delete_item"):
                def _interceptor(*a, _m=method, **kw):
                    written.append(_m)
                    return {}
                getattr(spy, method).side_effect = _interceptor
            return spy

        # Build the real stub tables once, then wrap them.
        real_stub = _make_ddb_stub(
            grounding_row=_grounding_row(),
            booking_action=_booking_action(),
            dms_ro=_dms_ro(status="InProgress"),
        )
        # Re-bind ddb.Table to produce spy-wrapped versions of real_stub tables.
        real_side = real_stub.Table.side_effect
        wrapped_ddb = MagicMock()
        wrapped_ddb.Table.side_effect = lambda name: _make_spy_table(real_side(name))

        mf = _make_manifest_file(data={
            "vehicle_id": _VID, "vin": _VIN, "fleet_id": _FLEET,
            "grounding_action_id": _GND_AID, "grounding_finding_id": _GND_FID,
            "booking_finding_id": _BK_FID, "booking_action_id": _BK_AID,
            "fault_codes": _FAULT_CODES,
        })
        try:
            res = _mod.Results()
            _mod.run_booked(_STAGE, wrapped_ddb, res, mf)
        finally:
            os.unlink(mf)

        self.assertEqual(written, [],
                         f"run_booked made write calls: {written}  (M2 mutation active?)")


# ─── pre part ─────────────────────────────────────────────────────────────────

class TestPrePart(unittest.TestCase):
    def _run(self, vehicle_id=None, ddb=None, **extra_manifest):
        if ddb is None:
            ddb = _make_ddb_stub(
                grounding_row=_grounding_row(),
                booking_finding=_booking_finding(),
                booking_action=_booking_action(),
            )
        mf = _make_manifest_file()
        res = _mod.Results()
        ok = _mod.run_pre(vehicle_id, _STAGE, ddb, res, mf)
        manifest = json.loads(open(mf).read())
        os.unlink(mf)
        return ok, res, manifest

    def test_finds_car_from_demo_fleets(self):
        ok, res, manifest = self._run(vehicle_id=None)
        self.assertTrue(ok)
        self.assertEqual(manifest["vehicle_id"], _VID)
        self.assertEqual(manifest["vin"], _VIN)
        self.assertEqual(manifest["booking_action_id"], _BK_AID)
        self.assertIn("grounding_action_id", manifest)

    def test_finds_car_by_vehicle_id(self):
        ok, res, manifest = self._run(vehicle_id=_VID)
        self.assertTrue(ok)
        self.assertEqual(manifest["vehicle_id"], _VID)

    def test_no_grounding_found(self):
        ddb = _make_ddb_stub(grounding_row=None)
        ok, res, _ = self._run(vehicle_id=_VID, ddb=ddb)
        self.assertFalse(ok)
        fails = [r for r in res.rows if r[1] == "FAIL" and "grounding" in r[0]]
        self.assertTrue(fails, "expected a FAIL row for grounding_found")

    def test_no_booking_finding(self):
        ddb = _make_ddb_stub(
            grounding_row=_grounding_row(),
            booking_finding=None,
            booking_action=_booking_action(),
        )
        ok, res, _ = self._run(vehicle_id=_VID, ddb=ddb)
        self.assertFalse(ok)
        fails = [r for r in res.rows if r[1] == "FAIL"]
        self.assertTrue(any("booking_finding" in r[0] for r in fails))

    def test_no_booking_action(self):
        ddb = _make_ddb_stub(
            grounding_row=_grounding_row(),
            booking_finding=_booking_finding(),
            booking_action=None,
        )
        ok, res, _ = self._run(vehicle_id=_VID, ddb=ddb)
        self.assertFalse(ok)
        fails = [r for r in res.rows if r[1] == "FAIL"]
        self.assertTrue(any("booking_action" in r[0] for r in fails))


# ─── booked part ──────────────────────────────────────────────────────────────

class TestBookedPart(unittest.TestCase):
    def _manifest(self, **overrides) -> dict:
        base = {
            "vehicle_id": _VID, "vin": _VIN, "fleet_id": _FLEET,
            "grounding_action_id": _GND_AID, "grounding_finding_id": _GND_FID,
            "booking_finding_id": _BK_FID, "booking_action_id": _BK_AID,
            "fault_codes": _FAULT_CODES,
        }
        base.update(overrides)
        return base

    def _run(self, ddb, manifest_data=None):
        mf = _make_manifest_file(data=manifest_data if manifest_data is not None else self._manifest())
        res = _mod.Results()
        ok = _mod.run_booked(_STAGE, ddb, res, mf)
        os.unlink(mf)
        return ok, res

    def test_all_pass(self):
        ddb = _make_ddb_stub(
            grounding_row=_grounding_row(),
            booking_action=_booking_action(),
            dms_ro=_dms_ro(status="InProgress"),
        )
        ok, res = self._run(ddb)
        self.assertTrue(ok)
        fails = [r for r in res.rows if r[1] == "FAIL"]
        self.assertEqual(fails, [])

    def test_grounding_closed(self):
        ddb = _make_ddb_stub(
            grounding_row=_grounding_row(returned=True),
            booking_action=_booking_action(),
            dms_ro=_dms_ro(),
        )
        ok, res = self._run(ddb)
        self.assertFalse(ok)
        fails = [r for r in res.rows if r[1] == "FAIL"]
        self.assertTrue(any("grounding_open" in r[0] for r in fails))

    def test_status_not_in_progress_fails(self):
        """Booking action with status=cancelled must fail.

        Mutant M3: changing `bk_status == "in_progress"` to True in run_booked
        would make this test pass with ok=True instead of False — caught here.
        """
        ddb = _make_ddb_stub(
            grounding_row=_grounding_row(),
            booking_action=_booking_action(status="cancelled"),
            dms_ro=_dms_ro(status="InProgress"),
        )
        ok, res = self._run(ddb)
        # Status check MUST fail; overall ok may be True if the test continues.
        status_check = next(
            (r for r in res.rows if r[0] == "booked.booking_status"), None
        )
        self.assertIsNotNone(status_check, "booked.booking_status check not found in results")
        assert status_check is not None
        self.assertEqual(
            status_check[1], "FAIL",
            "booking_status must FAIL when status is 'cancelled' — "
            "if this row is PASS, M3 mutation is active (status check always True)"
        )

    def test_no_target_ref(self):
        ddb = _make_ddb_stub(
            grounding_row=_grounding_row(),
            booking_action=_booking_action(target_ref=None),
            dms_ro=_dms_ro(),
        )
        ok, res = self._run(ddb)
        self.assertFalse(ok)
        fails = [r for r in res.rows if r[1] == "FAIL"]
        self.assertTrue(any("target_ref" in r[0] for r in fails))

    def test_dms_ro_missing(self):
        ddb = _make_ddb_stub(
            grounding_row=_grounding_row(),
            booking_action=_booking_action(),
            dms_ro=None,
        )
        ok, res = self._run(ddb)
        self.assertFalse(ok)
        fails = [r for r in res.rows if r[1] == "FAIL"]
        self.assertTrue(any("dms_ro_exists" in r[0] for r in fails))

    def test_wrong_avx_action_id(self):
        ddb = _make_ddb_stub(
            grounding_row=_grounding_row(),
            booking_action=_booking_action(),
            dms_ro=_dms_ro(avx_action_id="wrong-uuid"),
        )
        ok, res = self._run(ddb)
        fails = [r for r in res.rows if r[1] == "FAIL"]
        self.assertTrue(any("avx_action_id" in r[0] for r in fails))

    def test_no_need_id_line(self):
        ro = _dms_ro(status="InProgress")
        ro["lines"] = [{"labor_op": "LAB-HVISO-01"}]  # need_id absent
        ddb = _make_ddb_stub(
            grounding_row=_grounding_row(),
            booking_action=_booking_action(),
            dms_ro=ro,
        )
        ok, res = self._run(ddb)
        fails = [r for r in res.rows if r[1] == "FAIL"]
        self.assertTrue(any("need_id" in r[0] for r in fails))

    def test_missing_manifest(self):
        ddb = _make_ddb_stub()
        ok, res = self._run(ddb, manifest_data={})
        self.assertFalse(ok)
        fails = [r for r in res.rows if r[1] == "FAIL"]
        self.assertTrue(any("manifest" in r[0] for r in fails))

    def test_ro_id_written_to_manifest(self):
        ddb = _make_ddb_stub(
            grounding_row=_grounding_row(),
            booking_action=_booking_action(),
            dms_ro=_dms_ro(status="InProgress"),
        )
        mf = _make_manifest_file(data={
            "vehicle_id": _VID, "vin": _VIN, "fleet_id": _FLEET,
            "grounding_action_id": _GND_AID, "grounding_finding_id": _GND_FID,
            "booking_finding_id": _BK_FID, "booking_action_id": _BK_AID,
            "fault_codes": _FAULT_CODES,
        })
        _mod.run_booked(_STAGE, ddb, _mod.Results(), mf)
        manifest = json.loads(open(mf).read())
        os.unlink(mf)
        self.assertEqual(manifest.get("ro_id"), _RO_ID)


# ─── advance part ─────────────────────────────────────────────────────────────

class TestAdvancePart(unittest.TestCase):
    def _manifest(self) -> dict:
        return {"vehicle_id": _VID, "vin": _VIN, "ro_id": _RO_ID}

    def _run(self, ddb, manifest_data=None):
        mf = _make_manifest_file(data=manifest_data if manifest_data is not None else self._manifest())
        res = _mod.Results()
        rc = _mod.run_advance(_STAGE, ddb, res, mf)
        os.unlink(mf)
        return rc, res

    def test_skip_when_not_ready(self):
        ddb = _make_ddb_stub(dms_ro=_dms_ro(status="InProgress"))
        rc, res = self._run(ddb)
        self.assertEqual(rc, 2, "expected SKIP (2) for status=InProgress")

    def test_skip_when_draft(self):
        ddb = _make_ddb_stub(dms_ro=_dms_ro(status="Draft"))
        rc, _ = self._run(ddb)
        self.assertEqual(rc, 2)

    def test_pass_when_ready(self):
        ddb = _make_ddb_stub(dms_ro=_dms_ro(status="Ready"))
        rc, res = self._run(ddb)
        self.assertEqual(rc, 0)
        passes = [r for r in res.rows if r[1] == "PASS" and "status" in r[0]]
        self.assertTrue(passes)

    def test_fail_when_ro_missing(self):
        ddb = _make_ddb_stub(dms_ro=None)
        rc, res = self._run(ddb)
        self.assertEqual(rc, 1)
        fails = [r for r in res.rows if r[1] == "FAIL"]
        self.assertTrue(any("dms_ro_exists" in r[0] for r in fails))

    def test_fail_missing_manifest(self):
        ddb = _make_ddb_stub()
        rc, res = self._run(ddb, manifest_data={})
        self.assertEqual(rc, 1)


# ─── repaired part ────────────────────────────────────────────────────────────

class TestRepairedPart(unittest.TestCase):
    def _manifest(self):
        return {
            "vehicle_id": _VID, "vin": _VIN, "fleet_id": _FLEET,
            "ro_id": _RO_ID, "fault_codes": _FAULT_CODES,
        }

    def _run(self, health_view_fn=None, fault_repair_blockers_fn=None, manifest_data=None):
        if health_view_fn is None:
            view = _fresh_health_view(repaired=True)
            health_view_fn = lambda v: view  # noqa: E731
        if fault_repair_blockers_fn is None:
            fault_repair_blockers_fn = health_source.fault_repair_blockers
        mf = _make_manifest_file(data=manifest_data if manifest_data is not None else self._manifest())
        res = _mod.Results()
        ok = _mod.run_repaired(
            _STAGE, _make_ddb_stub(), res, mf,
            health_view_fn=health_view_fn,
            fault_repair_blockers_fn=fault_repair_blockers_fn,
        )
        os.unlink(mf)
        return ok, res

    def test_all_pass(self):
        """Real fault_repair_blockers on a fresh repaired view — gate and repairRef both pass."""
        view = _fresh_health_view(repaired=True)
        ok, res = self._run(health_view_fn=lambda v: view)
        self.assertTrue(ok)
        fails = [r for r in res.rows if r[1] == "FAIL"]
        self.assertEqual(fails, [])

    def test_code_not_in_cache(self):
        """Codes absent from view → gate returns fault_not_repaired → FAIL."""
        view = _fresh_health_view(repaired=True, codes=["OTHER"])  # no P0AA6/C1234
        ok, res = self._run(health_view_fn=lambda v: view)
        self.assertFalse(ok)
        fails = [r for r in res.rows if r[1] == "FAIL"]
        self.assertTrue(any("repair_gate" in r[0] for r in fails),
                        f"expected repair_gate FAIL, got: {fails}")

    def test_wrong_repair_ref(self):
        """repairRef in view is a different RO → gate passes but per-code check FAIL."""
        view = _fresh_health_view(repaired=True, ro_id="WRONG-RO")
        ok, res = self._run(health_view_fn=lambda v: view)
        fails = [r for r in res.rows if r[1] == "FAIL"]
        self.assertTrue(any("repair_ref" in r[0] for r in fails),
                        f"expected repair_ref FAIL, got: {fails}")

    def test_repaired_before_last_seen(self):
        """repairedOn < lastSeen → fault_repair_blockers returns fault_not_repaired → FAIL.

        Mutation guard (M4): if the gate-result check is ignored (always PASS),
        this test fails because ok would be True instead of False.
        """
        view = _fresh_health_view(repaired=True)
        for item in view["items"]:
            item["repairedOn"] = "2026-11-01"
            item["lastSeen"] = "2026-11-03"   # lastSeen > repairedOn
        ok, res = self._run(health_view_fn=lambda v: view)
        self.assertFalse(ok)
        fails = [r for r in res.rows if r[1] == "FAIL"]
        self.assertTrue(any("repair_gate" in r[0] for r in fails),
                        f"expected repair_gate FAIL (fault_not_repaired), got: {fails}")

    def test_no_view_fails(self):
        """health_view_fn raises ViewUnavailable → FAIL health_view_loaded."""
        def _raise(v):
            raise lifecycle_cache.ViewUnavailable("not_computed")
        ok, res = self._run(health_view_fn=_raise)
        self.assertFalse(ok)
        fails = [r for r in res.rows if r[1] == "FAIL"]
        self.assertTrue(any("health_view_loaded" in r[0] for r in fails))

    def test_missing_manifest(self):
        ok, res = self._run(manifest_data={})
        self.assertFalse(ok)


# ─── returned part ────────────────────────────────────────────────────────────

class TestReturnedPart(unittest.TestCase):
    def _manifest(self):
        return {
            "vehicle_id": _VID, "vin": _VIN, "fleet_id": _FLEET,
            "grounding_action_id": _GND_AID, "grounding_finding_id": _GND_FID,
            "booking_action_id": _BK_AID, "fault_codes": _FAULT_CODES,
            "ro_id": _RO_ID,
        }

    def _run(self, ddb, manifest_data=None):
        mf = _make_manifest_file(data=manifest_data if manifest_data is not None else self._manifest())
        res = _mod.Results()
        ok = _mod.run_returned(_STAGE, ddb, res, mf)
        os.unlink(mf)
        return ok, res

    def test_all_pass(self):
        ddb = _make_ddb_stub(grounding_row=_grounding_row(returned=True))
        ok, res = self._run(ddb)
        self.assertTrue(ok)
        fails = [r for r in res.rows if r[1] == "FAIL"]
        self.assertEqual(fails, [])

    def test_not_closed(self):
        ddb = _make_ddb_stub(grounding_row=_grounding_row(returned=False))
        ok, res = self._run(ddb)
        fails = [r for r in res.rows if r[1] == "FAIL"]
        self.assertTrue(any("row_closed" in r[0] for r in fails))

    def test_wrong_returned_by_sub(self):
        row = _grounding_row(returned=True, sub="person-operator-001")
        ddb = _make_ddb_stub(grounding_row=row)
        ok, res = self._run(ddb)
        fails = [r for r in res.rows if r[1] == "FAIL"]
        self.assertTrue(any("returned_by_sub" in r[0] for r in fails))

    def test_wrong_returned_by_kind(self):
        row = _grounding_row(returned=True, kind="operator")
        ddb = _make_ddb_stub(grounding_row=row)
        ok, res = self._run(ddb)
        fails = [r for r in res.rows if r[1] == "FAIL"]
        self.assertTrue(any("returned_by_kind" in r[0] for r in fails))

    def test_evidence_missing_ro(self):
        row = _grounding_row(returned=True, ro_id="DIFFERENT-RO")
        ddb = _make_ddb_stub(grounding_row=row)
        ok, res = self._run(ddb)
        fails = [r for r in res.rows if r[1] == "FAIL"]
        self.assertTrue(any("evidence_names_ro" in r[0] for r in fails))

    def test_missing_manifest(self):
        ddb = _make_ddb_stub()
        ok, res = self._run(ddb, manifest_data={})
        self.assertFalse(ok)


# ─── negative_control part ────────────────────────────────────────────────────

class TestNegativeControlPart(unittest.TestCase):
    def _manifest(self, vid: str = _VID):
        return {"vehicle_id": vid, "vin": "OTHER-VIN", "fleet_id": _FLEET}

    def _neg_grounding(self) -> dict:
        """A different car with open FI fault grounding."""
        return {
            "vehicleId": "neg-vehicle-002", "vin": "NEG-VIN-002",
            "fleetId": _FLEET, "openFleetId": _FLEET,
            "actionId": "AVX-ACT-" + "f" * 8 + "-" + "f" * 4 + "-" + "f" * 4 + "-" + "f" * 4 + "-" + "f" * 12,
            "findingId": "FND-NEG-001", "approverSub": "operator-sub-002",
            "reason": "fault", "faultCodes": ["P0217"],
            "groundedAt": "2026-11-05T08:00:00Z",
        }

    def _run(self, ddb, health_view_fn=None, fault_repair_blockers_fn=None,
             manifest_data=None, neg_vid=None):
        if health_view_fn is None:
            view = _fresh_health_view(repaired=False)
            health_view_fn = lambda v: view  # noqa: E731
        if fault_repair_blockers_fn is None:
            fault_repair_blockers_fn = health_source.fault_repair_blockers
        mf = _make_manifest_file(data=manifest_data if manifest_data is not None else self._manifest())
        res = _mod.Results()
        ok = _mod.run_negative_control(
            _STAGE, ddb, res, mf, neg_vid,
            health_view_fn=health_view_fn,
            fault_repair_blockers_fn=fault_repair_blockers_fn,
        )
        os.unlink(mf)
        return ok, res

    def test_unrepaired_car_detected(self):
        """Gate refuses a car with unrepaired code."""
        neg_row = self._neg_grounding()
        ddb = MagicMock()
        def _table(name):
            t = MagicMock()
            def _query(**kw):
                if kw.get("IndexName") == _mod._OPEN_INDEX:
                    return {"Items": [neg_row]}
                return {"Items": [neg_row]}
            t.query.side_effect = _query
            return t
        ddb.Table.side_effect = _table
        unrepaired_view = _fresh_health_view(vin="NEG-VIN-002", repaired=False, codes=["P0217"])
        ok, res = self._run(ddb, health_view_fn=lambda v: unrepaired_view)
        self.assertTrue(ok)
        fails = [r for r in res.rows if r[1] == "FAIL"]
        self.assertEqual(fails, [])

    def test_no_candidate_fails(self):
        ddb = _make_ddb_stub(grounding_row=None, open_index_rows=[])
        ok, res = self._run(ddb, health_view_fn=lambda v: _fresh_health_view(), neg_vid=None)
        self.assertFalse(ok)
        fails = [r for r in res.rows if r[1] == "FAIL"]
        self.assertTrue(any("candidate_found" in r[0] for r in fails))

    def test_all_repaired_fails(self):
        """If health cache shows all codes repaired, negative control fails (no refusal)."""
        neg_row = self._neg_grounding()
        ddb = MagicMock()
        def _table(name):
            t = MagicMock()
            t.query.return_value = {"Items": [neg_row]}
            return t
        ddb.Table.side_effect = _table
        repaired_view = _fresh_health_view(vin="NEG-VIN-002", repaired=True, codes=["P0217"])
        ok, res = self._run(ddb, health_view_fn=lambda v: repaired_view)
        self.assertFalse(ok)
        fails = [r for r in res.rows if r[1] == "FAIL"]
        self.assertTrue(any("gate_refuses" in r[0] for r in fails))


# ─── manifest resumption ──────────────────────────────────────────────────────

class TestManifestResumption(unittest.TestCase):
    """booked/advance/repaired/returned work from an existing manifest."""

    def test_booked_resumes_from_manifest(self):
        ddb = _make_ddb_stub(
            grounding_row=_grounding_row(),
            booking_action=_booking_action(),
            dms_ro=_dms_ro(status="InProgress"),
        )
        mf = _make_manifest_file(data={
            "vehicle_id": _VID, "vin": _VIN, "fleet_id": _FLEET,
            "grounding_action_id": _GND_AID, "grounding_finding_id": _GND_FID,
            "booking_finding_id": _BK_FID, "booking_action_id": _BK_AID,
            "fault_codes": _FAULT_CODES,
        })
        res = _mod.Results()
        ok = _mod.run_booked(_STAGE, ddb, res, mf)
        os.unlink(mf)
        self.assertTrue(ok)


# ─── pure helper tests ────────────────────────────────────────────────────────

class TestPureHelpers(unittest.TestCase):
    def test_decision_id_stable(self):
        """Reproduce fi_action_queue.decision_id output for a known input."""
        fid = "FND-TEST-001"
        h = hashlib.sha256(f"{fid}|fi-decision".encode()).hexdigest()[:32]
        expected = f"AVX-ACT-{h[0:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:32]}"
        self.assertEqual(_mod._decision_id(fid), expected)

    def test_dms_correlation_id_strips_prefix(self):
        action_id = "AVX-ACT-12345678-1234-1234-1234-1234567890ab"
        result = _mod._dms_correlation_id(action_id)
        self.assertEqual(result, "12345678-1234-1234-1234-1234567890ab")

    def test_dms_correlation_id_already_bare_uuid(self):
        uuid = "12345678-1234-1234-1234-1234567890ab"
        result = _mod._dms_correlation_id(uuid)
        self.assertEqual(result, uuid)

    def test_dms_correlation_id_invalid_returns_none(self):
        self.assertIsNone(_mod._dms_correlation_id("not-an-action-id"))

    def test_vin_shard_range(self):
        """health_refresh.vin_shard (the real function) returns 0..15."""
        for vin in ["TEST1234567890001", "ABCDEF123456", "X" * 17, "1"]:
            s = health_refresh.vin_shard(vin)
            self.assertGreaterEqual(s, 0)
            self.assertLess(s, 16)

    def test_fault_repair_blockers_all_pass(self):
        """real health_source.fault_repair_blockers on a stubbed fresh repaired view."""
        view = _fresh_health_view(repaired=True)
        reason, codes = health_source.fault_repair_blockers(_VIN, _FAULT_CODES, view)
        self.assertIsNone(reason)
        self.assertEqual(codes, [])

    def test_fault_repair_blockers_unrepaired(self):
        view = _fresh_health_view(repaired=False)
        reason, codes = health_source.fault_repair_blockers(_VIN, _FAULT_CODES, view)
        self.assertEqual(reason, "fault_not_repaired")
        self.assertTrue(len(codes) > 0)

    def test_fault_repair_blockers_stale_cache(self):
        old = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=30)
        view = {"computed_at": old.isoformat().replace("+00:00", "Z"), "items": []}
        reason, codes = health_source.fault_repair_blockers(_VIN, _FAULT_CODES, view)
        self.assertEqual(reason, "health_cache_unavailable")

    def test_fault_repair_blockers_repaired_on_lt_last_seen(self):
        """repairedOn < lastSeen is treated as unrepaired (health_source.py:564-566)."""
        view = _fresh_health_view(repaired=True)
        for item in view["items"]:
            item["repairedOn"] = "2026-11-01"
            item["lastSeen"] = "2026-11-03"
        reason, codes = health_source.fault_repair_blockers(_VIN, _FAULT_CODES, view)
        self.assertEqual(reason, "fault_not_repaired")
        self.assertTrue(len(codes) > 0)

    def test_is_fi_fault_row_passes(self):
        row = _grounding_row()
        self.assertTrue(_mod._is_fi_fault_row(row))

    def test_is_fi_fault_row_rejects_campaign(self):
        row = _grounding_row()
        row["reason"] = "campaign"
        self.assertFalse(_mod._is_fi_fault_row(row))

    def test_is_fi_fault_row_rejects_missing_finding_id(self):
        row = _grounding_row()
        del row["findingId"]
        self.assertFalse(_mod._is_fi_fault_row(row))

    def test_is_fi_fault_row_rejects_bad_action_id(self):
        row = _grounding_row()
        row["actionId"] = "not-an-avx-action-id"
        self.assertFalse(_mod._is_fi_fault_row(row))


if __name__ == "__main__":
    unittest.main()
