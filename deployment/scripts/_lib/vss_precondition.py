# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Pure-Python precondition library for decoder-manifest and catalog alignment.

Spec: .kiro/specs/2026-12-07-vss-6-1-signal-alignment/spec.md § D8, D4
Task: T3.1d
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Any


ALWAYS_IN_SCOPE: tuple[str, ...] = ("cms-fleet-v3", "cms-fleet-v4")


# ---------------------------------------------------------------------------
# Finding
# ---------------------------------------------------------------------------

@dataclass
class Finding:
    partition: str
    sk: str
    reason: str

    def __str__(self) -> str:
        return f"{self.partition} / {self.sk}: {self.reason}"


# ---------------------------------------------------------------------------
# Scope / Report
# ---------------------------------------------------------------------------

@dataclass
class Scope:
    bases_in_scope: set
    snapshots: set
    bases_out_of_scope: set
    named_missing: dict  # name -> list[str] of reasons


@dataclass
class Report:
    scope: Scope
    state: str           # 'pre-rename' | 'post-rename' | 'mixed' | 'none'
    counts: dict         # {'old': int, 'new': int}
    findings: list       # list[Finding]

    @property
    def ok(self) -> bool:
        return len(self.findings) == 0


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def partition_name(pk: str) -> str:
    """Extract decoder manifest name from DynamoDB pk ``DECODER#<name>#1``."""
    return pk.split("#", 2)[1]


def _normalise_id(raw: Any) -> int | None:
    """Return signal_id as int, or None if missing/None/invalid."""
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# catalog_map
# ---------------------------------------------------------------------------

def catalog_map(
    catalog_rows: list[dict],
) -> tuple[dict[int, str], list[Finding]]:
    """Build int signal_id → vss_path map; skip rows missing either field.

    Two rows sharing one signal_id but carrying different paths produce a Finding.
    """
    result: dict[int, str] = {}
    findings: list[Finding] = []

    for row in catalog_rows:
        raw_id = row.get("signal_id")
        path = row.get("vss_path")
        if raw_id is None or not path:
            continue
        sid = _normalise_id(raw_id)
        if sid is None:
            continue

        existing = result.get(sid)
        if existing is None:
            result[sid] = path
        elif existing != path:
            findings.append(Finding(
                partition="",
                sk=f"signal_id={sid}",
                reason=f"id {sid} maps to {existing!r} and {path!r}",
            ))

    return result, findings


# ---------------------------------------------------------------------------
# scope
# ---------------------------------------------------------------------------

def scope(
    decoder_items: list[dict],
    model_rows: list[dict],
    vehicle_rows: list[dict],
) -> Scope:
    """Determine which decoder-manifest partitions are in scope for checking."""
    all_names: set[str] = set()
    bases_with_current_build: set[str] = set()

    for item in decoder_items:
        name = partition_name(item["pk"])
        all_names.add(name)
        if item.get("sk") == "CURRENT_BUILD":
            bases_with_current_build.add(name)

    all_bases = {n for n in all_names if "@" not in n}
    all_snapshots = {n for n in all_names if "@" in n}

    snapshot_bases: set[str] = {n.rsplit("@", 1)[0] for n in all_snapshots}

    # Collect references from models and vehicles
    referenced: dict[str, list[str]] = {}
    for row in model_rows:
        ref = (row.get("decoderManifestRef") or "").strip()
        if ref:
            referenced.setdefault(ref, []).append("model.decoderManifestRef")
    for row in vehicle_rows:
        ref = (row.get("decoderManifestRef") or "").strip()
        if ref:
            referenced.setdefault(ref, []).append("vehicle.decoderManifestRef")

    # Bases in scope from conditions (excluding ALWAYS_IN_SCOPE)
    cond_in_scope: set[str] = set()
    cond_in_scope |= bases_with_current_build
    cond_in_scope |= snapshot_bases
    cond_in_scope |= {ref for ref in referenced if ref in all_bases}

    # ALWAYS_IN_SCOPE unconditionally included; restrict rest to actual bases
    bases_in_scope = (cond_in_scope & all_bases) | (set(ALWAYS_IN_SCOPE) & all_bases)
    bases_out_of_scope = all_bases - bases_in_scope

    # named_missing: referenced names with no partition at all, and ALWAYS_IN_SCOPE bases that don't
    # exist, so the summary never reports a base it didn't read (review g3a cycle 1 suggestion).
    named_missing: dict[str, list[str]] = {
        ref: reasons
        for ref, reasons in referenced.items()
        if ref not in all_names
    }
    for name in ALWAYS_IN_SCOPE:
        if name not in all_names:
            named_missing.setdefault(name, []).append("ALWAYS_IN_SCOPE")

    return Scope(
        bases_in_scope=bases_in_scope,
        snapshots=all_snapshots,
        bases_out_of_scope=bases_out_of_scope,
        named_missing=named_missing,
    )


