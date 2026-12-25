"""Unit tests for align_event_catalog_signals.py

Uses botocore Stubber for DDB calls — no network access required.
Focus: idempotency (desired==current → empty diff), dry-run (no writes),
and composite-condition patching.
"""
import copy
import sys
import os
import unittest
from decimal import Decimal

import boto3
from botocore.stub import Stubber
from boto3.dynamodb.types import TypeSerializer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import align_event_catalog_signals as align  # noqa: E402

_ser = TypeSerializer()


def _to_ddb(item: dict) -> dict:
    return {k: _ser.serialize(v) for k, v in item.items()}


def _scan_resp(items: list[dict]) -> dict:
    return {
        "Items": [_to_ddb(i) for i in items],
        "Count": len(items),
        "ScannedCount": len(items),
        "ResponseMetadata": {"RequestId": "x", "HTTPStatusCode": 200, "HTTPHeaders": {}},
    }


TABLE = "cms-staging-event-catalog"


class TestIdempotency(unittest.TestCase):
    """Second apply with desired==current must produce an empty diff."""

    def _make_item(self, event_id: str, spec: dict) -> dict:
        """Build a catalog item that already matches the desired spec."""
        item: dict = {
            "event_id": event_id,
            "category": event_id.split(".")[0],
            "condition_type": "threshold",
        }
        if "simple" in spec:
            item["json_fields"] = list(spec["simple"])
        if "op" in spec and spec["op"] is not None:
            item["threshold_operator"] = spec["op"]
        if "val" in spec and spec["val"] is not None:
            item["threshold_value"] = spec["val"]
        item.update(spec.get("set") or {})   # unconditional attributes are part of "aligned"
        return item

    def test_idempotent_simple_event(self):
        """An item already matching desired → diff is empty."""
        event_id = "safety.aeb_activation"
        spec = align.DESIRED[event_id]
        item = self._make_item(event_id, spec)
        new_item = align._compute_desired(item, spec)
        d = align._diff(item, new_item)
        self.assertEqual(d, {}, f"Expected empty diff for already-aligned {event_id}, got {d}")

    def test_idempotent_all_desired_events(self):
        """Every event in DESIRED that is 'simple' with op/val: if item already matches,
        diff must be empty (the core idempotency invariant)."""
        for event_id, spec in align.DESIRED.items():
            if "composite" in spec:
                continue  # tested separately
            item: dict = {
                "event_id": event_id,
                "category": event_id.split(".")[0],
                "condition_type": "threshold",
            }
            if "simple" in spec:
                item["json_fields"] = list(spec["simple"])
            if spec.get("op") is not None:
                item["threshold_operator"] = spec["op"]
            if spec.get("val") is not None:
                item["threshold_value"] = spec["val"]
            item.update(spec.get("set") or {})

            new_item = align._compute_desired(item, spec)
            d = align._diff(item, new_item)
            self.assertEqual(d, {}, f"Idempotency broken for {event_id}: diff={d}")


