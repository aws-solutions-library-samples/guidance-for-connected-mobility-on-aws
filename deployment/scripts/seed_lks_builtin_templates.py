#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Seed built-in LKS state templates from deployment/config/lks.json.

Reads the ``builtInTemplates`` array and writes (or updates) the corresponding
``DEF`` items in ``cms-{stage}-state-templates``.

Checks performed before any write (the whole run is refused if any check fails):
  1. Every signal ID is present in ``deployment/scripts/signal_catalog_seed.json``.
  2. No signal is string-typed (FWE does not collect strings for LKS), except an ID with a string-valued
     VSS value map in ``deployment/config/vss/value-maps-6.1.json`` (the car sends the CMS integer).
  3. When AWS credentials allow it: every signal appears in the live
     decoder-manifest snapshot of at least one ACTIVE model's
     ``decoderManifestRef`` (a signal only the HYBRID model decodes passes).
     A base with no ``CURRENT_BUILD`` row produces a printed warning; when no
     base is published the check is skipped and the run is not blocked.

Usage::

    python3 seed_lks_builtin_templates.py --stage staging --region us-west-2
    python3 seed_lks_builtin_templates.py --stage staging --region us-west-2 --apply

Options:
    --stage   Required. Deployment stage (e.g. staging, prod).
    --region  Required. AWS region (e.g. us-west-2).
    --profile Optional. AWS credential profile name.
    --apply   Write to DynamoDB.  Bare invocation is always dry-run.

Exit codes:
    0   Success (create / update / unchanged for every template).
    2   Refused — at least one template failed a pre-flight check.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys
from datetime import datetime, timezone
from decimal import Decimal

# ── sys.path: add services/ so _shared can be imported ───────────────────────
_REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
_SERVICES_ROOT = _REPO_ROOT / "services"
if str(_SERVICES_ROOT) not in sys.path:
    sys.path.insert(0, str(_SERVICES_ROOT))

import boto3  # noqa: E402

from _shared import lks_items as li  # noqa: E402
import readonly_guard  # noqa: E402

_SCRIPTS_DIR = pathlib.Path(__file__).resolve().parent
_CONFIG_DIR = _REPO_ROOT / "deployment" / "config"


# ── Config / catalog loaders ──────────────────────────────────────────────────

def _load_lks_config(config_path: pathlib.Path | None = None) -> dict:
    """Load deployment/config/lks.json."""
    path = config_path or (_CONFIG_DIR / "lks.json")
    with open(path) as f:
        return json.load(f)


def _load_signal_catalog(
    catalog_path: pathlib.Path | None = None,
) -> dict[int, dict]:
    """Load signal_catalog_seed.json → {int(signal_id): item}."""
    path = catalog_path or (_SCRIPTS_DIR / "signal_catalog_seed.json")
    with open(path) as f:
        items = json.load(f)
    return {int(item["signal_id"]): item for item in items if "signal_id" in item}


def _load_value_map_string_ids(path: pathlib.Path | None = None) -> frozenset[int]:
    """IDs in value-maps-6.1.json whose VSS values are all strings (a string VSS type; spec 2026-12-07 D2, U3b).

    The catalog types these ``string``, but the car sends the CMS integer and the readers map it, so FWE can
    collect them for LKS. A missing or malformed file raises (the run fails rather than guessing).
    """
    p = path or (_CONFIG_DIR / "vss" / "value-maps-6.1.json")
    with open(p, encoding="utf-8") as f:
        raw = json.load(f)
    ids: set[int] = set()
    for key, entry in raw.items():
        if not key.isdigit():
            continue  # "about"
        values = list(entry["map"].values())
        if values and all(isinstance(v, str) for v in values):
            ids.add(int(key))
    return frozenset(ids)


# ── Validation helpers ────────────────────────────────────────────────────────

def _check_catalog(
    templates: list[dict],
    catalog: dict[int, dict],
    value_map_string_ids: frozenset[int] | None = None,
) -> list[tuple[str, int, str]]:
    """Return (template_name, signal_id, reason) for every catalog failure.

    A string-typed signal is refused unless it is in *value_map_string_ids* (default: read from
    value-maps-6.1.json, ``_load_value_map_string_ids``).
    """
    exempt = _load_value_map_string_ids() if value_map_string_ids is None else value_map_string_ids
    errors: list[tuple[str, int, str]] = []
    for t in templates:
        name = t["name"]
        for sig_id in t["signalIds"]:
            if sig_id not in catalog:
                errors.append((name, sig_id, "not in catalog"))
            # MUTANT target: exempting every string-typed ID.
            elif catalog[sig_id].get("data_type") == "string" and sig_id not in exempt:
                errors.append((name, sig_id, "string-typed signal"))
    return errors


