# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Candidate decoder rows, built in memory from the checked-in definitions.

Spec ``.kiro/specs/2026-12-07-retire-cms-fleet-model`` D4, D12, D14 (task T1.2). These rows replace the copy of the
retired baseline partition that each Meridian model's rows were made from (FWE parity 2c D4). Each model's
rows are a ``fwe_model_manifest_content.signal_set`` filter of :func:`candidate_rows`.

The rows are exactly what the three seeders of that partition write for the same catalog:

1. ``seed_decoder_and_campaign.seed_decoder_manifest()``: one CAN row per DBC signal (``cms-fleet.dbc``) not in its
   ``_NOT_DECODED``, FQNs from its ``_SIGNAL_FQN``. That module calls STS on import, so both are read from the
   source file here.
2. ``seed_diag_fault_signals.plan()``: frame 457 (300-323) and ``Vehicle.MultiRisingEdgeTrigger`` (324).
3. ``seed_edge_interface_signals.plan()``: OBD PIDs (1000+PID), SOME/IP sensors and actuators (1300-1337) and
   ``Vehicle.CMS.StoredDataUploadRequest`` (1350).

Rows 300-323 and 1350 come from both (1) and (2)/(3). Their decoded payloads are equal (asserted here), but the JSON
differs (``"factor": 1`` from the DBC, ``1.0`` from the other two), and staging holds the (2)/(3) bytes, so those win
(decisions.md 2026-12-09 20:16Z).

No FQN literal lives in this module: renaming a path in one of the seeders' tables reaches these rows unchanged (D14).

Public API::

    candidate_rows(catalog_ids) -> list[dict]     rows without pk / decoderManifestName (the caller sets both)
    model_partition_rows(session, stage, region, config) -> list[dict]  rows of every configured model partition
    scan_catalog(table) -> list[dict]             every signal-catalog item (paginated Scan)
    catalog_ids(catalog) -> dict                  {vss_path: signal_id}; a path with two IDs maps to None
    dbc_signal_fqn(path=None) -> dict             seed_decoder_and_campaign._SIGNAL_FQN, read from source
    dbc_not_decoded(path=None) -> frozenset       seed_decoder_and_campaign._NOT_DECODED, read from source
    load_can_signals(dbc_path=None, signal_fqn=None, not_decoded=None) -> list[tuple]
    load_conversions(path=None) -> dict           {signal_id: (a, b)} from conversions-6.1.json (x -> a*x + b)
    load_retired(path=None) -> dict               {retired_id: canonical_id} from retired-ids-6.1.json
    conversion_for(signal_id, conversions, retired) -> (a, b) | None   the canonical ID's conversion
    converted_scaling(factor, offset, a, b)       (factor*a, offset*a + b)
    dbc_scaling_by_location(dbc_path=None) -> dict  {(frame_id, start_bit, length): (factor, offset)} from the DBC

Units (spec 2026-12-07-vss-6-1-signal-alignment D11 "At the source", T3.10): a CAN row whose signal ID has an entry
in ``deployment/config/vss/conversions-6.1.json`` carries the converted factor and offset, so the decoder emits the
VSS 6.1 unit while the CAN bits, the simulator's frames and the FWE agent stay as they are: for x -> a*x + b,
physical = raw * (factor*a) + (offset*a + b). The ID is the one the row is written under (after D10's merges and
``decoder_from``); a retired ID would be converted with its canonical ID's entry, as the readers convert
(review g3d4a W3). OBD and SOME/IP rows have no entry and are not converted. FWE's decoder carries no min/max, so
there is no range to convert; the converted values stay in FLOAT64.
"""
from __future__ import annotations

import ast
import base64
import json
import os
import sys
from typing import Dict, List, Optional

_SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # deployment/scripts
_REPO_ROOT = os.path.dirname(os.path.dirname(_SCRIPTS))
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

DBC_PATH = os.path.join(_REPO_ROOT, "services", "simulation", "can", "cms-fleet.dbc")
DBC_SEEDER_PATH = os.path.join(_SCRIPTS, "seed_decoder_and_campaign.py")
CONVERSIONS_PATH = os.path.join(_REPO_ROOT, "deployment", "config", "vss", "conversions-6.1.json")

DECODER_VERSION = "1"
_CAN_INTERFACE_ID = "1"
_PREFIX = "SIGNAL_DECODER#"
_CALLER_KEYS = ("pk", "decoderManifestName")   # set by the caller for each model's partition


class CandidateRowsError(ValueError):
    """The definitions or the catalog can't give a consistent row set. Nothing should be written."""


