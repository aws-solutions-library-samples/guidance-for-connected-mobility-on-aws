#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Re-key and convert the live critical-event rules for the VSS 6.1 units switch (dry run by default).

Spec: ``.kiro/specs/2026-12-07-vss-6-1-signal-alignment`` decisions.md "Critical events' stage-1 rules join the
unit-conversion list (T3.10)". Converts generically from the live rows with two tables, hard-coding no numbers:

* ``config/vss/retired-ids-6.1.json`` ``retired``: retired signal ID -> canonical ID (re-key);
* ``config/vss/conversions-6.1.json``: canonical ID -> ``from_unit``, ``to_unit``, ``factor``, ``offset``.

Per comparison ``<lhs> <op> <number>`` (``op`` one of ``>= <= > <``), joined by ``AND`` or ``OR`` (each comparison
converts on its own, so the joiners and their precedence are kept as written):

* lhs a level of one signal (``signal(x)``, ``last_window_avg(signal(x), w)``, ``prev_last_window_avg(...)``):
  ``number * factor + offset``;
* lhs a difference of two windows of the SAME signal: ``number * factor`` (an offset cancels in a difference);
* a window compared with a window of the SAME signal (``prev_last_window_avg(signal(x), w) > last_window_avg(...)``):
  unchanged (a positive factor plus an offset keeps the order);
* ``signal(x) == 0`` or ``== 1`` where ``x`` is a boolean input (unit exactly ``"bool"``, no catalog unit, valid
  range within [0, 1]; EventRuleValidator step 7, critical events stage 2): unchanged;
* anything else (NOT, parentheses, arithmetic, a reversed comparison, ``==`` on a non-boolean input or against
  another number, two different signals, a raw signal minus a window): ``ConversionError``. The converter refuses;
  it never guesses.
* a row carrying ``car_form`` (critical events stage 2, the FWE car condition): ``ConversionError`` "car_form is not
  converted; write it in VSS units". The converter doesn't rewrite the car condition, so converting the rest of the
  row would leave old-unit numbers in it (VSS review p243 c1 W4).

A signal's thresholds convert only when its input unit is the conversion's ``from_unit``; an input already in the
catalog's VSS unit is left alone; any other unit is refused. ``inputs[].unit`` becomes the catalog seed's unit
string for the canonical ID (``signal_catalog_seed.json``), ``valid_min``/``valid_max`` convert as levels. Window
lengths, ``hold_ms``, ``max_open_ms`` and ``max_interval_ms`` are untouched. ``rule_version`` + 1. A row already
on canonical IDs whose every input unit equals the catalog unit is returned unchanged, with no bump.

Numbers round to 2 decimals: ``test_seed_rows_structural.py`` accepts thresholds within 0.5 and valid ranges
within 2.0 of the tuned ``stage1-rules.vss.json``; 2 decimals is far inside both and never rounds coarser.

The engine (``EventRuleValidator``) refuses a rule whose input unit differs from the catalog's, or that uses a
signal not in its ``inputs[]``; this script exists so the rules match the catalog after the switch.

Usage::

    deployment/.venv/bin/python deployment/scripts/vss_convert_critical_rules.py --stage staging --region us-west-2
    ... --check-against-catalog deployment/scripts/signal_catalog_seed.json   # dry run, offline unit check
    ... --apply --switch-ms <VSS_UNITS_SWITCH_MS>   # conditional PutItem per changed row, via the seeder role

``--apply`` refuses (exit 1, before the backup and before any write) unless the units switch has happened
(security review p185 cycle 1 W1):

1. ``--switch-ms`` is 13 digits, equals ``VSS_UNITS_SWITCH_MS`` in ``deployment/config/<stage>.env`` and is not in
   the future;
2. ``align_event_catalog_signals.check_units(..., "cms-<stage>-event-catalog", "vss")`` passes (D7 step 4.6, the
   aligner, has run; it runs after the 4.5 preflight);
3. every converted row's input units match the LIVE ``cms-<stage>-signal-catalog``.

