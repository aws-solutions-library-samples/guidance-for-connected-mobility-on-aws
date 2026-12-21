"""VSS 6.1 value conversion (spec 2026-12-07-vss-6-1-signal-alignment D11, 3D.4 U4a): shared by the tests that pin the
catalog's units and ranges and the event rules' thresholds to ``deployment/config/vss/conversions-6.1.json``.

Reads the conversion file and the VSS 6.1 CSV export. The CSV is not in the repo: ``vss_csv_path()`` returns the
verified build-cache copy, downloading it first if needed (``deployment/scripts/_lib/vss_fetch.py``, prompt 415).
"""
from __future__ import annotations

import csv
import json
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from _lib.vss_fetch import vss_csv_path  # noqa: E402,F401  (re-exported for the tests that read the CSV)

_VSS_DIR = Path(__file__).resolve().parents[2] / "config" / "vss"
CONVERSIONS_PATH = _VSS_DIR / "conversions-6.1.json"

#: VSS data types whose values are whole numbers.
_INTEGER_VSS_TYPES = frozenset({"uint8", "uint16", "uint32", "uint64", "int8", "int16", "int32", "int64"})
_INTEGER_CATALOG_TYPES = frozenset({"integer", "int"})
_UINT32_MAX = 2**32 - 1


def conversions() -> dict:
    """{signal_id: {from_unit, to_unit, factor, offset, new_path, ...}} from conversions-6.1.json."""
    return {str(k): v for k, v in json.loads(CONVERSIONS_PATH.read_text()).items()}


def convert(sid: str, x: float) -> float:
    """a·x + b for signal ``sid`` (exact factor, no rounding)."""
    c = conversions()[str(sid)]
    return c["factor"] * float(x) + c["offset"]


def _vss_types() -> dict:
    with vss_csv_path().open() as fh:
        return {r["Signal"]: r["DataType"] for r in csv.DictReader(fh)}


def _bound(x: float) -> str:
    """A range bound as the seed writes one: a JSON string, without a float's trailing .0."""
    return str(int(x)) if float(x).is_integer() else repr(float(x))


def converted_row(row: dict, vss_types: dict | None = None) -> dict:
    """``row`` (a signal_catalog_seed.json row of a conversion ID) in the VSS unit.

    unit := to_unit (the VSS 6.1 CSV spelling); min/max := a·x + b rounded outward (min down, max up): to an integer
    where the catalog data_type or the VSS data type is an integer type, else to 2 decimals. A uint32 max is capped at
    2**32 - 1 (243: 2,668,768 mi -> 4,294,965,769 m fits). Bounds the row lacks stay absent.
    """
    sid = str(row["signal_id"])
    c = conversions()[sid]
    types = vss_types if vss_types is not None else _vss_types()
    vss_type = types.get(c["new_path"], "")
    integer = row.get("data_type") in _INTEGER_CATALOG_TYPES or vss_type in _INTEGER_VSS_TYPES
    out = dict(row)
    out["unit"] = c["to_unit"]
    for col, rnd in (("min_value", math.floor), ("max_value", math.ceil)):
        if row.get(col) in (None, ""):
            continue
        v = round(c["factor"] * float(row[col]) + c["offset"], 9)  # drop float noise before rounding outward
        v = float(rnd(v)) if integer else rnd(round(v * 100, 6)) / 100
        if col == "max_value" and vss_type == "uint32":
            v = min(v, float(_UINT32_MAX))
        out[col] = _bound(v)
    return out