def _fetch_manifest_signal_ids(
    decoder_table,
    manifest_name: str,
) -> tuple[set[int] | None, str]:
    """Fetch the live manifest's signal IDs from the decoder-manifest table.

    Returns ``(signal_ids, warning)``.  When ``CURRENT_BUILD`` is absent, or
    any intermediate lookup fails, returns ``(None, warning_text)`` — the
    caller prints the warning and does not refuse the run.
    """
    cb_resp = decoder_table.get_item(
        Key={"pk": f"DECODER#{manifest_name}#1", "sk": "CURRENT_BUILD"}
    )
    cb_item = cb_resp.get("Item")
    if cb_item is None:
        return None, (
            f"WARNING: CURRENT_BUILD not found for manifest {manifest_name!r}; "
            "manifest not checked"
        )

    sync_id = cb_item.get("syncId")
    if not sync_id:
        return None, (
            f"WARNING: CURRENT_BUILD for {manifest_name!r} has no syncId field; "
            "manifest not checked"
        )

    mf_resp = decoder_table.get_item(
        Key={"pk": f"DECODER#{sync_id}#1", "sk": "MANIFEST"}
    )
    mf_item = mf_resp.get("Item")
    if mf_item is None:
        return None, (
            f"WARNING: MANIFEST item for syncId {sync_id!r} not found; "
            "manifest not checked"
        )

    raw_ids = mf_item.get("signalIds", set())
    return {int(s) for s in raw_ids}, ""


def _version_key(raw) -> tuple:
    """Integer versions rank by value; non-integer versions rank below every integer (retire spec D2)."""
    try:
        return (1, int(str(raw)))
    except (TypeError, ValueError):
        return (0, 0)


def _load_active_model_refs(model_table) -> list[str]:
    """Sorted distinct ``decoderManifestRef`` of the highest ACTIVE row of each model (paginated scan)."""
    best: dict[str, tuple] = {}
    kwargs: dict = {}
    while True:
        resp = model_table.scan(**kwargs)
        for item in resp.get("Items", []):
            name = item.get("modelManifestName")
            if not isinstance(name, str) or not name.strip() or item.get("status") != "ACTIVE":
                continue
            version = _version_key(item.get("modelManifestVersion"))
            if name not in best or version > best[name][0]:
                best[name] = (version, item.get("decoderManifestRef"))
        last = resp.get("LastEvaluatedKey")
        if not last:
            break
        kwargs["ExclusiveStartKey"] = last
    return sorted({ref for _, ref in best.values() if isinstance(ref, str) and ref.strip()})


def _fetch_active_model_signal_ids(decoder_table, model_table) -> tuple[set[int] | None, list[str]]:
    """Union of the signal IDs every ACTIVE model's published manifest decodes.

    Returns ``(signal_ids, warnings)``; ``signal_ids`` is None when no ACTIVE
    model's base is published (the check is skipped, not refused).
    """
    warnings: list[str] = []
    refs = _load_active_model_refs(model_table)
    if not refs:
        return None, ["WARNING: no ACTIVE model with a decoderManifestRef; manifest not checked"]
    union: set[int] | None = None
    for ref in refs:
        ids, warning = _fetch_manifest_signal_ids(decoder_table, ref)
        if warning:
            warnings.append(warning)
        if ids is not None:
            union = (union or set()) | ids
    return union, warnings


def _check_manifest(
    templates: list[dict],
    manifest_signal_ids: set[int],
) -> list[tuple[str, int, str]]:
    """Return (template_name, signal_id, reason) for every manifest failure."""
    errors: list[tuple[str, int, str]] = []
    for t in templates:
        name = t["name"]
        for sig_id in t["signalIds"]:
            if sig_id not in manifest_signal_ids:
                errors.append((name, sig_id, "no ACTIVE model's manifest snapshot decodes it"))
    return errors


# ── Item builder / comparison ─────────────────────────────────────────────────