Then it writes the raw scanned rows to
``deployment/scripts/backups/critical-event-rules-pre-convert-<stage>-<epoch>.json`` and prints the path; a failed
backup exits 1 with nothing written. Restoring rules from that backup is only meaningful together with a signal
catalog rollback: old-unit rules are refused against the VSS catalog. PITR on the table is the last resort.

Exit codes: 0 ok; 1 ``--check-against-catalog`` problems or a precondition (prod confirm, credentials, units switch,
live catalog, backup) failed; 2 bad arguments or any row failed to convert (nothing written); 3 a write or read-back
failed.
"""
from __future__ import annotations

import argparse
import copy
import difflib
import json
import os
import re
import sys
import time
from decimal import Decimal

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import align_event_catalog_signals as _aec  # noqa: E402  (check_units: the event catalog is in VSS units)
import seed_critical_events as _sce  # noqa: E402  (unit_normalise, check_units, seeder role ARN)

_DEPLOYMENT = os.path.dirname(_HERE)
DEFAULT_RETIRED = os.path.join(_DEPLOYMENT, "config", "vss", "retired-ids-6.1.json")
DEFAULT_CONVERSIONS = os.path.join(_DEPLOYMENT, "config", "vss", "conversions-6.1.json")
DEFAULT_VALUE_MAPS = os.path.join(_DEPLOYMENT, "config", "vss", "value-maps-6.1.json")
DEFAULT_CATALOG_SEED = os.path.join(_HERE, "signal_catalog_seed.json")
DEFAULT_ENV_DIR = os.path.join(_DEPLOYMENT, "config")
DEFAULT_BACKUP_DIR = os.path.join(_HERE, "backups")

_STAGE_RE = re.compile(r'^[a-z0-9][a-z0-9-]{0,31}$')
_REGION_RE = re.compile(r'^[a-z]{2}(-[a-z]+)+-\d$')
_RULES_TABLE_FMT = "cms-{stage}-critical-event-rules"
_EVENT_CATALOG_FMT = "cms-{stage}-event-catalog"
_SIGNAL_CATALOG_FMT = "cms-{stage}-signal-catalog"
_SWITCH_MS_RE = re.compile(r"^[1-9][0-9]{12}$")
_ENV_SWITCH_RE = re.compile(r"^\s*VSS_UNITS_SWITCH_MS\s*=(.*)$")
RESTORE_NOTE = ("Restoring rules from the backup is only meaningful together with a signal catalog rollback "
                "(old-unit rules are refused against the VSS catalog).")

DECIMALS = 2

_SIGNAL_RE = re.compile(r"signal\(\s*(\d+)\s*\)")
_LEVEL_RE = re.compile(r"^signal\(\s*(\d+)\s*\)$")
_WINDOW_RE = re.compile(r"^(last_window_avg|prev_last_window_avg)\(\s*signal\(\s*(\d+)\s*\)\s*,\s*(\d+)\s*\)$")
_DIFF_RE = re.compile(r"^(?P<a>[a-z_]+\(\s*signal\(\s*\d+\s*\)\s*,\s*\d+\s*\))\s+-\s+"
                      r"(?P<b>[a-z_]+\(\s*signal\(\s*\d+\s*\)\s*,\s*\d+\s*\))$")
_CMP_RE = re.compile(r"^\s*(?P<lhs>.+?)\s*(?P<op>==|>=|<=|>|<)\s*(?P<num>-?\d+(?:\.\d+)?)\s*$")
_WIN = r"(?:last_window_avg|prev_last_window_avg)\(\s*signal\(\s*\d+\s*\)\s*,\s*\d+\s*\)"
_WCMP_RE = re.compile(rf"^\s*(?P<a>{_WIN})\s*(?P<op>>=|<=|>|<)\s*(?P<b>{_WIN})\s*$")
_AND_SPLIT = re.compile(r"(\s+(?:AND|OR)\s+)")
_BOOL = "bool"  # modes[] marker: a boolean input, compared only as ``signal(x) == 0|1``


class ConversionError(ValueError):
    """A row the converter refuses to convert (unknown shape, unit, or catalog gap)."""


# ── tables ──────────────────────────────────────────────────────────────────────

def load_retired(path=DEFAULT_RETIRED) -> dict:
    with open(path, encoding="utf-8") as fh:
        return {int(k): int(v) for k, v in json.load(fh)["retired"].items()}


def load_conversions(path=DEFAULT_CONVERSIONS) -> dict:
    with open(path, encoding="utf-8") as fh:
        raw = json.load(fh)
    return {int(k): v for k, v in raw.items() if k.isdigit()}


def load_seed_units(path=DEFAULT_CATALOG_SEED) -> dict:
    """{signal_id: set(units)} from a catalog seed JSON (a list of rows; an ID may have several rows)."""
    with open(path, encoding="utf-8") as fh:
        rows = json.load(fh)
    out: dict = {}
    for r in rows:
        sid, unit = r.get("signal_id"), r.get("unit")
        if sid is None or unit is None:
            continue
        out.setdefault(int(sid), set()).add(str(unit))
    return out


def _catalog_unit(catalog_units: dict, sid: int):
    """The catalog's one unit for ``sid``; None if absent; ConversionError if the catalog disagrees with itself."""
    units = catalog_units.get(sid)
    if units is None:
        return None
    if isinstance(units, str):
        return units
    if len(units) != 1:
        raise ConversionError(f"signal {sid}: catalog has several units {sorted(units)}")
    return next(iter(units))