def _seeder_assignment(name: str, path: Optional[str]):
    """The value node of the one top-level ``<name> = ...`` in ``seed_decoder_and_campaign.py``."""
    path = path or DBC_SEEDER_PATH
    with open(path, encoding="utf-8") as fh:
        tree = ast.parse(fh.read(), filename=path)
    values = []
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        else:
            continue
        if any(isinstance(t, ast.Name) and t.id == name for t in targets):
            values.append(node.value)
    if len(values) != 1:
        raise CandidateRowsError(f"{path}: expected one top-level {name} assignment, found {len(values)}")
    return path, values


def dbc_not_decoded(path: Optional[str] = None) -> frozenset:
    """``_NOT_DECODED`` from ``seed_decoder_and_campaign.py``: DBC signals that get no decoder row (spec
    2026-12-07-vss-6-1-signal-alignment D10: the other DBC signal of a merged ID, or ``decoder_from``'s replaced one)."""
    path, values = _seeder_assignment("_NOT_DECODED", path)
    node = values[0]
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "frozenset"
            and len(node.args) == 1 and not node.keywords):
        raise CandidateRowsError(f"{path}: _NOT_DECODED must be frozenset({{...}})")
    try:
        names = ast.literal_eval(node.args[0])
    except ValueError as exc:
        raise CandidateRowsError(f"{path}: _NOT_DECODED is not a literal set ({exc})") from None
    if not isinstance(names, set) or not all(isinstance(n, str) for n in names):
        raise CandidateRowsError(f"{path}: _NOT_DECODED must hold DBC signal names")
    return frozenset(names)


def dbc_signal_fqn(path: Optional[str] = None) -> Dict[str, str]:
    """``_SIGNAL_FQN`` from ``seed_decoder_and_campaign.py``, read with ``ast`` (importing the module calls STS)."""
    path, values = _seeder_assignment("_SIGNAL_FQN", path)
    try:
        table = ast.literal_eval(values[0])
    except ValueError as exc:
        raise CandidateRowsError(f"{path}: _SIGNAL_FQN is not a literal dict ({exc})") from None
    if not isinstance(table, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in table.items()):
        raise CandidateRowsError(f"{path}: _SIGNAL_FQN must map DBC signal names to FQN strings")
    return table


def load_can_signals(dbc_path: Optional[str] = None, signal_fqn: Optional[Dict[str, str]] = None,
                     not_decoded: Optional[frozenset] = None) -> list:
    """The tuples ``seed_decoder_and_campaign.load_can_signals()`` returns, in the same order.

    ``(fqn, frame_id, start_bit, length, scale, offset, is_signed, False)`` per DBC signal not in ``_NOT_DECODED``,
    sorted by FQN; a signal the FQN table lacks gets ``Vehicle.Unknown.<name>``, as there (``candidate_rows`` then
    refuses it: no catalog ID).
    """
    import cantools  # noqa: PLC0415  (deployment venv)

    fqns = dbc_signal_fqn() if signal_fqn is None else signal_fqn
    skip = dbc_not_decoded() if not_decoded is None else not_decoded
    db = cantools.database.load_file(dbc_path or DBC_PATH)
    signals = []
    for msg in db.messages:
        for sig in msg.signals:
            if sig.name in skip:
                continue
            fqn = fqns.get(sig.name, f"Vehicle.Unknown.{sig.name}")
            signals.append((fqn, msg.frame_id, sig.start, sig.length, sig.scale, sig.offset, sig.is_signed, False))
    return sorted(signals, key=lambda s: s[0])


def load_conversions(path: Optional[str] = None) -> Dict[int, tuple]:
    """``{signal_id: (a, b)}`` from ``conversions-6.1.json`` (each ID's value x becomes a*x + b).

    Raises :class:`CandidateRowsError` when an ID isn't a non-negative integer or a factor/offset isn't a finite
    number (a zero factor too: it would erase the signal).
    """
    import math  # noqa: PLC0415

    path = path or CONVERSIONS_PATH
    with open(path, encoding="utf-8") as fh:
        table = json.load(fh)
    if not isinstance(table, dict):
        raise CandidateRowsError(f"{path}: expected an object keyed by signal ID")
    out: Dict[int, tuple] = {}
    for key, entry in table.items():
        if not (isinstance(key, str) and key.isdigit()) or not isinstance(entry, dict):
            raise CandidateRowsError(f"{path}: bad entry {key!r}")
        a, b = entry.get("factor"), entry.get("offset")
        if not all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in (a, b)) \
                or a == 0:
            raise CandidateRowsError(f"{path}: {key}: factor/offset must be finite numbers, factor non-zero")
        out[int(key)] = (float(a), float(b))
    return out


def load_retired(path: Optional[str] = None) -> Dict[int, int]:
    """``{retired_id: canonical_id}`` from ``retired-ids-6.1.json`` (validated by ``vss_paths.load_retired_ids``)."""
    from _lib import vss_paths  # noqa: PLC0415

    return {int(k): int(v) for k, v in vss_paths.load_retired_ids(path).items()}


