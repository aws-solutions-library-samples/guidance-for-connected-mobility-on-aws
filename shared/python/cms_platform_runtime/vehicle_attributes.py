# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Resolved vehicle attribute view (spec 2026-12-17-platform-core-modules, D12, Design § 10).

``resolve`` joins a vehicle row, its model row and its fleet row into one flat dict keyed by catalogue name. Each
attribute is read from its one home in the catalogue (``stored.table`` and ``stored.field``); legacy copies on the
row (``startingFacts``, ``purchaseDate``, the row-level ``batteryCapacityKwh``, ``vehicleType``, ``fuelType``) are
never read. An attribute with no value, or with a value that fails its catalogue type, is absent: it has no key in
``values`` (never ``None``, never ``""``).

Standard library only, so Lambdas in both repos can bundle it without a layer.
"""
from __future__ import annotations

import datetime as _dt
import json
import math
import re
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable

CONTRACT_PATH = Path(__file__).resolve().parents[2] / "contract" / "platform-contract.json"

TYPE_DROPPED = "VehicleAttributeTypeDropped"
OWNER_TYPE_AMBIGUOUS = "OwnerTypeAmbiguous"

_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ABSENT = object()

MetricHook = Callable[[str, str], None]


def load_catalogue(path: str | Path | None = None) -> dict:
    """The ``vehicleAttributes`` section of the shared contract file."""
    contract = json.loads(Path(path or CONTRACT_PATH).read_text())
    return contract["vehicleAttributes"]


def _section(catalogue: dict) -> dict:
    return catalogue["vehicleAttributes"] if "vehicleAttributes" in catalogue else catalogue


def _field(row: dict | None, dotted: str) -> Any:
    value: Any = row
    for part in dotted.split("."):
        if not isinstance(value, dict) or part not in value:
            return _ABSENT
        value = value[part]
    return value


def _number(value: Any, spec: dict) -> Any:
    if isinstance(value, bool):
        return _ABSENT
    if isinstance(value, str) and spec.get("acceptDigitString") and re.fullmatch(r"[0-9]+", value):
        value = int(value)
    if isinstance(value, Decimal):
        if not value.is_finite():
            return _ABSENT
        value = int(value) if value == value.to_integral_value() else float(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            return _ABSENT
        if value.is_integer():
            value = int(value)
    elif not isinstance(value, int):
        return _ABSENT
    if spec.get("integer") and not isinstance(value, int):
        return _ABSENT
    low, high = spec.get("min"), spec.get("max")
    if low is not None and (value <= low if spec.get("minExclusive") else value < low):
        return _ABSENT
    if high is not None and value > high:
        return _ABSENT
    return value


def _string(value: Any, spec: dict) -> Any:
    if not isinstance(value, str):
        return _ABSENT
    values, pattern = spec.get("values"), spec.get("pattern")
    if values is not None and value not in values:
        return _ABSENT
    if pattern is not None and not re.fullmatch(pattern, value):
        return _ABSENT
    return value


def _date(value: Any) -> Any:
    if not isinstance(value, str) or not _DATE.match(value):
        return _ABSENT
    try:
        _dt.date.fromisoformat(value)
    except ValueError:
        return _ABSENT
    return value


def _typed(value: Any, spec: dict) -> Any:
    kind = spec["type"]
    if kind == "N":
        return _number(value, spec)
    if kind == "BOOL":
        return value if isinstance(value, bool) else _ABSENT
    if kind == "date":
        return _date(value)
    return _string(value, spec)


def _blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def owner_type_of(raw: Any, read_map: dict) -> tuple[str | None, bool]:
    """``(ownerType or None, ambiguous)`` for a raw ``attributes.fleetType`` value (D12)."""
    if _blank(raw) or not isinstance(raw, str):
        return None, False
    exact = read_map["exact"]
    if raw in exact:
        return exact[raw], False
    target = read_map["ambiguousOf"]
    if "".join(raw.split()).lower() == target:
        return None, True
    return read_map["otherNonBlank"], False


def resolve(vehicle: dict, model: dict | None, fleet: dict | None, catalogue: dict, *,
            metric: MetricHook | None = None) -> dict:
    """``{"values": {name: value}, "source": {name: "row" | "model" | "fleet"}, "catalogueVersion": str}``.

    ``catalogue`` is the contract's ``vehicleAttributes`` section (or the whole contract). ``metric(name,
    attribute)`` is called once per ``VehicleAttributeTypeDropped`` and ``OwnerTypeAmbiguous`` case so the caller can
    emit EMF; the function itself has no side effects.
    """
    section = _section(catalogue)
    emit = metric or (lambda _name, _attr: None)
    rows = {"vehicles": vehicle or {}, "model": model, "fleet": fleet}
    sources = {"vehicles": "row", "model": "model", "fleet": "fleet"}
    values: dict[str, Any] = {}
    source: dict[str, str] = {}

    specs = section["attributes"]
    # Trim first: a model attribute with a trim override reads the car's resolved trim.
    order = sorted(specs, key=lambda s: s["kind"] == "model")
    for spec in order:
        name, table = spec["name"], spec["stored"]["table"]
        row = rows[table]
        if row is None:
            continue
        raw = _field(row, spec["stored"]["field"])

        if spec.get("readMap"):
            if raw is _ABSENT:
                continue
            owner, ambiguous = owner_type_of(raw, section[spec["readMap"]])
            if ambiguous:
                emit(OWNER_TYPE_AMBIGUOUS, name)
            if owner is not None:
                values[name] = owner
                source[name] = sources[table]
            continue

        if spec.get("trimOverride") and "trim" in values:
            # "trims.{trim}.<leaf>", looked up by key so a trim code with a dot ("2.0T") still resolves.
            container, _, leaf = spec["trimOverride"].split(".", 2)
            trims = row.get(container)
            entry = trims.get(values["trim"]) if isinstance(trims, dict) else None
            override = entry.get(leaf, _ABSENT) if isinstance(entry, dict) else _ABSENT
            if override is not _ABSENT and not _blank(override):
                typed = _typed(override, spec)
                if typed is not _ABSENT:
                    values[name], source[name] = typed, sources[table]
                    continue
                emit(TYPE_DROPPED, name)

        if raw is _ABSENT or _blank(raw):
            continue
        typed = _typed(raw, spec)
        if typed is _ABSENT:
            if not spec.get("otherValuesAbsent"):
                emit(TYPE_DROPPED, name)
            continue
        values[name], source[name] = typed, sources[table]

    for family in section.get("families", []):
        row = rows[family["stored"]["table"]]
        members = _field(row, family["stored"]["field"]) if row is not None else _ABSENT
        if not isinstance(members, dict):
            if members is not _ABSENT and members is not None:
                emit(TYPE_DROPPED, family["name"])
            continue
        for key, raw in sorted(members.items()):
            name = f"{family['name']}.{key}"
            if _blank(raw):
                continue
            if not isinstance(key, str) or not re.fullmatch(family["keyPattern"], key):
                # The raw key failed its pattern, so it is unbounded and untrusted: count it under the family name.
                emit(TYPE_DROPPED, family["name"])
                continue
            if not isinstance(raw, str) or not re.fullmatch(family["valuePattern"], raw):
                emit(TYPE_DROPPED, name)
                continue
            values[name], source[name] = raw, sources[family["stored"]["table"]]

    return {"values": values, "source": source, "catalogueVersion": section["catalogueVersion"]}
