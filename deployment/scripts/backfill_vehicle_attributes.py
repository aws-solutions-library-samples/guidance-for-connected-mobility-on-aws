#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""M1 backfill of the vehicle attributes catalogue (staging).

Spec: `.kiro/specs/2026-12-17-platform-core-modules/spec.md` Design § 10, "Backfill (M1, staging)".

- Model table (`cms-<stage>-model-manifest`, every `MODEL#<name>#<version>` row): `bodyType` and
  `batteryCapacityKwh` for the Meridian models (ICE models get no battery).
- Vehicles table (`cms-<stage>-storage-vehicles`): `inServiceDate` from `startingFacts.inServiceDate`, else
  `purchaseDate`, normalized to `YYYY-MM-DD` (an ISO date-time keeps its date part; anything else is refused and
  counted, never written); `plant`, `buildDate`, `market`, `trim` for the Meridian demo fleet from the seed table
  below. Bench rows (VIN `MRBS*` or `silBench` true) are skipped.

Every value is checked against the catalogue in `shared/contract/platform-contract.json` before it is written.
Each field is its own `UpdateItem` with `attribute_not_exists(<field>)`, so a value already set is kept.
Dry run by default; `--apply` writes.

Usage:
    python3 backfill_vehicle_attributes.py --stage staging                 # dry run, prints counts
    python3 backfill_vehicle_attributes.py --stage staging --apply

Environment overrides: VEHICLES_TABLE_NAME, MODEL_MANIFEST_TABLE_NAME.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
import sys
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from botocore.exceptions import ClientError

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

# Meridian bodyType per model: the values the seeds use today (the starting-facts writer's _MODEL_BODY_TYPE, spec
# 2026-10-22-vehicle-data-consistency § D1 Q2). Copied, not imported: only the startingFacts writers may import that
# module (test_vehicle_producer_write_guard); tests/test_backfill_vehicle_attributes.py pins the two tables equal.
_MODEL_BODY_TYPE: dict = {
    "Windrose": "suv",
    "Trailwind": "suv",
    "Crestwind": "sedan",
    "Zephyr": "van",
    "Azimuth": "sedan",
    "Sirocco": "pickup",
    "Mistral": "sedan",
}

CONTRACT_PATH = os.path.join(_HERE, "..", "..", "shared", "contract", "platform-contract.json")

STATUSES = ("would-write", "written", "kept", "refused", "skipped")
MODEL_FIELDS = ("bodyType", "batteryCapacityKwh")
VEHICLE_FIELDS = ("inServiceDate", "plant", "buildDate", "market", "trim")

# Model-level pack size (kWh): the Standard-trim value of `seed_meridian_fleet.PACK_KWH`, which the seeds write
# today. Azimuth has no seeded pack size (the seed rows are hybrid with no pack, the persona car omits it), so it
# gets none. Sirocco (diesel) and Mistral (gasoline) are ICE: no battery.
_MODEL_BATTERY_KWH: dict[str, int] = {
    "Windrose": 79,
    "Trailwind": 84,
    "Crestwind": 72,
    "Zephyr": 110,
}
_ICE_MODELS = frozenset({"Sirocco", "Mistral"})

# Per-car build values for the Meridian demo fleet (`MRDN*` VINs, make Meridian). Meridian has no assigned WMI,
# so the plant codes are demo codes, not VIN-derived. `buildDate` is derived from the row's model year
# (`<year-1>-10-15`); `trim` falls back to the default when the row has none.
_MERIDIAN_BUILD_SEED: dict[str, dict[str, str]] = {
    "Windrose": {"plant": "MRD-PDX1", "market": "US", "trim": "Standard"},
    "Trailwind": {"plant": "MRD-PDX1", "market": "US", "trim": "Standard"},
    "Crestwind": {"plant": "MRD-PDX2", "market": "US", "trim": "Standard"},
    "Zephyr": {"plant": "MRD-PDX2", "market": "US", "trim": "Standard"},
    "Azimuth": {"plant": "MRD-ATL1", "market": "US", "trim": "Standard"},
    "Sirocco": {"plant": "MRD-ATL1", "market": "US", "trim": "Standard"},
    "Mistral": {"plant": "MRD-ATL2", "market": "US", "trim": "Standard"},
}
_BUILD_DATE_MONTH_DAY = "10-15"

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATETIME_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})T\S+$")


# ── Catalogue ───────────────────────────────────────────────────────────────