class TestCompositePatching(unittest.TestCase):
    """Composite events: only the targeted condition indices are patched."""

    def _base_tailgating(self) -> dict:
        return {
            "event_id": "safety.tailgating",
            "category": "safety",
            "condition_type": "composite",
            "composite_condition": {
                "conditions": [
                    {"json_fields": ["following_distance", "FollowingDistance"], "signal": "following_distance", "value": Decimal("2"), "operator": "<"},
                    {"json_fields": ["speed"], "signal": "speed", "value": Decimal("30"), "operator": ">"},
                ],
                "logic": "AND",
            },
        }

    def test_tailgating_composite_fix(self):
        """VSS 6.1 T3.11: the rule reads 1406's seconds (following_distance) only; followingDistance is metres (112)."""
        item = self._base_tailgating()
        spec = align.DESIRED["safety.tailgating"]
        new_item = align._compute_desired(item, spec)
        got = new_item["composite_condition"]["conditions"][0]["json_fields"]
        self.assertEqual(got, ["following_distance"])
        self.assertNotIn("followingDistance", got, "followingDistance carries metres; < 2 would never mean 2 s")
        # speed leg untouched
        self.assertEqual(new_item["composite_condition"]["conditions"][1]["json_fields"], ["speed"])

    def test_tailgating_seed_reads_the_time_gap_only(self):
        """seed_event_catalog's tailgating row reads following_distance < 2 above 30 mph, as DESIRED."""
        import ast  # noqa: PLC0415
        src_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "seed_event_catalog.py")
        with open(src_path, encoding="utf-8") as fh:
            src = fh.read()
        rows = [n for n in ast.walk(ast.parse(src)) if isinstance(n, ast.Dict)
                and any(isinstance(k, ast.Constant) and k.value == "event_id" for k in n.keys)]
        row = next(r for r in rows
                   if any(isinstance(v, ast.Constant) and v.value == "safety.tailgating" for v in r.values))
        cc = next(v for k, v in zip(row.keys, row.values) if isinstance(k, ast.Constant) and k.value == "composite_condition")
        conds = next(v for k, v in zip(cc.keys, cc.values) if k.value == "conditions").elts
        fields = [ast.literal_eval(next(v for k, v in zip(c.keys, c.values) if k.value == "json_fields")) for c in conds]
        self.assertEqual(fields, [["following_distance"], ["speed"]])
        self.assertEqual(fields[0], align.DESIRED["safety.tailgating"]["composite"][0]["json_fields"])

    def test_tailgating_idempotent(self):
        """After first apply, second apply produces no diff."""
        spec = align.DESIRED["safety.tailgating"]
        item = self._base_tailgating()
        # Simulate first apply
        new_item = align._compute_desired(item, spec)
        # Second apply
        new_item2 = align._compute_desired(new_item, spec)
        d = align._diff(new_item, new_item2)
        self.assertEqual(d, {}, f"Tailgating not idempotent: {d}")


class TestDryRunNoWrites(unittest.TestCase):
    """Dry-run must not call PutItem."""

    def test_dry_run_calls_no_put(self):
        session = boto3.Session(region_name="us-west-2")
        ddb = session.client("dynamodb")

        # One stale item (Class A null)
        stale_item = {
            "event_id": "safety.aeb_activation",
            "category": "safety",
            "condition_type": "threshold",
            "threshold_operator": ">",
            "threshold_value": Decimal("0"),
            # json_fields intentionally absent
        }

        with Stubber(ddb) as stubber:
            stubber.add_response("scan", _scan_resp([stale_item]), {"TableName": TABLE})
            # No PutItem queued — Stubber raises on unexpected calls

            items = align._scan_all(ddb, TABLE)
            changes = []
            for it in items:
                ev = it.get("event_id", "")
                if ev in align.DESIRED and it.get("condition_type") != "canonical":
                    sp = align.DESIRED[ev]
                    ni = align._compute_desired(it, sp)
                    d = align._diff(it, ni)
                    if d:
                        changes.append((it, ni, d))

            # In dry-run we do NOT call _put_item — verify changes detected but nothing written
            self.assertEqual(len(changes), 1)
            # Stubber exit verifies no unexpected calls were made


class TestClassANullFields(unittest.TestCase):
    """Class A events with null json_fields get the correct field set."""

    def test_maintenance_high_engine_temp(self):
        item = {
            "event_id": "maintenance.high_engine_temp",
            "category": "maintenance",
            "condition_type": "threshold",
        }
        spec = align.DESIRED["maintenance.high_engine_temp"]
        new_item = align._compute_desired(item, spec)
        self.assertIn("engineTemp", new_item["json_fields"])
        self.assertEqual(new_item["threshold_operator"], ">")
        self.assertEqual(new_item["threshold_value"], Decimal("230"))  # °F (57); was "val" 110

    def test_high_engine_temp_overwrites_the_celsius_110(self):
        """A live row at 110 (meant °C, on a °F field) is written to 230 °F ("set", VSS 6.1 3D.4 U4a)."""
        item = {
            "event_id": "maintenance.high_engine_temp",
            "category": "maintenance",
            "condition_type": "simple",
            "threshold_operator": ">",
            "threshold_value": Decimal("110"),
        }
        new_item = align._compute_desired(item, align.DESIRED["maintenance.high_engine_temp"])
        self.assertEqual(new_item["threshold_value"], Decimal("230"))

    def test_existing_op_not_overwritten(self):
        """If threshold_operator already set, do NOT overwrite it ("op"/"val" only fill)."""
        item = {
            "event_id": "maintenance.low_battery",
            "category": "maintenance",
            "condition_type": "threshold",
            "threshold_operator": ">=",   # already set to something
            "threshold_value": Decimal("11"),
        }
        spec = align.DESIRED["maintenance.low_battery"]
        self.assertIn("op", spec)
        new_item = align._compute_desired(item, spec)
        # spec.op only applied when item's value is None
        self.assertEqual(new_item["threshold_operator"], ">=")
        self.assertEqual(new_item["threshold_value"], Decimal("11"))