# ── numbers ─────────────────────────────────────────────────────────────────────

def _round(v: float):
    r = round(float(v), DECIMALS)
    if r == 0:
        return 0
    return int(r) if r == int(r) else r


def _fmt(v) -> str:
    """Condition literal the engine's tokeniser accepts: digits, optional '.digits', optional leading '-'."""
    r = _round(v)
    if isinstance(r, int):
        return str(r)
    return f"{r:.{DECIMALS}f}".rstrip("0").rstrip(".")


# ── conversion ──────────────────────────────────────────────────────────────────

def _rekey(sid: int, retired: dict) -> int:
    return retired.get(int(sid), int(sid))


def load_value_mapped(path=DEFAULT_VALUE_MAPS) -> frozenset:
    """Signal IDs whose values the switch maps to strings (``value-maps-6.1.json``; e.g. 271, 140)."""
    with open(path, encoding="utf-8") as fh:
        return frozenset(int(k) for k in json.load(fh) if k.isdigit())


_VALUE_MAPPED = load_value_mapped()


def _bool_input(inp, cat, n_cat) -> bool:
    """A boolean input the engine takes as-is (EventRuleValidator step 7, critical events stage 2): the rule's unit
    is exactly ``"bool"``, the catalog unit normalises to no unit, and the valid range is within [0, 1]. Nothing to
    convert; a numeric signal whose catalog row lacks a unit doesn't pass (its rule unit isn't ``"bool"``), and nor
    does a signal with no catalog row (the engine refuses unknown IDs)."""
    if cat is None or n_cat is not None or inp.get("unit") != "bool":
        return False
    lo, hi = inp.get("valid_min"), inp.get("valid_max")
    return lo is not None and hi is not None and float(lo) >= 0.0 and float(hi) <= 1.0