# ---------------------------------------------------------------------------
# check_bases
# ---------------------------------------------------------------------------

def check_bases(
    decoder_items: list[dict],
    sc: Scope,
    catalog: dict[int, str],
) -> list[Finding]:
    """Check SIGNAL_DECODER# items in in-scope base partitions.

    For each item:
    1. sk's FQN must equal fullyQualifiedName
    2. signalId must be present
    3. catalog[signalId] must equal fullyQualifiedName
    """
    findings: list[Finding] = []

    for item in decoder_items:
        sk = item.get("sk", "")
        if not sk.startswith("SIGNAL_DECODER#"):
            continue
        partition = partition_name(item["pk"])
        if partition not in sc.bases_in_scope:
            continue

        sk_fqn = sk.split("#", 1)[1]
        fqn = item.get("fullyQualifiedName", "")

        # Check 1: sk's FQN matches fullyQualifiedName
        if sk_fqn != fqn:
            findings.append(Finding(
                partition=partition,
                sk=sk,
                reason=f"sk FQN {sk_fqn!r} disagrees with fullyQualifiedName {fqn!r}",
            ))

        # Check 2: signalId present
        raw_id = item.get("signalId")
        signal_id = _normalise_id(raw_id)
        if signal_id is None:
            findings.append(Finding(
                partition=partition,
                sk=sk,
                reason="signalId missing",
            ))
            continue  # Can't do catalog check without signalId

        # Check 3: catalog[signalId] == fullyQualifiedName (not sk_fqn)
        catalog_path = catalog.get(signal_id)
        if catalog_path is None:
            findings.append(Finding(
                partition=partition,
                sk=sk,
                reason=f"ID {signal_id} not in catalog",
            ))
        elif catalog_path != fqn:
            findings.append(Finding(
                partition=partition,
                sk=sk,
                reason=f"catalog names {catalog_path!r}",
            ))

    return findings


# ---------------------------------------------------------------------------
# catalog_state
# ---------------------------------------------------------------------------

def catalog_state(
    catalog: dict[int, str],
    by_id: dict[str, dict],
) -> tuple[str, dict, list[Finding]]:
    """Determine the rename state of the catalog relative to by_id.

    Returns (state, counts, findings).
    state: 'pre-rename' | 'post-rename' | 'mixed' | 'none'
    counts: {'old': int, 'new': int, 'other': int}
    findings: one entry when state == 'mixed'
    """
    old_count = 0
    new_count = 0
    others: list[tuple[int, str]] = []

    for id_str, entry in by_id.items():
        if "retired_to" in entry:
            continue  # Retired IDs don't participate
        signal_id = _normalise_id(id_str)
        if signal_id is None or signal_id not in catalog:
            continue

        old_path = entry["old"]
        new_path = entry["new"]
        if old_path == new_path:
            continue  # Path unchanged — not a rename participant

        path = catalog[signal_id]
        if path == old_path:
            old_count += 1
        elif path == new_path:
            new_count += 1
        else:
            others.append((signal_id, path))

    findings: list[Finding] = []
    # A changing ID on a third path (neither its old nor its new one) goes to the operator before step 2
    # (spec D8 "anything else"); step 3's conditional SET would skip it (review g3a cycle 1 W2).
    for signal_id, path in sorted(others):
        e = by_id[str(signal_id)]
        findings.append(Finding(
            partition="",
            sk=f"signal_id={signal_id}",
            reason=f"catalog path {path!r} is neither the old {e['old']!r} nor the new {e['new']!r}",
        ))

    if old_count > 0 and new_count > 0:
        state = "mixed"
        findings.append(Finding(
            partition="",
            sk="catalog",
            reason=(
                f"partly applied rename: {old_count} ID(s) on old path, "
                f"{new_count} on new path"
            ),
        ))
    elif old_count > 0:
        state = "pre-rename"
    elif new_count > 0:
        state = "post-rename"
    else:
        state = "none"

    return state, {"old": old_count, "new": new_count, "other": len(others)}, findings