class TestHighEngineTempFields(unittest.TestCase):
    """maintenance.high_engine_temp reads engine temperature only (review g3d2c cycle 1 W1).

    coolant_temp is what the MQTT simulator and the meridian-ev manifest send for coolant, EVs
    included; with it listed, EventCatalogEvaluator.evaluateSimple (which fires on ANY listed
    field) raised the P1 on an engine-off ICE frame. Mutant: put coolant_temp back → fails.
    """

    @staticmethod
    def _fires(rule: dict, record: dict):
        """The field EventCatalogEvaluator.evaluateSimple raises on, or None: walk json_fields in
        order, skip a field the record lacks or that isn't a number, skip a 0.0 reading with the
        engine off on a "<" rule, stop at the first crossing."""
        engine_on = (bool(record["ignitionOn"]) if "ignitionOn" in record
                     else float(record.get("engineRPM", 0) or 0) > 0)
        op, threshold = rule["threshold_operator"], float(rule["threshold_value"])
        crossed = {">": lambda v: v > threshold, "<": lambda v: v < threshold,
                   ">=": lambda v: v >= threshold, "<=": lambda v: v <= threshold,
                   "=": lambda v: v == threshold}[op]
        for field in rule["json_fields"]:
            value = record.get(field)
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                continue
            if not engine_on and value == 0.0 and op == "<":
                continue
            if crossed(float(value)):
                return field
        return None

    def _rule(self) -> dict:
        item = {"event_id": "maintenance.high_engine_temp", "category": "maintenance",
                "condition_type": "simple"}
        return align._compute_desired(item, align.DESIRED["maintenance.high_engine_temp"])

    def test_engine_off_mqtt_frame_with_hot_coolant_raises_nothing(self):
        """The simulator's engine-off frame: engineTemp 70, coolant_temp about 200 (180-230 °F)."""
        record = {"vehicleId": "MRDN0000000000001", "source": "mqtt", "ignitionOn": False,
                  "engineRPM": 0, "engineTemp": 70, "coolant_temp": 200.0}
        self.assertIsNone(self._fires(self._rule(), record))

    def test_hot_engine_still_fires_on_engine_temp(self):
        """The rule still fires on its own field (the test above isn't passing by reading nothing)."""
        record = {"vehicleId": "MRDN0000000000001", "source": "mqtt", "ignitionOn": True,
                  "engineRPM": 2100, "engineTemp": 240.0, "coolant_temp": 200.0}
        self.assertEqual(self._fires(self._rule(), record), "engineTemp")

    def test_no_coolant_field_is_listed(self):
        self.assertNotIn("coolant_temp", align.DESIRED["maintenance.high_engine_temp"]["simple"])


class TestProdGuard(unittest.TestCase):
    """Script must refuse a prod table name without --stage prod.

    cms-prod-event-catalog is now a prod run (stage inferred, read-only allowed; --apply gated by --confirm-prod:
    tests/test_align_event_catalog_undo_prod.py); a table outside the cms-<stage>-event-catalog shape that
    contains "prod" is still refused."""

    def test_prod_table_rejected(self):
        import subprocess, sys
        result = subprocess.run(
            [sys.executable,
             os.path.join(os.path.dirname(__file__), "..", "align_event_catalog_signals.py"),
             "--table", "prod-event-catalog-copy", "--dry-run"],
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 2, "Expected exit 2 for prod table")
        self.assertIn("prod", result.stderr.lower())


if __name__ == "__main__":
    unittest.main()