def _normalize_strategy_for_ddb(strategy: dict) -> dict:
    """Return a copy of *strategy* with int period converted to Decimal.

    DynamoDB returns Number values as ``Decimal``; using ``Decimal`` when
    writing ensures that a read-back compares equal without coercion.
    """
    if "periodic" in strategy:
        return {
            "periodic": {
                "periodMs": Decimal(str(strategy["periodic"]["periodMs"]))
            }
        }
    return strategy  # onChange: {} — no numbers


def _build_def_item(
    template: dict,
    now_iso: str,
    existing: dict | None = None,
) -> dict:
    """Build the DEF item for one built-in template.

    - ``createdAt`` is preserved from *existing* (or set to *now_iso* on first create).
    - ``contentUpdatedAt`` is bumped only when the signal IDs change.
    - ``updatedAt`` is always set to *now_iso* on a write.
    """
    name = template["name"]
    signal_ids = sorted([Decimal(str(s)) for s in template["signalIds"]])
    strategy = _normalize_strategy_for_ddb(template["defaultStrategy"])

    item: dict = {
        li.TEMPLATES_PK: li.template_pk(name),
        li.TEMPLATES_SK: li.DEF_SK,
        li.F_NAME: name,
        li.F_DESCRIPTION: template["description"],
        li.F_SIGNAL_IDS: signal_ids,
        li.F_BUILT_IN: True,
        li.F_AUTO_DEPLOY: True,
        li.F_DEFAULT_STRATEGY: strategy,
        li.F_OWNER: "system",
        li.F_UPDATED_AT: now_iso,
    }

    if existing is None:
        item[li.F_CREATED_AT] = now_iso
        item[li.F_CONTENT_UPDATED_AT] = now_iso
    else:
        item[li.F_CREATED_AT] = existing.get(li.F_CREATED_AT, now_iso)
        old_sids = set(existing.get(li.F_SIGNAL_IDS, []))
        new_sids = set(signal_ids)
        if old_sids != new_sids:
            item[li.F_CONTENT_UPDATED_AT] = now_iso
        else:
            item[li.F_CONTENT_UPDATED_AT] = existing.get(
                li.F_CONTENT_UPDATED_AT, now_iso
            )

    return item


def _same_content(existing: dict, new_item: dict) -> bool:
    """True when non-timestamp fields of *existing* and *new_item* agree.

    Fields compared: name, description, signalIds (as sets), defaultStrategy,
    builtIn, autoDeploy, owner.
    """
    for field in (
        li.F_NAME,
        li.F_DESCRIPTION,
        li.F_BUILT_IN,
        li.F_AUTO_DEPLOY,
        li.F_OWNER,
    ):
        if existing.get(field) != new_item.get(field):
            return False

    # Signal IDs — compare as sets; DynamoDB returns Number as Decimal.
    if set(existing.get(li.F_SIGNAL_IDS, [])) != set(
        new_item.get(li.F_SIGNAL_IDS, [])
    ):
        return False

    # Strategy — JSON-normalise so Decimal("5000") == int(5000).
    def _jn(v: object) -> str:
        return json.dumps(v, sort_keys=True, default=str)

    if _jn(existing.get(li.F_DEFAULT_STRATEGY)) != _jn(
        new_item.get(li.F_DEFAULT_STRATEGY)
    ):
        return False

    return True


# ── Per-template seed logic ───────────────────────────────────────────────────

def _seed_template(table, template: dict, now_iso: str, *, apply: bool) -> str:
    """Seed one built-in template.  Returns ``'create'``, ``'update'``, or ``'unchanged'``.

    When *apply* is False, describes what *would* happen without writing.
    """
    name = template["name"]
    resp = table.get_item(
        Key={li.TEMPLATES_PK: li.template_pk(name), li.TEMPLATES_SK: li.DEF_SK}
    )
    existing = resp.get("Item")

    new_item = _build_def_item(template, now_iso, existing)

    if existing is None:
        if apply:
            table.put_item(Item=new_item)
        return "create"

    if _same_content(existing, new_item):
        return "unchanged"

    if apply:
        table.put_item(Item=new_item)
    return "update"


# ── Core logic ────────────────────────────────────────────────────────────────