def _convert_block_inputs(where, inputs, retired, conversions, catalog_units):
    """Return (new_inputs, modes) where modes[canonical_id] = conversion dict to apply, or None (leave)."""
    new_inputs, modes = [], {}
    for inp in inputs:
        sid = _rekey(inp["signal_id"], retired)
        if sid in modes:
            raise ConversionError(f"{where}: signal {sid} declared twice after re-key")
        if sid in _VALUE_MAPPED:
            # After the switch the processor emits a mapped string, which the engine reads as no reading: a rule on it
            # would never fire (security p237 c1 S1). No current row uses one; refuse rather than guess.
            raise ConversionError(f"{where}: signal {sid} is value-mapped at the switch (value-maps-6.1.json)")
        out = dict(inp)
        out["signal_id"] = sid
        unit = inp.get("unit")
        cat = _catalog_unit(catalog_units, sid)
        conv = conversions.get(sid)
        n_unit, n_cat = _sce.unit_normalise(unit), _sce.unit_normalise(cat)
        if conv is None:
            if _bool_input(inp, cat, n_cat):
                modes[sid] = _BOOL
                new_inputs.append(out)
                continue
            if cat is None or n_cat is None or n_unit != n_cat:
                raise ConversionError(
                    f"{where}: signal {sid} has no conversion and unit {unit!r} does not match catalog {cat!r}")
            modes[sid] = None
        else:
            if cat is None or n_cat is None:
                raise ConversionError(f"{where}: signal {sid} has a conversion but no catalog unit")
            if _sce.unit_normalise(conv["to_unit"]) != n_cat:
                raise ConversionError(
                    f"{where}: signal {sid} conversion to {conv['to_unit']!r} but catalog unit is {cat!r}")
            if n_unit == _sce.unit_normalise(conv["from_unit"]):
                if not float(conv["factor"]) > 0:
                    raise ConversionError(f"{where}: signal {sid} factor {conv['factor']} is not positive")
                modes[sid] = conv
                out["unit"] = cat
                for k in ("valid_min", "valid_max"):
                    if k in inp:
                        out[k] = _round(float(inp[k]) * float(conv["factor"]) + float(conv["offset"]))
            elif n_unit == n_cat:
                modes[sid] = None
            else:
                raise ConversionError(
                    f"{where}: signal {sid} unit {unit!r} is neither {conv['from_unit']!r} nor catalog {cat!r}")
        new_inputs.append(out)
    return new_inputs, modes


def _convert_comparison(where, text, retired, modes):
    wm2 = _WCMP_RE.match(text)
    if wm2:
        sa = _rekey(_WINDOW_RE.match(wm2.group("a")).group(2), retired)
        sb = _rekey(_WINDOW_RE.match(wm2.group("b")).group(2), retired)
        if sa != sb:
            raise ConversionError(f"{where}: comparison of two different signals ({sa}, {sb}): {text!r}")
        if sa not in modes:
            raise ConversionError(f"{where}: signal {sa} is used but not in inputs[]")
        if modes[sa] == _BOOL:
            raise ConversionError(f"{where}: window of boolean input {sa}: {text!r}")
        return _SIGNAL_RE.sub(lambda s: f"signal({_rekey(int(s.group(1)), retired)})", text.strip())
    m = _CMP_RE.match(text)
    if not m:
        raise ConversionError(f"{where}: not a '<lhs> <op> <number>' comparison: {text!r}")
    lhs, op, num = m.group("lhs").strip(), m.group("op"), m.group("num")

    lv, wm, dm = _LEVEL_RE.match(lhs), _WINDOW_RE.match(lhs), _DIFF_RE.match(lhs)
    if lv or wm:
        sids, kind = [int((lv or wm).group(1 if lv else 2))], "level"
    elif dm:
        a, b = _WINDOW_RE.match(dm.group("a")), _WINDOW_RE.match(dm.group("b"))
        if not a or not b:
            raise ConversionError(f"{where}: unsupported difference operands: {lhs!r}")
        sa, sb = _rekey(a.group(2), retired), _rekey(b.group(2), retired)
        if sa != sb:
            raise ConversionError(f"{where}: difference of two different signals ({sa}, {sb}): {lhs!r}")
        sids, kind = [int(a.group(2)), int(b.group(2))], "diff"
    else:
        raise ConversionError(f"{where}: unsupported left-hand side: {lhs!r}")

    canon = _rekey(sids[0], retired)
    if canon not in modes:
        raise ConversionError(f"{where}: signal {canon} is used but not in inputs[]")
    new_lhs = _SIGNAL_RE.sub(lambda s: f"signal({_rekey(int(s.group(1)), retired)})", lhs)
    conv = modes[canon]
    is_bool_cmp = op == "==" and bool(lv) and conv == _BOOL and num in ("0", "1")
    if (op == "==" or conv == _BOOL) and not is_bool_cmp:
        raise ConversionError(f"{where}: '==' only as a boolean input == 0 or 1, and a boolean input only that way: "
                              f"{text!r}")
    if conv is None or conv == _BOOL:
        new_num = num
    elif kind == "diff":
        new_num = _fmt(float(num) * float(conv["factor"]))
    else:
        new_num = _fmt(float(num) * float(conv["factor"]) + float(conv["offset"]))
    return f"{new_lhs} {op} {new_num}"