# ---------------------------------------------------------------------------
# check_snapshots
# ---------------------------------------------------------------------------

def check_snapshots(
    decoder_items: list[dict],
    sc: Scope,
    catalog: dict[int, str],
    by_id: dict[str, dict],
) -> list[Finding]:
    """Check SIGNAL_NAME# items in in-scope snapshot partitions."""
    partition_items: dict[str, list[dict]] = defaultdict(list)
    for item in decoder_items:
        name = partition_name(item["pk"])
        if name not in sc.snapshots:
            continue
        if not item.get("sk", "").startswith("SIGNAL_NAME#"):
            continue
        partition_items[name].append(item)

    findings: list[Finding] = []

    for partition, items in partition_items.items():
        old_examples: list[tuple[str, str]] = []  # (sk, name)
        new_examples: list[tuple[str, str]] = []  # (sk, name)

        for item in items:
            sk = item["sk"]
            sk_id = _normalise_id(sk.split("#", 1)[1])
            signal_id = _normalise_id(item.get("signalId"))
            name = item.get("fullyQualifiedName", "")
            if signal_id is None or signal_id != sk_id:
                # Readers resolve names by the item's signalId attribute, so it must exist and
                # agree with the sort key (architect, prompt 124).
                findings.append(Finding(
                    partition=partition,
                    sk=sk,
                    reason=f"signalId {item.get('signalId')!r} missing or disagrees with the sort key",
                ))
                continue

            e = by_id.get(str(signal_id))

            if e is not None and (e["old"] != e["new"] or "retired_to" in e):
                # Changed or retired ID
                if name == e["old"]:
                    old_examples.append((sk, name))
                elif name == e["new"]:
                    if "retired_to" in e:
                        findings.append(Finding(
                            partition=partition,
                            sk=sk,
                            reason="retired ID in a new-name snapshot",
                        ))
                    else:
                        new_examples.append((sk, name))
                else:
                    findings.append(Finding(
                        partition=partition,
                        sk=sk,
                        reason="neither old nor new path",
                    ))
            else:
                # Unchanged ID: name must equal catalog[signal_id]
                if signal_id not in catalog:
                    findings.append(Finding(
                        partition=partition,
                        sk=sk,
                        reason=f"ID {signal_id} not in catalog",
                    ))
                elif catalog[signal_id] != name:
                    findings.append(Finding(
                        partition=partition,
                        sk=sk,
                        reason=f"catalog names {catalog[signal_id]!r}",
                    ))

        # Mixed snapshot: both old and new items present
        if old_examples and new_examples:
            old_sk, old_name = old_examples[0]
            new_sk, new_name = new_examples[0]
            findings.append(Finding(
                partition=partition,
                sk="<multiple>",
                reason=(
                    f"mixed snapshot: OLD {old_name!r} ({old_sk}) "
                    f"and NEW {new_name!r} ({new_sk})"
                ),
            ))

    return findings


# ---------------------------------------------------------------------------
# run_all
# ---------------------------------------------------------------------------

def run_all(
    decoder_items: list[dict],
    model_rows: list[dict],
    vehicle_rows: list[dict],
    catalog_rows: list[dict],
    by_id: dict[str, dict],
) -> Report:
    """Run all precondition checks and return a Report."""
    cat, cat_findings = catalog_map(catalog_rows)
    sc = scope(decoder_items, model_rows, vehicle_rows)
    base_findings = check_bases(decoder_items, sc, cat)
    state, counts, state_findings = catalog_state(cat, by_id)
    snap_findings = check_snapshots(decoder_items, sc, cat, by_id)

    return Report(
        scope=sc,
        state=state,
        counts=counts,
        findings=cat_findings + base_findings + state_findings + snap_findings,
    )