def load_catalogue(path: str = CONTRACT_PATH) -> dict[str, dict]:
    """Catalogue attributes by name, from the shared contract (raises if missing)."""
    with open(path, encoding="utf-8") as fh:
        contract = json.load(fh)
    return {a["name"]: a for a in contract["vehicleAttributes"]["attributes"]}


def is_valid_date(value: Any) -> bool:
    """`YYYY-MM-DD` exactly, and a real calendar date."""
    if not isinstance(value, str) or not _DATE_RE.match(value):
        return False
    try:
        _dt.date.fromisoformat(value)
    except ValueError:
        return False
    return True


def check_value(attr: dict, value: Any) -> bool:
    """True when ``value`` satisfies the catalogue entry ``attr`` (type, values, pattern, bounds)."""
    kind = attr["type"]
    if kind == "date":
        return is_valid_date(value)
    if kind == "S":
        if not isinstance(value, str) or not value:
            return False
        if "values" in attr and value not in attr["values"]:
            return False
        if "pattern" in attr and not re.match(attr["pattern"], value):
            return False
        return True
    if kind == "N":
        if isinstance(value, bool):
            return False
        try:
            num = Decimal(str(value))
        except InvalidOperation:
            return False
        if not num.is_finite():
            return False
        lo, hi = attr.get("min"), attr.get("max")
        if lo is not None and (num <= lo if attr.get("minExclusive") else num < lo):
            return False
        if hi is not None and num > hi:
            return False
        if attr.get("integer") and num != num.to_integral_value():
            return False
        return True
    if kind == "BOOL":
        return isinstance(value, bool)
    return False


def normalize_date(raw: Any) -> Optional[str]:
    """`YYYY-MM-DD` as is; an ISO date-time keeps its date part; anything else → None (refused)."""
    if not isinstance(raw, str):
        return None
    if is_valid_date(raw):
        return raw
    m = _DATETIME_RE.match(raw)
    if not m:
        return None
    try:
        _dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return m.group(1) if is_valid_date(m.group(1)) else None


# ── DynamoDB helpers ────────────────────────────────────────────────────────

def _s(av: Optional[dict]) -> Optional[str]:
    return av.get("S") if isinstance(av, dict) else None


def _n(av: Optional[dict]) -> Optional[str]:
    return av.get("N") if isinstance(av, dict) else None


def scan_all(client, **kwargs) -> list[dict]:
    """Every item of a Scan, following `LastEvaluatedKey`."""
    items: list[dict] = []
    while True:
        resp = client.scan(**kwargs)
        items.extend(resp.get("Items", []))
        lek = resp.get("LastEvaluatedKey")
        if not lek:
            return items
        kwargs["ExclusiveStartKey"] = lek


def _to_av(attr: dict, value: Any) -> dict:
    return {"N": str(value)} if attr["type"] == "N" else {"S": value}