def _convert_condition(where, cond, retired, modes):
    parts = _AND_SPLIT.split(cond)
    out = []
    for i, p in enumerate(parts):
        out.append(p if i % 2 else _convert_comparison(where, p, retired, modes))
    return "".join(out)


def _convert_block(where, block, retired, conversions, catalog_units):
    out = dict(block)
    if "inputs" not in block:
        raise ConversionError(f"{where}: missing inputs[]")
    out["inputs"], modes = _convert_block_inputs(where, block["inputs"], retired, conversions, catalog_units)
    if "condition" in block:
        out["condition"] = _convert_condition(f"{where}.condition", block["condition"], retired, modes)
    if "any_of" in block:
        out["any_of"] = []
        for i, term in enumerate(block["any_of"]):
            t = dict(term)
            t["condition"] = _convert_condition(f"{where}.any_of[{term.get('label', i)}]", term["condition"],
                                                retired, modes)
            out["any_of"].append(t)
    if "clear" in block:
        c = dict(block["clear"])
        if "condition" in c:
            c["condition"] = _convert_condition(f"{where}.clear", c["condition"], retired, modes)
        out["clear"] = c
    return out


def _blocks(row):
    return row["forms"] if "forms" in row else [row]


def already_converted(row, retired, catalog_units) -> bool:
    """True when no retired ID appears anywhere and every input's unit equals the catalog's (VSS) unit."""
    if any(int(s) in retired for s in _SIGNAL_RE.findall(json.dumps(row, ensure_ascii=False))):
        return False
    for block in _blocks(row):
        for inp in block.get("inputs", []):
            sid = int(inp["signal_id"])
            if sid in retired or sid in _VALUE_MAPPED:
                return False
            cat = _catalog_unit(catalog_units, sid)
            n_cat = _sce.unit_normalise(cat)
            if _bool_input(inp, cat, n_cat):
                continue
            if n_cat is None or _sce.unit_normalise(inp.get("unit")) != n_cat:
                return False
    return True


def convert_row(row, retired, conversions, catalog_units=None):
    """Return the converted copy of ``row`` (``rule_version`` + 1), or ``row`` unchanged if already converted.

    ``catalog_units``: {signal_id: unit or set(units)}; defaults to ``signal_catalog_seed.json``.
    Raises ConversionError on anything it can't convert exactly.
    """
    if catalog_units is None:
        catalog_units = load_seed_units()
    retired = {int(k): int(v) for k, v in retired.items()}
    conversions = {int(k): v for k, v in conversions.items()}
    eid = row.get("event_id", "?")
    if "car_form" in row:
        raise ConversionError(f"{eid}: car_form is not converted; write it in VSS units")
    if already_converted(row, retired, catalog_units):
        return copy.deepcopy(row)
    out = copy.deepcopy(row)
    if "forms" in row:
        out["forms"] = [_convert_block(f"{eid}.{f.get('name')}", f, retired, conversions, catalog_units)
                        for f in row["forms"]]
    else:
        out = _convert_block(eid, out, retired, conversions, catalog_units)
    rv = row.get("rule_version")
    if isinstance(rv, bool) or not isinstance(rv, int):
        raise ConversionError(f"{eid}: rule_version {rv!r} is not an integer")
    out["rule_version"] = rv + 1
    return out


# ── DynamoDB ────────────────────────────────────────────────────────────────────

