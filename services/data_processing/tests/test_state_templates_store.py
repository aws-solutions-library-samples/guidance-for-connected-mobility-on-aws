# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for services/data_processing/lambda/state_templates_store.py.

Spec: .kiro/specs/2026-12-01-fwe-last-known-state § D3-D5, Design B, tasks T2.1a.

Run:
  env -u AWS_PROFILE -u AWS_SESSION_TOKEN \\
      AWS_ACCESS_KEY_ID=x AWS_SECRET_ACCESS_KEY=x AWS_DEFAULT_REGION=us-west-2 \\
      python3 -m pytest -q services/data_processing/tests/test_state_templates_store.py

Mutants caught (each mutation was applied, the named test observed failing, then reverted):
  M1 catalog check skipped         → test_validate_unknown_signal_refused
  M2 string type accepted          → test_validate_string_signal_refused
  M3 undecodable refused instead   → test_validate_undecodable_warned_not_refused
  M4 create without not_exists     → test_put_template_duplicate_raises
  M5 single-page assignment read   → test_list_assignments_paginated
  M6 manifest None → all decodable → test_validate_manifest_none_flag
  M7 every string-typed ID exempted (VSS 6.1 value maps, spec 2026-12-07 U3b)
                                   → test_validate_string_signal_refused, test_value_map_string_id_accepted
                                     (217 leg)
  M8 value-map exemption removed   → test_value_map_string_id_accepted (140 leg)