def conversion_for(signal_id, conversions: Dict[int, tuple], retired: Dict[int, int]) -> Optional[tuple]:
    """The ``(a, b)`` the readers apply to ``signal_id``: its canonical ID's conversion (review g3d4a W3).

    Readers convert by canonical ID, so a retired ID (e.g. 50 -> 257) is judged and converted with its canonical's
    entry; keying by the row's own ID would leave 50's °F under 257 read as °C.
    """
    if signal_id is None:
        return None
    return conversions.get(retired.get(signal_id, signal_id))


def converted_scaling(factor, offset, a: float, b: float) -> tuple:
    """The decoder factor/offset that emit a*x + b where the DBC's emit x: (factor*a, offset*a + b)."""
    return factor * a, offset * a + b


def dbc_scaling_by_location(dbc_path: Optional[str] = None) -> Dict[tuple, tuple]:
    """``{(frame_id, start_bit, length): (factor, offset)}`` for every DBC signal (the unconverted scaling).

    Raises :class:`CandidateRowsError` when two DBC signals share a location with different scaling.
    """
    import cantools  # noqa: PLC0415

    db = cantools.database.load_file(dbc_path or DBC_PATH)
    out: Dict[tuple, tuple] = {}
    for msg in db.messages:
        for sig in msg.signals:
            loc = (msg.frame_id, sig.start, sig.length)
            scaling = (sig.scale, sig.offset)
            if out.setdefault(loc, scaling) != scaling:
                raise CandidateRowsError(f"two DBC signals at frame {loc[0]} bit {loc[1]} scale differently")
    return out


def _encode(params: dict) -> str:
    import zstandard  # noqa: PLC0415

    return base64.b64encode(zstandard.ZstdCompressor().compress(json.dumps(params).encode())).decode()


def _decode(row: dict):
    raw = row.get("signalDecoderPayload")
    if raw is None:
        return None
    import zstandard  # noqa: PLC0415

    data = base64.b64decode(raw) if isinstance(raw, str) else bytes(raw)
    return json.loads(zstandard.ZstdDecompressor().decompress(data))


def _same_content(a: dict, b: dict) -> bool:
    """Equal rows, payloads compared decoded (``1 == 1.0``)."""
    if set(a) != set(b):
        return False
    return all((_decode(a) == _decode(b)) if k == "signalDecoderPayload" else a[k] == b[k] for k in a)


#: Public name for seeds comparing an existing DynamoDB row with a candidate row (review g1 W2: compare decoded).
same_content = _same_content


def _dbc_rows(catalog_ids: dict) -> Dict[str, dict]:
    """The SIGNAL_DECODER# items ``seed_decoder_manifest()`` writes, keyed by ``sk`` (``sorted(CAN_SIGNALS)`` order).

    A row whose signal ID has a conversion entry gets the converted factor/offset (module docstring, "Units"). A
    retired ID uses its canonical ID's entry (:func:`conversion_for`), as the readers do.
    """
    conversions = load_conversions()
    retired = load_retired()
    rows: Dict[str, dict] = {}
    for fqn, msg_id, start_bit, length, factor, offset, is_signed, is_big_endian in sorted(load_can_signals()):
        sk = f"{_PREFIX}{fqn}"
        if sk in rows:
            raise CandidateRowsError(f"two DBC signals map to {fqn}")
        signal_id = catalog_ids.get(fqn)
        conv = conversion_for(signal_id, conversions, retired)
        if conv is not None:
            factor, offset = converted_scaling(factor, offset, *conv)
        rows[sk] = {
            "sk": sk,
            "decoderManifestVersion": DECODER_VERSION,
            "fullyQualifiedName": fqn,
            "signalId": signal_id,
            "interfaceId": _CAN_INTERFACE_ID,
            "signalDecoderType": "CAN_SIGNAL_DECODER",
            "signalDecoderPayloadType": "COMPRESSED_ZSTD",
            "signalDecoderPayload": _encode({
                "messageId": msg_id,
                "startBit": start_bit,
                "length": length,
                "factor": factor,
                "offset": offset,
                "isSigned": is_signed,
                "isBigEndian": is_big_endian,
            }),
        }
    return rows


def _planned_rows(catalog_ids: dict, dbc_rows: List[dict]) -> List[dict]:
    """The decoder items of the diag and edge seeders' plans (their own refusals apply).

    ``dbc_rows`` goes in as the "existing rows" both plans check, so their refusal of a signal ID that another row
    already uses under a different name still runs (review g1 S4).
    """
    import seed_diag_fault_signals  # noqa: PLC0415
    import seed_edge_interface_signals  # noqa: PLC0415

    items = (seed_diag_fault_signals.plan(catalog_ids, dbc_rows)
             + seed_edge_interface_signals.plan(dbc_rows, catalog_ids))
    return [item for kind, _key, item in items if kind == "decoder"]