def run(
    stage: str,
    region: str,
    profile: str | None,
    apply: bool,
    *,
    _config: dict | None = None,
    _catalog: dict[int, dict] | None = None,
    _tables: dict | None = None,
    _now_iso: str | None = None,
) -> int:
    """Seed built-in templates.  Returns 0 on success, 2 on refusal.

    Keyword-only injection parameters (*_config*, *_catalog*, *_tables*,
    *_now_iso*) are for testing; production callers leave them ``None``.

    ``_tables`` dict keys:
      ``'templates'``  — the state-templates Table object.
      ``'decoder'``    — the decoder-manifest Table object (optional; if absent,
                         the manifest snapshot check is skipped).
      ``'models'``     — the model-manifest Table object (optional; if absent,
                         the manifest snapshot check is skipped).
    """
    cfg = _config if _config is not None else _load_lks_config()
    catalog = _catalog if _catalog is not None else _load_signal_catalog()
    templates = cfg["builtInTemplates"]

    # ── Phase 1: catalog checks (no boto3) ───────────────────────────────────
    catalog_errors = _check_catalog(templates, catalog)
    if catalog_errors:
        for t_name, sig_id, reason in catalog_errors:
            print(
                f"REFUSE  template={t_name!r} signal={sig_id}: {reason}",
                file=sys.stderr,
            )
        return 2

    # ── Phase 2: build DynamoDB table handles ─────────────────────────────────
    if _tables is None:
        session = boto3.Session(profile_name=profile, region_name=region)
        ddb = session.resource("dynamodb", region_name=region)
        templates_table = ddb.Table(f"cms-{stage}-state-templates")
        decoder_table: object | None = ddb.Table(
            f"cms-{stage}-decoder-manifest"
        )
        model_table: object | None = ddb.Table(f"cms-{stage}-model-manifest")
    else:
        templates_table = _tables["templates"]
        decoder_table = _tables.get("decoder")  # None → skip manifest check
        model_table = _tables.get("models")  # None → skip manifest check

    # ── Phase 3: manifest snapshot check over every ACTIVE model (reads only) ─
    if decoder_table is not None and model_table is not None:
        manifest_ids, warnings = _fetch_active_model_signal_ids(decoder_table, model_table)
        for warning in warnings:
            print(warning)
        if manifest_ids is not None:
            manifest_errors = _check_manifest(templates, manifest_ids)
            if manifest_errors:
                for t_name, sig_id, reason in manifest_errors:
                    print(
                        f"REFUSE  template={t_name!r} signal={sig_id}: {reason}",
                        file=sys.stderr,
                    )
                return 2

    # ── Phase 4a: refuse if any existing DEF shares a built-in name but is not builtIn ──
    # An existing DEF that isn't flagged builtIn is a user-created template whose
    # content would be silently lost.  Refuse before any write.
    ownership_errors: list[tuple[str, str]] = []
    for t in templates:
        name = t["name"]
        chk_resp = templates_table.get_item(
            Key={li.TEMPLATES_PK: li.template_pk(name), li.TEMPLATES_SK: li.DEF_SK}
        )
        existing_chk = chk_resp.get("Item")
        if existing_chk is not None and not existing_chk.get(li.F_BUILT_IN, False):
            owner = existing_chk.get(li.F_OWNER, "unknown")
            ownership_errors.append((name, owner))

    if ownership_errors:
        for t_name, owner in ownership_errors:
            print(
                f"REFUSE  template={t_name!r} owner={owner!r}: "
                "existing DEF is not builtIn",
                file=sys.stderr,
            )
        return 2

    # ── Phase 4: seed each built-in template ──────────────────────────────────
    now_iso = _now_iso if _now_iso is not None else datetime.now(timezone.utc).isoformat()
    for t in templates:
        result = _seed_template(templates_table, t, now_iso, apply=apply)
        print(f"{result:10s}  {t['name']}")

    return 0


# ── CLI entry point ───────────────────────────────────────────────────────────

def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Seed built-in LKS state templates from deployment/config/lks.json. "
            "Dry-run by default; pass --apply to write to DynamoDB."
        )
    )
    parser.add_argument(
        "--stage",
        required=True,
        help="Deployment stage (required; e.g. staging, prod)",
    )
    parser.add_argument(
        "--region",
        required=True,
        help="AWS region (required; e.g. us-west-2)",
    )
    parser.add_argument(
        "--profile",
        default=None,
        help="AWS credential profile name",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        default=False,
        help="Write templates to DynamoDB.  Bare invocation is always dry-run.",
    )
    args = parser.parse_args(argv)

    # Install process guard BEFORE creating any boto3 client so a dry-run
    # cannot accidentally write regardless of code path.
    if not args.apply:
        readonly_guard.install_process_guard()

    sys.exit(run(args.stage, args.region, args.profile, args.apply))


if __name__ == "__main__":
    main()