class Backfill:
    def __init__(self, client, catalogue: dict[str, dict], apply: bool):
        self.client = client
        self.catalogue = catalogue
        self.apply = apply
        self.counts: dict[str, dict[str, int]] = {}
        for f in MODEL_FIELDS:
            self.counts[f"model.{f}"] = dict.fromkeys(STATUSES, 0)
        for f in VEHICLE_FIELDS:
            self.counts[f"vehicles.{f}"] = dict.fromkeys(STATUSES, 0)

    def _count(self, table: str, field: str, status: str) -> None:
        self.counts[f"{table}.{field}"][status] += 1

    def _write(self, table_label: str, table_name: str, key: dict, key_attr: str, item: dict,
               field: str, value: Any) -> None:
        """One field, one conditional `UpdateItem`. A set value is kept, never replaced."""
        attr = self.catalogue[field]
        if value is None:
            self._count(table_label, field, "skipped")
            return
        if not check_value(attr, value):
            self._count(table_label, field, "refused")
            return
        if field in item:
            self._count(table_label, field, "kept")
            return
        if not self.apply:
            self._count(table_label, field, "would-write")
            return
        try:
            self.client.update_item(
                TableName=table_name,
                Key=key,
                UpdateExpression="SET #f = :v",
                ConditionExpression="attribute_exists(#k) AND attribute_not_exists(#f)",
                ExpressionAttributeNames={"#f": field, "#k": key_attr},
                ExpressionAttributeValues={":v": _to_av(attr, value)},
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                self._count(table_label, field, "kept")
                return
            raise
        self._count(table_label, field, "written")

    # ── model table ──
    def run_models(self, table_name: str) -> None:
        for item in scan_all(self.client, TableName=table_name, ConsistentRead=True):
            pk, sk = _s(item.get("pk")) or "", _s(item.get("sk")) or ""
            parts = pk.split("#")
            if len(parts) != 3 or parts[0] != "MODEL" or sk != f"MODEL#{parts[1]}":
                continue  # not a model version row
            name = parts[1]
            model = name[len("MERIDIAN-"):].title() if name.startswith("MERIDIAN-") else None
            key = {"pk": item["pk"], "sk": item["sk"]}
            if model is None or model not in _MODEL_BODY_TYPE:
                for f in MODEL_FIELDS:
                    self._count("model", f, "skipped")
                continue
            self._write("model", table_name, key, "pk", item, "bodyType", _MODEL_BODY_TYPE[model])
            powertrain = _s(item.get("powertrain")) or ""
            battery = None if (model in _ICE_MODELS or powertrain.startswith("ICE")) else _MODEL_BATTERY_KWH.get(model)
            self._write("model", table_name, key, "pk", item, "batteryCapacityKwh", battery)

    # ── vehicles table ──
    def run_vehicles(self, table_name: str) -> None:
        for item in scan_all(self.client, TableName=table_name):
            vin = _s(item.get("vin")) or _s(item.get("vehicleId")) or ""
            bench = vin.startswith("MRBS") or (item.get("silBench") or {}).get("BOOL") is True
            if bench:
                for f in VEHICLE_FIELDS:
                    self._count("vehicles", f, "skipped")
                continue
            key = {"vehicleId": item["vehicleId"]}

            facts = (item.get("startingFacts") or {}).get("M") or {}
            raw = _s(facts.get("inServiceDate")) or _s(item.get("purchaseDate"))
            if raw is None:
                self._count("vehicles", "inServiceDate", "skipped")
            else:
                date = normalize_date(raw)
                if date is None:
                    self._count("vehicles", "inServiceDate", "refused")
                else:
                    self._write("vehicles", table_name, key, "vehicleId", item, "inServiceDate", date)

            model = _s(item.get("model"))
            seed = _MERIDIAN_BUILD_SEED.get(model or "")
            if not (seed and _s(item.get("make")) == "Meridian" and vin.startswith("MRDN")):
                for f in ("plant", "buildDate", "market", "trim"):
                    self._count("vehicles", f, "skipped")
                continue
            year = _n(item.get("year")) or _s(item.get("year"))
            build_date = None
            if year and year.isdigit():
                build_date = f"{int(year) - 1:04d}-{_BUILD_DATE_MONTH_DAY}"
            self._write("vehicles", table_name, key, "vehicleId", item, "plant", seed["plant"])
            if build_date is None:
                self._count("vehicles", "buildDate", "refused")
            else:
                self._write("vehicles", table_name, key, "vehicleId", item, "buildDate", build_date)
            self._write("vehicles", table_name, key, "vehicleId", item, "market", seed["market"])
            self._write("vehicles", table_name, key, "vehicleId", item, "trim", seed["trim"])

    def report(self, out=sys.stdout) -> None:
        mode = "APPLY" if self.apply else "DRY RUN (no writes)"
        print(f"backfill_vehicle_attributes: {mode}", file=out)
        for name, c in self.counts.items():
            print(f"  {name:<28} " + " ".join(f"{s}={c[s]}" for s in STATUSES), file=out)


def run(client, stage: str, apply: bool, out=sys.stdout, catalogue: Optional[dict] = None) -> Backfill:
    bf = Backfill(client, catalogue or load_catalogue(), apply)
    bf.run_models(os.environ.get("MODEL_MANIFEST_TABLE_NAME") or f"cms-{stage}-model-manifest")
    bf.run_vehicles(os.environ.get("VEHICLES_TABLE_NAME") or f"cms-{stage}-storage-vehicles")
    bf.report(out)
    return bf


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--stage", required=True)
    ap.add_argument("--region", default="us-west-2")
    ap.add_argument("--apply", action="store_true", help="write (default: dry run)")
    args = ap.parse_args(argv)
    import boto3
    client = boto3.client("dynamodb", region_name=args.region)
    run(client, args.stage, args.apply)
    return 0


if __name__ == "__main__":
    sys.exit(main())