"""
from __future__ import annotations

import json
import os
import sys
from decimal import Decimal
from typing import Any

import pytest
from botocore.exceptions import ClientError

# ── sys.path: add services/ so "from _shared import ..." works ───────────────
# tests/  →  ..  →  data_processing/  →  ..  →  services/
_SERVICES = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..")
)
_LAMBDA = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "lambda"))
for _p in (_SERVICES, _LAMBDA):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import state_templates_store as sst  # noqa: E402
from _shared.lks_items import (  # noqa: E402
    ASSIGN_SK_PREFIX,
    DEF_SK,
    F_ASSIGNED_AT,
    F_ASSIGNED_BY,
    F_NAME,
    F_SIGNAL_IDS,
    F_STRATEGY,
    F_VEHICLE_ID,
    F_VIN,
    TEMPLATES_PK,
    TEMPLATES_SK,
    template_pk,
    assign_sk,
)

# ── Settings fixture (from lks.json settings block) ──────────────────────────
_SETTINGS = {
    "maxSignalsPerTemplate": 500,
    "minPeriodMs": 1000,
    "maxPeriodMs": 86400000,
    "maxTemplatesPerCar": 20,
}

# ── Sample catalog ────────────────────────────────────────────────────────────
# Signal 66 → double (Vehicle.Speed), 99 → string (refused), 77 → int32
_CATALOG: dict[int, Any] = {
    66: {"signal_id": 66, "data_type": "double", "name": "Vehicle.Speed"},
    99: {"signal_id": 99, "data_type": "string", "name": "Vehicle.SomeString"},
    77: {"signal_id": 77, "data_type": "int32",  "name": "Vehicle.Foo"},
    88: {"signal_id": 88, "data_type": "double", "name": "Vehicle.Bar"},
}
_MANIFEST_IDS: set[int] = {66, 77}  # 88 is in catalog but NOT in manifest


# ════════════════════════════════════════════════════════════════════════════
# Fake DynamoDB table that enforces ConditionExpression and paginates.
# ════════════════════════════════════════════════════════════════════════════

class _FakeTable:
    """Minimal in-memory DynamoDB Table substitute.

    Enforces ConditionExpression for put_item and update_item:
      - Attr(pk).not_exists() → raises ConditionalCheckFailed when pk exists.
      - Attr(pk).exists()     → raises ConditionalCheckFailed when pk absent.
    Returns LastEvaluatedKey pages for scan/query (page_size items per page).
    Fails after _MAX_CALLS total calls to prevent infinite loops.

    Uses condition.values directly (boto3 ConditionBase stores sub-conditions
    and literal values in the .values tuple; ConditionBase.get_expression()
    does NOT return a rendered names/values dict — that's built by
    ConditionExpressionBuilder).
    """

    _MAX_CALLS = 100

    def __init__(self, page_size: int = 2) -> None:
        self._store: dict[tuple, dict] = {}   # (pk, sk) → item
        self._call_count = 0
        self._page_size = page_size

    def _tick(self) -> None:
        self._call_count += 1
        if self._call_count > self._MAX_CALLS:
            raise RuntimeError("Exceeded _MAX_CALLS; possible infinite loop")

    # ── Condition evaluator ───────────────────────────────────────────────
    @staticmethod
    def _eval_cond(item: dict | None, condition: Any) -> bool:
        """Recursively evaluate a boto3 ConditionBase against an item dict.

        Handles: AttributeNotExists, AttributeExists, Equals, BeginsWith, And.
        Uses condition.values directly — no string parsing.

        boto3's ConditionBase stores its operands in .values as a tuple.
        Attribute operands (Attr/Key) have a .name property; literal operands
        are plain Python values.
        """
        if condition is None:
            return True

        cls = type(condition).__name__
        vals = condition._values  # tuple of sub-conditions / literals

        def _attr_name(v: Any) -> str:
            return v.name if hasattr(v, "name") else str(v)

        def _literal(v: Any, item: dict | None) -> Any:
            if hasattr(v, "name"):
                return item.get(v.name) if item else None
            return v

        if cls == "AttributeNotExists":
            # vals = (Attr("pk"),)
            name = _attr_name(vals[0])
            return not (item is not None and name in item)

        if cls == "AttributeExists":
            name = _attr_name(vals[0])
            return item is not None and name in item

        if cls == "Equals":
            # vals = (Attr("sk"), "DEF") or (Key("pk"), "TEMPLATE#...")
            lhs_name = _attr_name(vals[0])
            rhs = _literal(vals[1], item)
            item_val = item.get(lhs_name) if item else None
            return item_val == rhs

        if cls == "BeginsWith":
            # vals = (Key("sk"), "ASSIGN#")
            attr_name = _attr_name(vals[0])
            prefix = _literal(vals[1], item)
            item_val = item.get(attr_name, "") if item else ""
            return str(item_val).startswith(str(prefix))

        if cls == "And":
            return all(_FakeTable._eval_cond(item, v) for v in vals)

        if cls == "Or":
            return any(_FakeTable._eval_cond(item, v) for v in vals)

        # Unknown condition type — pass through.
        return True

    def _pk_sk(self, item_or_key: dict) -> tuple:
        return (item_or_key.get("pk", ""), item_or_key.get("sk", ""))

    def put_item(self, Item: dict, ConditionExpression: Any = None, **kw) -> dict:
        self._tick()
        key = self._pk_sk(Item)
        existing = self._store.get(key)
        if not self._eval_cond(existing, ConditionExpression):
            raise ClientError(
                {"Error": {"Code": "ConditionalCheckFailedException",
                           "Message": "condition failed"}},
                "PutItem",
            )
        self._store[key] = dict(Item)
        return {}

    def update_item(
        self,
        Key: dict,
        UpdateExpression: str = "",
        ExpressionAttributeNames: dict | None = None,
        ExpressionAttributeValues: dict | None = None,
        ConditionExpression: Any = None,
        **kw,
    ) -> dict:
        self._tick()
        key = self._pk_sk(Key)
        existing = self._store.get(key)
        if not self._eval_cond(existing, ConditionExpression):
            raise ClientError(
                {"Error": {"Code": "ConditionalCheckFailedException",
                           "Message": "condition failed"}},
                "UpdateItem",
            )
        # Apply a minimal SET expression (enough for the tests).
        item = dict(existing) if existing else dict(Key)
        if UpdateExpression and ExpressionAttributeNames and ExpressionAttributeValues:
            set_part = UpdateExpression.strip()
            if set_part.upper().startswith("SET "):
                set_part = set_part[4:]
            for assignment in set_part.split(","):
                assignment = assignment.strip()
                if "=" not in assignment:
                    continue
                lhs, rhs = assignment.split("=", 1)
                lhs = lhs.strip()
                rhs = rhs.strip()
                attr_name = ExpressionAttributeNames.get(lhs, lhs)
                attr_val = ExpressionAttributeValues.get(rhs, rhs)
                item[attr_name] = attr_val
        self._store[key] = item
        return {}

    def get_item(self, Key: dict, **kw) -> dict:
        self._tick()
        key = self._pk_sk(Key)
        item = self._store.get(key)
        if item:
            return {"Item": dict(item)}
        return {}

    def delete_item(self, Key: dict, **kw) -> dict:
        self._tick()
        key = self._pk_sk(Key)
        self._store.pop(key, None)
        return {}

    def scan(
        self,
        FilterExpression: Any = None,
        ExclusiveStartKey: Any = None,
        **kw,
    ) -> dict:
        self._tick()
        all_items = [
            item for item in self._store.values()
            if self._eval_cond(item, FilterExpression)
        ]
        # Paginate.
        start = 0
        if ExclusiveStartKey is not None:
            start = ExclusiveStartKey.get("_page_start", 0)
        page = all_items[start: start + self._page_size]
        resp: dict = {"Items": [dict(i) for i in page]}
        if start + self._page_size < len(all_items):
            resp["LastEvaluatedKey"] = {"_page_start": start + self._page_size}
        return resp

    def query(
        self,
        KeyConditionExpression: Any = None,
        ExclusiveStartKey: Any = None,
        **kw,
    ) -> dict:
        self._tick()
        all_items = [
            item for item in self._store.values()
            if self._eval_cond(item, KeyConditionExpression)
        ]
        # Paginate.
        start = 0
        if ExclusiveStartKey is not None:
            start = ExclusiveStartKey.get("_page_start", 0)
        page = all_items[start: start + self._page_size]
        resp: dict = {"Items": [dict(i) for i in page]}
        if start + self._page_size < len(all_items):
            resp["LastEvaluatedKey"] = {"_page_start": start + self._page_size}
        return resp

    def seed(self, *items: dict) -> "_FakeTable":
        """Seed the store with pre-built items; returns self for chaining."""
        for item in items:
            self._store[self._pk_sk(item)] = dict(item)
        return self


# ════════════════════════════════════════════════════════════════════════════
# validate_template tests
# ════════════════════════════════════════════════════════════════════════════

class TestValidateTemplate:

    def _body(self, **overrides):
        base = {"name": "my-tpl", "signalIds": [66, 77]}
        base.update(overrides)
        return base

    def test_valid_body(self):
        r = sst.validate_template(
            self._body(),
            catalog=_CATALOG,
            manifest_signal_ids=_MANIFEST_IDS,
            settings=_SETTINGS,
        )
        assert not r.errors
        assert r.normalized["signalIds"] == [66, 77]
        assert r.manifest_checked is True

    def test_valid_no_manifest(self):
        """manifest_signal_ids=None → no undecodable check, flag False."""
        r = sst.validate_template(
            self._body(signalIds=[66, 88]),
            catalog=_CATALOG,
            manifest_signal_ids=None,
            settings=_SETTINGS,
        )
        assert not r.errors
        # M6: manifest_checked must be False when manifest_signal_ids is None.
        assert r.manifest_checked is False
        assert r.undecodable_signals == []

    def test_validate_manifest_none_flag(self):
        """M6: manifest None treated as 'all decodable' — manifest_checked must be False."""
        r = sst.validate_template(
            self._body(signalIds=[88]),
            catalog=_CATALOG,
            manifest_signal_ids=None,
            settings=_SETTINGS,
        )
        # 88 is in catalog but not in _MANIFEST_IDS; with None we skip the check.
        assert not r.errors
        assert r.manifest_checked is False
        # If the mutant makes manifest_checked=True, this test fails.
        assert r.manifest_checked is not True

    def test_validate_unknown_signal_refused(self):
        """M1: catalog check — signals not in catalog are refused."""
        r = sst.validate_template(
            self._body(signalIds=[66, 999]),
            catalog=_CATALOG,
            manifest_signal_ids=_MANIFEST_IDS,
            settings=_SETTINGS,
        )
        assert r.errors
        assert any("not in catalog" in e for e in r.errors)

    def test_validate_string_signal_refused(self):
        """M2: string-typed signals are refused (FWE LKS doesn't collect strings)."""
        r = sst.validate_template(
            self._body(signalIds=[66, 99]),
            catalog=_CATALOG,
            manifest_signal_ids=_MANIFEST_IDS,
            settings=_SETTINGS,
        )
        assert r.errors
        assert any("string" in e.lower() for e in r.errors)

    def test_value_map_string_id_accepted(self):
        """VSS 6.1 (spec 2026-12-07 U3b): 140 and 271 are catalog ``string`` because their VSS type is a string value
        map, but the car sends the CMS integer, so FWE can collect them: accepted. 217 (string-typed, no value map)
        is still refused."""
        catalog = {**_CATALOG,
                   140: {"signal_id": 140, "data_type": "string", "name": "Vehicle.Body.Lights.LightSwitch"},
                   271: {"signal_id": 271, "data_type": "string",
                         "name": "Vehicle.Powertrain.TractionBattery.Charging.StartStopCharging"},
                   217: {"signal_id": 217, "data_type": "string", "name": "Vehicle.SomeOtherString"}}
        ok = sst.validate_template(self._body(signalIds=[66, 140, 271]), catalog=catalog,
                                   manifest_signal_ids=None, settings=_SETTINGS)
        assert not ok.errors
        assert ok.normalized["signalIds"] == [66, 140, 271]
        bad = sst.validate_template(self._body(signalIds=[140, 217]), catalog=catalog,
                                    manifest_signal_ids=None, settings=_SETTINGS)
        assert any("string" in e.lower() and "[217]" in e for e in bad.errors)

    def test_value_map_string_ids_pinned_to_file(self):
        """The written-out set equals the IDs in deployment/config/vss/value-maps-6.1.json whose VSS values are all
        strings (the store reads no files, so this pins the copy)."""
        path = os.path.join(_SERVICES, "..", "deployment", "config", "vss", "value-maps-6.1.json")
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
        from_file = {int(k) for k, v in raw.items()
                     if k.isdigit() and v["map"] and all(isinstance(x, str) for x in v["map"].values())}
        assert sst.VALUE_MAP_STRING_IDS == frozenset(from_file)
        assert from_file == {140, 271}

    def test_validate_undecodable_warned_not_refused(self):
        """M3: signals in catalog but not in manifest → undecodable_signals (not errors)."""
        # 88 is in catalog but NOT in _MANIFEST_IDS
        r = sst.validate_template(
            self._body(signalIds=[88]),
            catalog=_CATALOG,
            manifest_signal_ids=_MANIFEST_IDS,
            settings=_SETTINGS,
        )
        # Must NOT be an error (spec D5: warn, don't refuse).
        assert not r.errors
        assert 88 in r.undecodable_signals

    def test_name_invalid(self):
        r = sst.validate_template(
            self._body(name="bad name!"),
            catalog=_CATALOG,
            manifest_signal_ids=_MANIFEST_IDS,
            settings=_SETTINGS,
        )
        assert r.errors

    def test_name_skipped_on_partial(self):
        r = sst.validate_template(
            {"signalIds": [66]},
            catalog=_CATALOG,
            manifest_signal_ids=_MANIFEST_IDS,
            settings=_SETTINGS,
            partial=True,
        )
        assert not r.errors
        assert "name" not in r.normalized

    def test_description_too_long(self):
        r = sst.validate_template(
            self._body(description="x" * 2049),
            catalog=_CATALOG,
            manifest_signal_ids=_MANIFEST_IDS,
            settings=_SETTINGS,
        )
        assert r.errors
        assert any("2048" in e for e in r.errors)

    def test_description_control_chars(self):
        r = sst.validate_template(
            self._body(description="bad\x00char"),
            catalog=_CATALOG,
            manifest_signal_ids=_MANIFEST_IDS,
            settings=_SETTINGS,
        )
        assert r.errors
        assert any("control" in e for e in r.errors)

    def test_description_at_max_length(self):
        r = sst.validate_template(
            self._body(description="a" * 2048),
            catalog=_CATALOG,
            manifest_signal_ids=_MANIFEST_IDS,
            settings=_SETTINGS,
        )
        assert not r.errors

    def test_signal_ids_empty_list(self):
        r = sst.validate_template(
            self._body(signalIds=[]),
            catalog=_CATALOG,
            manifest_signal_ids=_MANIFEST_IDS,
            settings=_SETTINGS,
        )
        assert r.errors

    def test_signal_ids_non_integer(self):
        r = sst.validate_template(
            self._body(signalIds=["abc"]),
            catalog=_CATALOG,
            manifest_signal_ids=_MANIFEST_IDS,
            settings=_SETTINGS,
        )
        assert r.errors

    def test_signal_ids_over_limit(self):
        settings = dict(_SETTINGS, maxSignalsPerTemplate=3)
        r = sst.validate_template(
            self._body(signalIds=[66, 77, 88, 66]),
            catalog=_CATALOG,
            manifest_signal_ids=_MANIFEST_IDS,
            settings=settings,
        )
        # After normalization [66, 77, 88] → len 3 = limit → ok
        assert not r.errors
        # Now try 4 distinct signals, limit 3
        catalog_ext = {**_CATALOG, 55: {"signal_id": 55, "data_type": "double", "name": "X"}}
        r2 = sst.validate_template(
            self._body(signalIds=[66, 77, 88, 55]),
            catalog=catalog_ext,
            manifest_signal_ids={66, 77, 88, 55},
            settings=settings,
        )
        assert r2.errors
        assert any("at most" in e for e in r2.errors)

    def test_signal_ids_normalized_sorted_deduped(self):
        r = sst.validate_template(
            self._body(signalIds=[77, 66, 66]),
            catalog=_CATALOG,
            manifest_signal_ids=_MANIFEST_IDS,
            settings=_SETTINGS,
        )
        assert not r.errors
        assert r.normalized["signalIds"] == [66, 77]

    def test_unknown_key_refused(self):
        r = sst.validate_template(
            self._body(extraKey="bad"),
            catalog=_CATALOG,
            manifest_signal_ids=_MANIFEST_IDS,
            settings=_SETTINGS,
        )
        assert r.errors
        assert any("unknown" in e for e in r.errors)

    def test_strategy_on_change(self):
        r = sst.validate_template(
            self._body(strategy={"onChange": {}}),
            catalog=_CATALOG,
            manifest_signal_ids=_MANIFEST_IDS,
            settings=_SETTINGS,
        )
        assert not r.errors
        assert r.normalized["strategy"] == {"onChange": {}}

    def test_strategy_periodic_valid(self):
        r = sst.validate_template(
            self._body(strategy={"periodic": {"periodMs": 5000}}),
            catalog=_CATALOG,
            manifest_signal_ids=_MANIFEST_IDS,
            settings=_SETTINGS,
        )
        assert not r.errors

    def test_strategy_periodic_bad_period(self):
        r = sst.validate_template(
            self._body(strategy={"periodic": {"periodMs": 500}}),
            catalog=_CATALOG,
            manifest_signal_ids=_MANIFEST_IDS,
            settings=_SETTINGS,
        )
        assert r.errors

    def test_multiple_undecodable_signals(self):
        """Several undecodable signals → all in undecodable_signals, no error."""
        catalog_extra = {**_CATALOG, 55: {"signal_id": 55, "data_type": "float", "name": "Y"}}
        r = sst.validate_template(
            self._body(signalIds=[66, 88, 55]),
            catalog=catalog_extra,
            manifest_signal_ids={66},  # 88 and 55 not in manifest
            settings=_SETTINGS,
        )
        assert not r.errors
        assert set(r.undecodable_signals) == {88, 55}


# ════════════════════════════════════════════════════════════════════════════
# load_catalog tests
# ════════════════════════════════════════════════════════════════════════════

class TestLoadCatalog:

    def test_single_page(self):
        table = _FakeTable(page_size=100)
        for sid, item in _CATALOG.items():
            table._store[(f"SIG#{sid}", "")] = dict(item)
        result = sst.load_catalog(table)
        assert set(result.keys()) == {66, 99, 77, 88}

    def test_paginated(self):
        """load_catalog follows LastEvaluatedKey across pages."""
        # Build a catalog with 5 items and page_size=2 → 3 pages.
        table = _FakeTable(page_size=2)
        for i in range(1, 6):
            table._store[(f"SIG#{i}", "")] = {"signal_id": i, "data_type": "double"}
        result = sst.load_catalog(table)
        assert len(result) == 5

    def test_empty_catalog(self):
        table = _FakeTable()
        result = sst.load_catalog(table)
        assert result == {}


# ════════════════════════════════════════════════════════════════════════════
# load_manifest_signal_ids tests
# ════════════════════════════════════════════════════════════════════════════

class _FakeDecoderTable(_FakeTable):
    """Decoder table uses plain "pk"/"sk" — same as _FakeTable. Subclassed for naming clarity."""
    pass


class TestLoadManifestSignalIds:

    def _make_decoder_table(self, manifest_name: str, sync_id: str, signal_ids: list[int]):
        t = _FakeDecoderTable(page_size=100)
        # Hop 1 item.
        t._store[(f"DECODER#{manifest_name}#1", "CURRENT_BUILD")] = {
            "pk": f"DECODER#{manifest_name}#1",
            "sk": "CURRENT_BUILD",
            "syncId": sync_id,
        }
        # Hop 2 item.
        t._store[(f"DECODER#{sync_id}#1", "MANIFEST")] = {
            "pk": f"DECODER#{sync_id}#1",
            "sk": "MANIFEST",
            "signalIds": signal_ids,
        }
        return t

    def test_happy_path(self):
        t = self._make_decoder_table("meridian-azimuth-v1", "sync-abc", [66, 77, 88])
        result = sst.load_manifest_signal_ids(t, "meridian-azimuth-v1")
        assert result == {66, 77, 88}

    def test_missing_hop1(self):
        t = _FakeDecoderTable(page_size=100)
        result = sst.load_manifest_signal_ids(t, "meridian-azimuth-v1")
        assert result is None

    def test_missing_hop2(self):
        t = _FakeDecoderTable(page_size=100)
        t._store[("DECODER#meridian-azimuth-v1#1", "CURRENT_BUILD")] = {
            "pk": "DECODER#meridian-azimuth-v1#1",
            "sk": "CURRENT_BUILD",
            "syncId": "sync-xyz",
        }
        result = sst.load_manifest_signal_ids(t, "meridian-azimuth-v1")
        assert result is None


# ════════════════════════════════════════════════════════════════════════════
# def_item and assign_item tests
# ════════════════════════════════════════════════════════════════════════════

class TestItemBuilders:

    def test_def_item_shape(self):
        item = sst.def_item(
            name="vehicle-status",
            signal_ids=[66, 77],
            owner="admin",
            created_at="2026-12-01T00:00:00Z",
            description="A test template",
        )
        assert item[TEMPLATES_PK] == "TEMPLATE#vehicle-status"
        assert item[TEMPLATES_SK] == DEF_SK
        assert item[F_NAME] == "vehicle-status"
        # Numbers stored as Decimal.
        assert all(isinstance(x, Decimal) for x in item[F_SIGNAL_IDS])
        assert list(item[F_SIGNAL_IDS]) == [Decimal(66), Decimal(77)]

    def test_def_item_no_description(self):
        item = sst.def_item(
            name="x",
            signal_ids=[66],
            owner="u",
            created_at="2026-12-01T00:00:00Z",
        )
        assert "description" not in item

    def test_assign_item_shape(self):
        item = sst.assign_item(
            name="vehicle-status",
            vehicle_id="VEH-1",
            vin="1HGCM82633A004352",
            strategy={"periodic": {"periodMs": 5000}},
            assigned_by="admin",
            assigned_at="2026-12-01T00:00:00Z",
        )
        assert item[TEMPLATES_PK] == "TEMPLATE#vehicle-status"
        assert item[TEMPLATES_SK] == "ASSIGN#VEH-1"
        assert item[F_VEHICLE_ID] == "VEH-1"
        assert item[F_VIN] == "1HGCM82633A004352"
        assert item[F_STRATEGY] == {"periodic": {"periodMs": 5000}}


# ════════════════════════════════════════════════════════════════════════════
# put_template / update_template tests
# ════════════════════════════════════════════════════════════════════════════

class TestPutTemplate:

    def _item(self, name="tpl-a"):
        return sst.def_item(
            name=name,
            signal_ids=[66],
            owner="admin",
            created_at="2026-12-01T00:00:00Z",
        )

    def test_put_new_succeeds(self):
        table = _FakeTable()
        sst.put_template(table, self._item())
        assert table.get_item(Key={TEMPLATES_PK: "TEMPLATE#tpl-a", TEMPLATES_SK: DEF_SK})["Item"]

    def test_put_template_duplicate_raises(self):
        """M4: attribute_not_exists enforced — duplicate create must raise."""
        table = _FakeTable()
        sst.put_template(table, self._item())
        with pytest.raises(ClientError) as exc_info:
            sst.put_template(table, self._item())
        assert "ConditionalCheckFailed" in str(exc_info.value)

    def test_update_existing_succeeds(self):
        table = _FakeTable()
        sst.put_template(table, self._item())
        sst.update_template(
            table,
            name="tpl-a",
            updates={},
            updated_at="2026-12-02T00:00:00Z",
        )

    def test_update_missing_raises(self):
        """update_template raises when the item doesn't exist."""
        table = _FakeTable()
        with pytest.raises(ClientError) as exc_info:
            sst.update_template(
                table,
                name="nonexistent",
                updates={},
                updated_at="2026-12-02T00:00:00Z",
            )
        assert "ConditionalCheckFailed" in str(exc_info.value)

    def test_update_sets_updated_at(self):
        table = _FakeTable()
        sst.put_template(table, self._item())
        sst.update_template(
            table,
            name="tpl-a",
            updates={},
            updated_at="2026-12-02T00:00:00Z",
            signal_ids_changed=True,
        )
        resp = table.get_item(Key={TEMPLATES_PK: "TEMPLATE#tpl-a", TEMPLATES_SK: DEF_SK})
        item = resp["Item"]
        assert item.get("updatedAt") == "2026-12-02T00:00:00Z"
        assert item.get("contentUpdatedAt") == "2026-12-02T00:00:00Z"


# ════════════════════════════════════════════════════════════════════════════
# list_templates / get_template tests
# ════════════════════════════════════════════════════════════════════════════

class TestListGet:

    def _seed_templates(self, table: _FakeTable, names: list[str]) -> None:
        for n in names:
            item = sst.def_item(
                name=n, signal_ids=[66], owner="admin",
                created_at="2026-12-01T00:00:00Z",
            )
            table._store[table._pk_sk(item)] = item

    def test_list_returns_all_defs(self):
        table = _FakeTable(page_size=2)
        self._seed_templates(table, ["a", "b", "c"])
        # Seed ASSIGN rows beside the DEFs; list must return only the DEFs.
        for name in ["a", "b"]:
            item = sst.assign_item(
                name=name,
                vehicle_id=f"VEH-{name}",
                vin=f"VIN-{name}",
                strategy={"periodic": {"periodMs": 5000}},
                assigned_by="admin",
                assigned_at="2026-12-01T00:00:00Z",
            )
            table._store[table._pk_sk(item)] = item
        result = sst.list_templates(table)
        names = {r[F_NAME] for r in result}
        assert names == {"a", "b", "c"}, \
            "list_templates must return only DEF rows, not ASSIGN rows (M5 mutant guard)"
        assert len(result) == 3, \
            "ASSIGN rows must not appear in list_templates output (M5 mutant guard)"

    def test_list_returns_plain_ints(self):
        table = _FakeTable()
        self._seed_templates(table, ["x"])
        result = sst.list_templates(table)
        assert result
        for sid in result[0][F_SIGNAL_IDS]:
            assert isinstance(sid, int)

    def test_get_existing(self):
        table = _FakeTable()
        self._seed_templates(table, ["tpl-a"])
        item = sst.get_template(table, "tpl-a")
        assert item is not None
        assert item[F_NAME] == "tpl-a"

    def test_get_missing(self):
        table = _FakeTable()
        assert sst.get_template(table, "ghost") is None


# ════════════════════════════════════════════════════════════════════════════
# list_assignments tests (paginated) — M5
# ════════════════════════════════════════════════════════════════════════════

class TestListAssignments:

    def _seed_assignments(self, table: _FakeTable, name: str, vehicle_ids: list[str]) -> None:
        for vid in vehicle_ids:
            item = sst.assign_item(
                name=name,
                vehicle_id=vid,
                vin=f"VIN-{vid}",
                strategy={"periodic": {"periodMs": 5000}},
                assigned_by="admin",
                assigned_at="2026-12-01T00:00:00Z",
            )
            table._store[table._pk_sk(item)] = item

    def test_list_assignments_paginated(self):
        """M5: single-page read — a template with 5 assignments and page_size=2
        must return all 5 (3 pages needed)."""
        table = _FakeTable(page_size=2)
        self._seed_assignments(table, "tpl-a", ["V1", "V2", "V3", "V4", "V5"])
        result = sst.list_assignments(table, "tpl-a")
        assert len(result) == 5

    def test_list_assignments_empty(self):
        table = _FakeTable()
        result = sst.list_assignments(table, "no-template")
        assert result == []

    def test_list_assignments_only_own_template(self):
        """Assignments for other templates are not returned."""
        table = _FakeTable(page_size=100)
        self._seed_assignments(table, "tpl-a", ["V1"])
        self._seed_assignments(table, "tpl-b", ["V2"])
        result = sst.list_assignments(table, "tpl-a")
        vids = {r[F_VEHICLE_ID] for r in result}
        assert "V1" in vids
        assert "V2" not in vids


# ════════════════════════════════════════════════════════════════════════════
# put_assignment / delete_assignment / delete_template_and_assignments
# ════════════════════════════════════════════════════════════════════════════

class TestAssignmentMutations:

    def test_put_and_delete_assignment(self):
        table = _FakeTable()
        item = sst.assign_item(
            name="tpl-x",
            vehicle_id="V-1",
            vin="VIN-1",
            strategy={"onChange": {}},
            assigned_by="u",
            assigned_at="2026-12-01T00:00:00Z",
        )
        sst.put_assignment(table, item)
        result = sst.list_assignments(table, "tpl-x")
        assert len(result) == 1
        sst.delete_assignment(table, "tpl-x", "V-1")
        assert sst.list_assignments(table, "tpl-x") == []

    def test_delete_template_and_assignments(self):
        """delete_template_and_assignments removes all ASSIGN# rows then the DEF."""
        table = _FakeTable(page_size=2)
        # Seed a DEF.
        def_item = sst.def_item(
            name="tpl-del",
            signal_ids=[66],
            owner="admin",
            created_at="2026-12-01T00:00:00Z",
        )
        table._store[table._pk_sk(def_item)] = def_item
        # Seed 3 assignments.
        for vid in ["V1", "V2", "V3"]:
            a = sst.assign_item(
                name="tpl-del",
                vehicle_id=vid,
                vin=f"VIN-{vid}",
                strategy={"onChange": {}},
                assigned_by="admin",
                assigned_at="2026-12-01T00:00:00Z",
            )
            table._store[table._pk_sk(a)] = a

        sst.delete_template_and_assignments(table, "tpl-del")
        assert sst.get_template(table, "tpl-del") is None
        assert sst.list_assignments(table, "tpl-del") == []

    def test_put_assignment_overwrites(self):
        """put_assignment is unconditional; re-assigning a vehicle updates the row."""
        table = _FakeTable()
        item1 = sst.assign_item(
            name="tpl-y", vehicle_id="V-1", vin="VIN-1",
            strategy={"onChange": {}}, assigned_by="u", assigned_at="T1",
        )
        item2 = sst.assign_item(
            name="tpl-y", vehicle_id="V-1", vin="VIN-1",
            strategy={"periodic": {"periodMs": 5000}}, assigned_by="u", assigned_at="T2",
        )
        sst.put_assignment(table, item1)
        sst.put_assignment(table, item2)
        result = sst.list_assignments(table, "tpl-y")
        assert len(result) == 1
        assert result[0][F_STRATEGY] == {"periodic": {"periodMs": 5000}}


def test_nested_decimals_become_ints() -> None:
    """A strategy map read back from DynamoDB carries Decimals; callers get ints (architect review)."""
    table = _FakeTable()
    item = sst.assign_item(name="tpl-n", vehicle_id="V-1", vin="VIN-1",
                           strategy={"periodic": {"periodMs": Decimal(5000)}},
                           assigned_by="u", assigned_at="2026-12-01T00:00:00Z")
    sst.put_assignment(table, item)
    got = sst.list_assignments(table, "tpl-n")[0]
    period = got[F_STRATEGY]["periodic"]["periodMs"]
    assert period == 5000 and type(period) is int
