#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Export event-catalog seed rows as DynamoDB attribute-value JSON for Flink tests.

Loads EVENTS from seed_event_catalog.py and seed_vsa_demo_events.py without
AWS (boto3 mocked at import, as gen_critical_event_replay_fixtures.py does),
merges them (seed_vsa overrides seed_catalog on same event_id, adds flat_tire),
applies align_event_catalog_signals.py DESIRED field alignment (yes: applied —
the live staging table carries align updates after --apply runs; for json_fields
and op/val/set the align entry wins over the seed row), then writes
DynamoDB attribute-value JSON to
modules/flink/src/test/resources/critical-events/event-catalog-rows.json.

Alignment note: seed rows whose json_fields / threshold_operator / threshold_value
already match DESIRED are unchanged.  Rows with no DESIRED entry keep their seed
values as-is.
"""
from __future__ import annotations

import importlib.util
import json
import sys
import unittest.mock
from decimal import Decimal
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent
_OUT = (_REPO / "modules" / "flink" / "src" / "test" / "resources"
        / "critical-events" / "event-catalog-rows.json")


def _load_module(path: Path) -> object:
    """Load a Python module that imports boto3 at top level, with boto3 mocked.

    Also handles 'from boto3.dynamodb.types import TypeDeserializer, TypeSerializer'
    by injecting a real TypeSerializer/TypeDeserializer under the mocked namespace.
    """
    from boto3.dynamodb.types import TypeDeserializer, TypeSerializer  # real ones

    boto3_mock = unittest.mock.MagicMock()
    ddb_types_mock = unittest.mock.MagicMock()
    ddb_types_mock.TypeSerializer = TypeSerializer
    ddb_types_mock.TypeDeserializer = TypeDeserializer

    with unittest.mock.patch.dict("sys.modules",
                                  {"boto3": boto3_mock,
                                   "boto3.session": boto3_mock.session,
                                   "boto3.dynamodb": unittest.mock.MagicMock(),
                                   "boto3.dynamodb.types": ddb_types_mock}):
        spec = importlib.util.spec_from_file_location(path.stem, path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    return mod


def _merge_rows(catalog_events: list, vsa_events: list) -> dict[str, dict]:
    """Merge rows; seed_vsa overrides seed_catalog on matching event_id."""
    merged: dict[str, dict] = {}
    for ev in catalog_events:
        merged[ev["event_id"]] = dict(ev)
    for ev in vsa_events:
        merged[ev["event_id"]] = dict(ev)
    return merged


def _apply_align(rows: dict[str, dict], desired: dict) -> dict[str, dict]:
    """Apply align_event_catalog_signals DESIRED onto merged rows in-place."""
    for event_id, patch in desired.items():
        if event_id not in rows:
            continue
        row = rows[event_id]
        if "simple" in patch:
            row["json_fields"] = patch["simple"]
        if "op" in patch and patch["op"] is not None:
            row["threshold_operator"] = patch["op"]
        if "val" in patch and patch["val"] is not None:
            row["threshold_value"] = patch["val"]
        if "set" in patch:
            row.update(patch["set"])
    return rows


def _to_ddb_av(value: object) -> dict:
    """Convert a Python value to DynamoDB attribute-value dict (wire format)."""
    if isinstance(value, bool):
        return {"BOOL": value}
    if isinstance(value, (int, float, Decimal)):
        return {"N": str(value)}
    if isinstance(value, str):
        return {"S": value}
    if isinstance(value, (list, tuple)):
        return {"L": [_to_ddb_av(v) for v in value]}
    if isinstance(value, dict):
        return {"M": {k: _to_ddb_av(v) for k, v in value.items()}}
    raise TypeError(f"Unsupported type {type(value)} for value {value!r}")


def _row_to_ddb_item(row: dict) -> dict[str, dict]:
    """Convert a seed-row dict to a DynamoDB attribute-value item."""
    item: dict[str, dict] = {}
    for k, v in row.items():
        if v is None:
            continue
        item[k] = _to_ddb_av(v)
    return item


def main() -> None:
    seed_catalog = _load_module(_REPO / "deployment" / "scripts" / "seed_event_catalog.py")
    seed_vsa = _load_module(_REPO / "deployment" / "scripts" / "seed_vsa_demo_events.py")
    align_mod = _load_module(_REPO / "deployment" / "scripts" / "align_event_catalog_signals.py")

    # seed_event_catalog has both EVENTS and OEM1_EVENTS; include both
    catalog_rows = list(seed_catalog.EVENTS)
    if hasattr(seed_catalog, "OEM1_EVENTS"):
        catalog_rows.extend(seed_catalog.OEM1_EVENTS)

    merged = _merge_rows(catalog_rows, seed_vsa.EVENTS)
    _apply_align(merged, align_mod.DESIRED)

    items = [_row_to_ddb_item(row) for row in
             sorted(merged.values(), key=lambda r: r["event_id"])]

    _OUT.parent.mkdir(parents=True, exist_ok=True)
    _OUT.write_text(json.dumps(items, indent=2, sort_keys=True))
    print(f"Wrote {len(items)} rows → {_OUT}")


if __name__ == "__main__":
    main()