def _to_ddb(v):
    if isinstance(v, bool) or v is None or isinstance(v, (str, int, Decimal)):
        return v
    if isinstance(v, float):
        return Decimal(str(v))
    if isinstance(v, dict):
        return {k: _to_ddb(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_to_ddb(x) for x in v]
    return v


def scan_rules(table) -> list:
    """Every item of the rules table, all pages, strongly consistent."""
    items, kwargs = [], {"ConsistentRead": True}
    while True:
        resp = table.scan(**kwargs)
        items.extend(resp.get("Items", []))
        last = resp.get("LastEvaluatedKey")
        if not last:
            return items
        kwargs["ExclusiveStartKey"] = last


def _merged_item(raw, native, converted):
    """The live item with only the converted attributes replaced (every other attribute kept as stored)."""
    item = dict(raw)
    for k, v in converted.items():
        if native.get(k) != v:
            item[k] = _to_ddb(v)
    return item


def _diff(before, after) -> str:
    a = json.dumps(before, indent=2, sort_keys=True, ensure_ascii=False).splitlines()
    b = json.dumps(after, indent=2, sort_keys=True, ensure_ascii=False).splitlines()
    return "\n".join(difflib.unified_diff(a, b, "live", "converted", lineterm="", n=0))


def check_against_catalog(rows, seed_path) -> list:
    units = load_seed_units(seed_path)
    flat = {sid: next(iter(us)) for sid, us in units.items() if len(us) == 1}
    ambiguous = {sid for sid, us in units.items() if len(us) > 1}
    problems = [f"catalog: signal {sid} has several units {sorted(units[sid])}"
                for sid in sorted({int(i["signal_id"]) for r in rows for i in _sce._all_inputs(r)} & ambiguous)]
    clean_rows = [r for r in rows if not {int(i["signal_id"]) for i in _sce._all_inputs(r)} & ambiguous]
    return problems + _sce.check_units(clean_rows, flat)


def _converted_rows(raws, plan) -> list:
    """Every row as it will be after the run: the converted ones plus the unchanged live ones."""
    return [c for _, _, c in plan] + [_sce._to_native(r) for r in raws if all(r is not p[0] for p in plan)]


def check_switch_ms(switch_ms, stage, env_dir=DEFAULT_ENV_DIR, now_ms=None):
    """None when ``switch_ms`` is the stage's recorded, past units switch; otherwise the reason to refuse."""
    if not switch_ms:
        return "--apply requires --switch-ms <VSS_UNITS_SWITCH_MS> (the D7 step 4 units switch)"
    if not _SWITCH_MS_RE.match(str(switch_ms)):
        return f"--switch-ms {switch_ms!r} is not a 13-digit epoch-millisecond time"
    path = os.path.join(env_dir, f"{stage}.env")
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except OSError as exc:
        return f"cannot read {path}: {exc}"
    values = {m.group(1).strip().strip('"').strip("'") for m in map(_ENV_SWITCH_RE.match, lines) if m}
    if not values:
        return f"{path} has no VSS_UNITS_SWITCH_MS: the units switch has not been recorded"
    if len(values) > 1:
        return f"{path} has several VSS_UNITS_SWITCH_MS values {sorted(values)}"
    recorded = values.pop()
    if recorded != str(switch_ms):
        return f"--switch-ms {switch_ms} != VSS_UNITS_SWITCH_MS {recorded!r} in {path}"
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    if int(switch_ms) > now_ms:
        return f"--switch-ms {switch_ms} is in the future (now {now_ms}): the units switch has not happened"
    return None


def save_backup(raws, stage, backup_dir=DEFAULT_BACKUP_DIR, epoch=None) -> str:
    """Write the raw scanned rule items (native JSON) and return the path. Raises OSError on failure."""
    os.makedirs(backup_dir, exist_ok=True)
    epoch = int(time.time()) if epoch is None else int(epoch)
    path = os.path.join(backup_dir, f"critical-event-rules-pre-convert-{stage}-{epoch}.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump([_sce._to_native(r) for r in raws], fh, indent=2, sort_keys=True, ensure_ascii=False)
        fh.write("\n")
    return path


def run(stage, region, profile=None, apply=False, check_catalog=None, confirm_prod=None, switch_ms=None,
        _session=None, retired=None, conversions=None, catalog_units=None,
        _env_dir=DEFAULT_ENV_DIR, _now_ms=None, _backup_dir=DEFAULT_BACKUP_DIR) -> int:
    import boto3
    from boto3.dynamodb.conditions import Attr
    from botocore.exceptions import ClientError

    retired = load_retired() if retired is None else retired
    conversions = load_conversions() if conversions is None else conversions
    catalog_units = load_seed_units() if catalog_units is None else catalog_units
    table_name = _RULES_TABLE_FMT.format(stage=stage)
    print(f"→ {table_name}, region {region}, profile {profile or '(default)'}, {'apply' if apply else 'dry run'}")

    if apply and stage == "prod" and not confirm_prod:
        print("ERROR: --stage prod --apply requires --confirm-prod <account-id>", file=sys.stderr)
        return 1
    now_ms = int(time.time() * 1000) if _now_ms is None else int(_now_ms)
    if apply:
        reason = check_switch_ms(switch_ms, stage, _env_dir, now_ms)
        if reason:
            print(f"ERROR: {reason}; nothing written.", file=sys.stderr)
            return 1
    session = _session or boto3.Session(profile_name=profile, region_name=region)
    ddb_session = session
    if apply:
        # The table's resource policy denies writes from every principal except the seeder role.
        sts = session.client("sts", region_name=region)
        try:
            account = sts.get_caller_identity()["Account"]
            if stage == "prod" and account != confirm_prod:
                print(f"ERROR: --confirm-prod {confirm_prod!r} != caller account {account!r}", file=sys.stderr)
                return 1
            role_arn = _sce.build_seeder_role_arn(account, stage, region)
            creds = sts.assume_role(RoleArn=role_arn, RoleSessionName="vss-convert-critical-rules")["Credentials"]
        except Exception as exc:  # noqa: BLE001 - report and stop before any write
            print(f"ERROR: seeder role: {exc}", file=sys.stderr)
            return 1
        ddb_session = boto3.Session(aws_access_key_id=creds["AccessKeyId"],
                                    aws_secret_access_key=creds["SecretAccessKey"],
                                    aws_session_token=creds["SessionToken"], region_name=region)
        # Read-only, under the operator session: the aligner (D7 step 4.6) has put the event catalog in VSS units.
        event_catalog = _EVENT_CATALOG_FMT.format(stage=stage)
        try:
            rc = _aec.check_units(session.client("dynamodb", region_name=region), event_catalog, "vss")
        except Exception as exc:  # noqa: BLE001 - a read failure is a refusal
            print(f"ERROR: {event_catalog} check-units vss: {exc}", file=sys.stderr)
            return 1
        if rc != 0:
            print(f"ERROR: {event_catalog} is not in VSS units (run D7 step 4.6, the aligner, first); "
                  "nothing written.", file=sys.stderr)
            return 1
    table = ddb_session.resource("dynamodb", region_name=region).Table(table_name)

    raws = scan_rules(table)
    plan, failures = [], []
    for raw in sorted(raws, key=lambda r: str(r.get("event_id"))):
        native = _sce._to_native(raw)
        eid = native.get("event_id")
        try:
            if not isinstance(native.get("enabled"), bool):
                # The write is conditioned on `enabled` as read (security p237 c2 S1): refuse before the backup.
                raise ConversionError(f"{eid}: enabled is missing or not a boolean")
            converted = convert_row(native, retired, conversions, catalog_units)
        except ConversionError as exc:
            failures.append(str(exc))
            print(f"  [REFUSED] {eid}: {exc}")
            continue
        if converted == native:
            print(f"  [unchanged] {eid}")
        else:
            print(f"  [convert] {eid} rule_version {native.get('rule_version')} -> {converted['rule_version']}")
            print(_diff(native, converted))
            plan.append((raw, native, converted))

    if failures:
        print(f"ERROR: {len(failures)} row(s) failed to convert; nothing written.", file=sys.stderr)
        return 2

    if check_catalog:
        problems = check_against_catalog(_converted_rows(raws, plan), check_catalog)
        for p in problems:
            print(f"  CATALOG: {p}")
        if problems:
            print(f"ERROR: {len(problems)} unit problem(s) against {check_catalog}; nothing written.",
                  file=sys.stderr)
            return 1

    if not apply:
        print(f"DRY RUN: {len(plan)} row(s) to convert; no writes performed")
        return 0

    signal_catalog = _SIGNAL_CATALOG_FMT.format(stage=stage)
    try:
        live_units = _sce.load_catalog_units(
            session.resource("dynamodb", region_name=region).Table(signal_catalog))
    except Exception as exc:  # noqa: BLE001 - a read failure is a refusal
        print(f"ERROR: {signal_catalog}: {exc}; nothing written.", file=sys.stderr)
        return 1
    problems = _sce.check_units(_converted_rows(raws, plan), live_units)
    for p in problems:
        print(f"  LIVE CATALOG: {p}")
    if problems:
        print(f"ERROR: {len(problems)} unit problem(s) against the live {signal_catalog}; nothing written.",
              file=sys.stderr)
        return 1

    try:
        backup = save_backup(raws, stage, _backup_dir, now_ms // 1000)
    except (OSError, TypeError, ValueError) as exc:
        print(f"ERROR: backup failed: {exc}; nothing written.", file=sys.stderr)
        return 1
    print(f"  backup: {backup}")
    print(f"  {RESTORE_NOTE}")

    errors = []
    for raw, native, converted in plan:
        eid = native["event_id"]
        item = _merged_item(raw, native, converted)
        try:
            # rule_version AND enabled as read (security p237 c1 S3): an enable/disable that doesn't bump the
            # version (console, ad-hoc) is not reverted.
            table.put_item(Item=item, ConditionExpression=Attr("rule_version").eq(raw["rule_version"])
                           & Attr("enabled").eq(raw["enabled"]))
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code")
            if code == "ConditionalCheckFailedException":
                errors.append(f"{eid}: changed since it was read (rule_version no longer "
                              f"{native['rule_version']} or enabled no longer {native['enabled']}); not written")
            else:
                errors.append(f"{eid}: put_item failed: {exc}")
            continue
        print(f"  wrote {eid} rule_version {converted['rule_version']}")
        try:
            after = table.get_item(Key={"event_id": eid}, ConsistentRead=True).get("Item")
        except ClientError as exc:
            errors.append(f"{eid}: read-back failed: {exc}")
            continue
        if after is None or _sce._to_native(after) != _sce._to_native(item):
            errors.append(f"{eid}: read-back mismatch")
    for e in errors:
        print(f"FAILED: {e}", file=sys.stderr)
    print(f"Done: {len(plan) - len(errors)} written, {len(errors)} failed.")
    return 3 if errors else 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Convert critical-event rules for the VSS 6.1 units switch "
                                            "(dry run by default).",
                                epilog="--apply writes a backup of the scanned rules first. " + RESTORE_NOTE)
    p.add_argument("--stage", help="Deployment stage, e.g. staging (required)")
    p.add_argument("--region", help="AWS region, e.g. us-west-2 (required)")
    p.add_argument("--profile", default=os.environ.get("AWS_PROFILE"),
                   help="AWS profile (default: AWS_PROFILE env var or none)")
    p.add_argument("--apply", action="store_true", help="Write each changed row (conditional on rule_version)")
    p.add_argument("--confirm-prod", metavar="ACCOUNT_ID", dest="confirm_prod")
    p.add_argument("--switch-ms", metavar="MS", dest="switch_ms",
                   help="With --apply (required): VSS_UNITS_SWITCH_MS from config/<stage>.env; must be in the past")
    p.add_argument("--check-against-catalog", metavar="SEED_JSON", dest="check_catalog",
                   help="After conversion, every input unit must match this catalog seed's unit")
    args = p.parse_args(argv)

    missing = [f for f, v in (("--stage", args.stage), ("--region", args.region)) if not v]
    if missing:
        print(f"error: --stage and --region are required (missing: {' '.join(missing)})", file=sys.stderr)
        return 2
    if not _STAGE_RE.match(args.stage):
        print(f"error: --stage {args.stage!r} is not a stage name (lowercase letters, digits, '-')", file=sys.stderr)
        return 2
    if not _REGION_RE.match(args.region):
        print(f"error: --region {args.region!r} is not an AWS region name", file=sys.stderr)
        return 2
    if not args.apply:
        import readonly_guard  # noqa: PLC0415
        readonly_guard.install_process_guard()
    return run(args.stage, args.region, profile=args.profile, apply=args.apply,
               check_catalog=args.check_catalog, confirm_prod=args.confirm_prod, switch_ms=args.switch_ms)


if __name__ == "__main__":
    sys.exit(main())