def dbc_rows(catalog_ids: dict) -> List[dict]:
    """The DBC SIGNAL_DECODER# rows (no ``pk``, no ``decoderManifestName``) that have a catalog signal ID, sorted by ``sk``.

    For the diag and edge seeders' ``signal_set()`` candidates on a deploy whose model partitions have no rows yet
    (a fresh deploy). Unlike :func:`candidate_rows` it doesn't need the catalog to hold the seeders' own rows.
    """
    return sorted((r for r in _dbc_rows(catalog_ids).values() if r["signalId"] is not None), key=lambda r: r["sk"])


def model_partition_rows(session, stage: str, region: str, config: dict) -> List[dict]:
    """Every SIGNAL_DECODER# row under each configured model's ``DECODER#<decoderManifestRef>#1`` partition.

    ``config`` is ``fwe_model_manifest_content.load_config()``. One query per distinct ``decoderManifestRef``, in
    config order; rows keep their ``pk``. For the diag and edge seeders' ``plan()`` conflict check and ``signal_set()``
    candidates (retire spec D4): they read the partitions they write, never the retired baseline partition.
    """
    from generate_decoder_manifest import _decoder_rows_and_catalog_ids  # noqa: PLC0415

    rows: List[dict] = []
    seen = set()
    for spec in config.get("models", {}).values():
        ref = spec["decoderManifestRef"]
        if ref in seen:
            continue
        seen.add(ref)
        part_rows, _ = _decoder_rows_and_catalog_ids(session, stage, region, manifest_name=ref)
        rows.extend(part_rows)
    return rows


def candidate_rows(catalog_ids: dict) -> List[dict]:
    """Every SIGNAL_DECODER# row a model's manifest can draw from, sorted by ``sk``.

    ``catalog_ids`` is ``{vss_path: signal_id}`` (see :func:`catalog_ids`). Rows carry no ``pk`` and no
    ``decoderManifestName``: the caller sets both for each model's ``DECODER#<ref>#1`` partition.

    Raises :class:`CandidateRowsError` (or the diag/edge seeders' ``ValueError``) before returning anything when a row's
    FQN has no catalog ID, the catalog gives it another ID, two rows share a signal ID, or two writers define one row
    differently.
    """
    rows = _dbc_rows(catalog_ids)
    for item in _planned_rows(catalog_ids, list(rows.values())):
        row = {k: v for k, v in item.items() if k not in _CALLER_KEYS}
        old = rows.get(row["sk"])
        if old is not None and old["signalId"] is not None and not _same_content(old, row):
            raise CandidateRowsError(f"{row['fullyQualifiedName']}: the DBC row and the seeded row differ")
        rows[row["sk"]] = row   # the diag/edge bytes (staging holds them)

    problems = []
    for row in rows.values():
        fqn, sid = row["fullyQualifiedName"], row["signalId"]
        want = catalog_ids.get(fqn)
        if want is None:
            problems.append(f"{fqn}: no catalog signal_id" if fqn not in catalog_ids
                            else f"{fqn}: catalog rows give this path different signal IDs")
        elif sid != want:
            problems.append(f"{fqn}: row signalId {sid} != catalog signal_id {want}")
    by_id: Dict[int, List[str]] = {}
    for row in rows.values():
        if row["signalId"] is not None:
            by_id.setdefault(row["signalId"], []).append(row["fullyQualifiedName"])
    problems += [f"signal ID {sid} is used by {sorted(fqns)}" for sid, fqns in by_id.items() if len(fqns) > 1]
    if problems:
        raise CandidateRowsError(f"{len(problems)} candidate row(s) refused: " + "; ".join(sorted(problems)))
    return [rows[sk] for sk in sorted(rows)]


def scan_catalog(table) -> List[dict]:
    """Every item of the signal catalog (``Table`` resource), following ``LastEvaluatedKey``."""
    kwargs: dict = {}
    items: List[dict] = []
    while True:
        resp = table.scan(**kwargs)
        items.extend(resp.get("Items", []))
        if "LastEvaluatedKey" not in resp:
            return items
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def catalog_ids(catalog: List[dict]) -> Dict[str, Optional[int]]:
    """``{vss_path: signal_id}``, the generator's rule (``generate_decoder_manifest.catalog_ids_from_rows``)."""
    from generate_decoder_manifest import catalog_ids_from_rows  # noqa: PLC0415

    return catalog_ids_from_rows(catalog)
