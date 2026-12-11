# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Grant management for CS data products.

Contract: `.kiro/specs/2026-11-09-cs-data-products/interfaces.md` §`_lib/grants.py`.
Transaction pattern follows `services/fleet_intelligence/moves.py`.

Writes go through ``TransactWriteItems`` with the low-level client and
``boto3.dynamodb.types.TypeSerializer``.  Max 100 items per transaction
(99 targets + 1 audit item); >99 targets are chunked automatically.

decisions.md 2026-11-09 ~23:10Z fixes implemented:
  1. revoke(vins=…): VIN with no row or only an expired row gets an exclusion
     row (state=revoked, no owner_fingerprint); already-revoked unchanged.
  2. Fleet grant stores covered_owners (VIN → ownership fingerprint),
     replacing covered_sold_to, so a fleet→owner subject change is caught.
  8. Every audit item carries before/after lists ({target, state}).

decisions.md 2026-11-10 ~14:58Z (review c3 W1): granting an active row whose
ownership record is stale rewrites that record (``GrantResult.refreshed``), and
every result carries ``planned_rows`` so callers compute the delivery effect
from exactly what is written.
"""
from __future__ import annotations

import base64
import json
import os
from dataclasses import dataclass
from datetime import datetime
from typing import Mapping, Optional, Sequence

from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.exceptions import ClientError

try:
    from _lib.entitlement import GrantRow, VehicleFacts, ownership_fingerprint
except ModuleNotFoundError:  # pragma: no cover - Lambda path
    from entitlement import GrantRow, VehicleFacts, ownership_fingerprint  # type: ignore

_ser = TypeSerializer()
_des = TypeDeserializer()

# DynamoDB TransactWriteItems limit is 100 items; reserve 1 slot for the audit item.
_CHUNK_SIZE = 99


# ---------------------------------------------------------------------------
# Public exception / result types
# ---------------------------------------------------------------------------

class GrantConflict(Exception):
    """A concurrent change cancelled the transaction; caller returns 409.

    ``written`` carries the number of targets already committed to earlier
    chunks before the failing chunk, so the caller can distinguish a partial
    write from a clean zero-write failure.
    """

    def __init__(self, msg: str = "", *, written: int = 0) -> None:
        super().__init__(msg)
        self.written = written


class CountMismatch(Exception):
    """``expected_count`` differs from the planned change count."""

    def __init__(self, planned: int) -> None:
        super().__init__(f"expected_count mismatch; planned={planned}")
        self.planned = planned


@dataclass(frozen=True)
class GrantResult:
    planned: int
    written: int
    unchanged: int
    targets: tuple[str, ...]
    skipped: tuple[str, ...] = ()
    """only_missing=True: targets with an existing row (revoked/expired) that
    were not planned because the caller requested only-missing semantics.
    Never re-granted; callers should log and inspect these targets."""
    refreshed: tuple[str, ...] = ()
    """Active grants whose ownership record was stale and is rewritten with the
    current one (decisions.md 2026-11-10 ~14:58Z). Counted in ``planned``."""
    planned_rows: tuple[GrantRow, ...] = ()
    """The rows the call writes (or would write, on a dry run), as GrantRows.
    Callers compute a change's delivery effect from these, so the effect
    matches what is written (review c3 W1)."""


# ---------------------------------------------------------------------------
# Environment
# ---------------------------------------------------------------------------

def grants_table_name() -> str:
    """Return the grants table name from the environment (no fallback)."""
    name = os.environ.get("DATA_GRANTS_TABLE_NAME")
    if not name:
        raise RuntimeError("DATA_GRANTS_TABLE_NAME is not set")
    return name


# ---------------------------------------------------------------------------
# Serialization helpers
# ---------------------------------------------------------------------------

def _fmt(dt: datetime) -> str:
    """UTC ISO-8601 string, millisecond precision, Z suffix."""
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _s(item: dict) -> dict:
    """Serialize a Python dict → DynamoDB typed form (for the low-level client)."""
    return {k: _ser.serialize(v) for k, v in item.items()}


def _d(item: dict) -> dict:
    """Deserialize a DynamoDB typed item → Python dict."""
    return {k: _des.deserialize(v) for k, v in item.items()}


# ---------------------------------------------------------------------------
# row_to_grant
# ---------------------------------------------------------------------------

def row_to_grant(item: dict) -> GrantRow:
    """Convert a deserialized DDB item to a GrantRow with timezone-aware datetimes."""

    def _dt(val: object) -> Optional[datetime]:
        if not val:
            return None
        s = str(val)
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return datetime.fromisoformat(s)

    return GrantRow(
        target=item["grant_key"],
        product_id=item["product_id"],
        state=item["state"],
        granted_at=_dt(item["granted_at"]),
        expires_at=_dt(item.get("expires_at")),
        revoked_at=_dt(item.get("revoked_at")),
        owner_fingerprint=item.get("owner_fingerprint"),
        covered_owners=item.get("covered_owners"),
        covered_since=(
            {str(v): _dt(ts) for v, ts in item["covered_since"].items()}
            if item.get("covered_since") else None
        ),
    )


# ---------------------------------------------------------------------------
# State helpers
# ---------------------------------------------------------------------------

def _is_active(row: Optional[GrantRow], now: datetime) -> bool:
    """True iff the grant is currently active (state=granted, not expired, not revoked)."""
    if row is None or row.state != "granted":
        return False
    if row.expires_at is not None and row.expires_at <= now:
        return False
    return True


def _grant_condition(
    row: Optional[GrantRow], now_ts: str
) -> tuple[str, dict, dict]:
    """Return (condition_expr, eav, ean) for a Put on a newly-/re-granted or exclusion target."""
    if row is None:
        # No existing item — condition on absence of PK
        return "attribute_not_exists(grant_key)", {}, {}
    if row.state == "revoked":
        return "#st = :revoked", {":revoked": {"S": "revoked"}}, {"#st": "state"}
    # state == "granted" but expired (the only remaining case we plan)
    return (
        "#st = :granted AND expires_at <= :now_ts",
        {":granted": {"S": "granted"}, ":now_ts": {"S": now_ts}},
        {"#st": "state"},
    )


def _restarts_grant(attr: str, old: object) -> bool:
    """Whether a refresh must restart the grant (``granted_at`` = now).

    D2: a grant covers only records collected after it. A refresh is the
    operator's grant for a new owner, so records from before it (the previous
    owner's) must not pass on the old ``granted_at`` (review c4 W1). A VIN
    refresh always restarts. A fleet refresh restarts only when the row had no
    member map to compare; otherwise each member that joined or changed owner
    gets its own start in ``covered_since`` (``_member_since``) and the fleet's
    ``granted_at`` stays (decisions.md 2026-11-10 ~17:16Z).
    """
    return attr != "covered_owners" or not isinstance(old, Mapping)


def _member_since(raw: dict, new_owners: Mapping[str, str], now_ts: str) -> dict:
    """``covered_since`` for a refreshed fleet row: a member already covered with
    the same owner keeps its start (none = the fleet's ``granted_at``); a member
    that joined or changed owner starts now."""
    old_owners = raw.get("covered_owners") or {}
    old_since = raw.get("covered_since") or {}
    out: dict = {}
    for vin, fp in new_owners.items():
        if vin in old_owners and old_owners[vin] == fp:
            if vin in old_since:
                out[vin] = old_since[vin]
        else:
            out[vin] = now_ts
    return out


def _refresh_item(
    raw: dict, attr: str, value: object, actor: str, now_ts: str, request_id: str
) -> tuple[dict, str, dict, dict]:
    """An active row with its ownership record (``attr``) replaced by ``value``.

    Keeps ``expires_at``. Restarts the grant (``granted_at``/``granted_by`` = now
    and this actor) when ``_restarts_grant`` says the owner changed. The Put is
    conditional on the row's state and its ``updated_at`` as read, so a change by
    anyone in between cancels the transaction (GrantConflict).
    """
    restart = _restarts_grant(attr, raw.get(attr))
    extra: dict = {"granted_at": now_ts, "granted_by": actor} if restart else {}
    item = {
        **raw,
        **extra,
        attr: value,
        "updated_at": now_ts,
        "request_id": request_id,
        "ownership_refreshed_at": now_ts,
        "ownership_refreshed_by": actor,
    }
    if attr == "covered_owners":
        item.pop("covered_since", None)
        if not restart:
            since = _member_since(raw, value, now_ts)  # type: ignore[arg-type]
            if since:
                item["covered_since"] = since
    ean = {"#st": "state"}
    if raw.get("updated_at") is not None:
        cond = "#st = :granted AND updated_at = :prev_upd"
        eav = {":granted": {"S": "granted"}, ":prev_upd": {"S": str(raw["updated_at"])}}
    else:
        cond = "#st = :granted AND attribute_not_exists(updated_at)"
        eav = {":granted": {"S": "granted"}}
    return item, cond, eav, ean


# ---------------------------------------------------------------------------
# Exclusion row builder (decisions.md item 1)
# ---------------------------------------------------------------------------

def _build_exclusion_item(
    gk: str, product_id: str, actor: str, now_ts: str, request_id: str
) -> dict:
    """VIN exclusion row: state=revoked, target_type=vin, no owner_fingerprint.

    Written when a VIN is revoked but had no active grant (no row or only an
    expired row). The exclusion row stops fleet-grant delivery for the VIN
    (``_vin_excluded`` in entitlement.py checks it at pull time).
    """
    return {
        "grant_key": gk,
        "product_id": product_id,
        "target_type": "vin",
        "state": "revoked",
        "granted_at": now_ts,
        "revoked_at": now_ts,
        "revoked_by": actor,
        "updated_at": now_ts,
        "request_id": request_id,
    }


# ---------------------------------------------------------------------------
# load_grants
# ---------------------------------------------------------------------------

def load_grants(
    *,
    client,
    table_name: str,
    product_id: str,
    vins: Sequence[str],
    fleet_ids: Sequence[str],
) -> list[GrantRow]:
    """BatchGetItem for given VINs and fleet IDs; loops on UnprocessedKeys."""
    raw_keys = (
        [{"grant_key": {"S": f"vin#{v}"}, "product_id": {"S": product_id}} for v in vins]
        + [{"grant_key": {"S": f"fleet#{f}"}, "product_id": {"S": product_id}} for f in fleet_ids]
    )
    if not raw_keys:
        return []

    results: list[GrantRow] = []
    pending = raw_keys[:]
    while pending:
        batch, pending = pending[:100], pending[100:]
        while True:
            resp = client.batch_get_item(RequestItems={table_name: {"Keys": batch}})
            for raw in resp.get("Responses", {}).get(table_name, []):
                results.append(row_to_grant(_d(raw)))
            unproc = resp.get("UnprocessedKeys", {}).get(table_name, {})
            if unproc:
                batch = list(unproc.get("Keys", []))
            else:
                break
    return results


# ---------------------------------------------------------------------------
# list_grants
# ---------------------------------------------------------------------------

def list_grants(
    *,
    client,
    table_name: str,
    product_id: str,
    limit: int = 100,
    cursor: Optional[str] = None,
) -> tuple[list[dict], Optional[str]]:
    """Query the product-index GSI with optional cursor-based pagination.

    Cursor is a base64-encoded JSON of the DDB LastEvaluatedKey.
    """
    kwargs: dict = {
        "TableName": table_name,
        "IndexName": "product-index",
        "KeyConditionExpression": "product_id = :pid",
        "ExpressionAttributeValues": {":pid": {"S": product_id}},
        "Limit": limit,
    }
    if cursor:
        kwargs["ExclusiveStartKey"] = json.loads(
            base64.b64decode(cursor.encode()).decode()
        )
    resp = client.query(**kwargs)
    items = [_d(item) for item in resp.get("Items", [])]
    last_key = resp.get("LastEvaluatedKey")
    next_cursor = (
        base64.b64encode(json.dumps(last_key).encode()).decode() if last_key else None
    )
    return items, next_cursor


# ---------------------------------------------------------------------------
# Internal transaction helper
# ---------------------------------------------------------------------------

def _commit_chunks(
    *,
    client,
    table_name: str,
    chunks: list[list[dict]],
    audit_items: list[dict],
) -> None:
    """Commit each chunk as one TransactWriteItems call.

    Raises ``GrantConflict(written=N)`` when DDB cancels the transaction, where
    N is the count of targets already committed in earlier chunks.
    """
    written = 0
    for chunk_ops, audit in zip(chunks, audit_items):
        txn = chunk_ops + [{"Put": {"TableName": table_name, "Item": _s(audit)}}]
        try:
            client.transact_write_items(TransactItems=txn)
            written += len(chunk_ops)
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code == "TransactionCanceledException":
                raise GrantConflict(str(exc), written=written) from exc
            raise


# ---------------------------------------------------------------------------
# grant
# ---------------------------------------------------------------------------

def grant(
    *,
    client,
    table_name: str,
    product_id: str,
    actor: str,
    now: datetime,
    request_id: str,
    vins: Sequence[VehicleFacts] = (),
    fleet_id: Optional[str] = None,
    fleet_members: Optional[Mapping[str, VehicleFacts]] = None,
    expires_at: Optional[datetime] = None,
    expected_count: Optional[int] = None,
    dry_run: bool = False,
    granted_at: Optional[datetime] = None,
    only_missing: bool = False,
) -> GrantResult:
    """Grant a product to a list of VINs, or to a fleet.

    Exactly one of ``vins`` / ``fleet_id`` must be supplied.
    ``fleet_id`` requires ``fleet_members`` (VIN → VehicleFacts); the fleet
    row stores ``covered_owners`` (VIN → ownership_fingerprint) so a later
    fleet→owner subject change is detected as ``ownership_changed``.

    Planning reads current rows first:
    * no row → included in the change set.
    * active grant whose ownership record matches the current facts
      (``owner_fingerprint`` for a VIN, ``covered_owners`` for a fleet) →
      ``unchanged``.
    * active grant whose ownership record is stale (the car was resold, or a
      fleet's members changed) → its ownership record is rewritten with the
      current one, keeping ``expires_at``; ``granted_at`` restarts when an owner
      changed (``_restarts_grant``, D2); listed in
      ``GrantResult.refreshed`` and counted in ``planned`` (decisions.md
      2026-11-10 ~14:58Z). Not done when ``only_missing=True`` (→ unchanged).
    * revoked or expired row:
      - ``only_missing=False`` (default): included in the change set (re-granted).
      - ``only_missing=True``: added to ``GrantResult.skipped`` and NOT re-granted.
        This mode lets migration/seed scripts be re-run without overwriting an
        operator's deliberate revoke.

    Args:
        fleet_members: Mapping of VIN → VehicleFacts for all fleet members at
            grant time. Required when fleet_id is given. The grant row stores
            each member's ownership fingerprint in ``covered_owners``.
        granted_at: When supplied, the grant row's ``granted_at`` field is set
            to this value instead of ``now``.  The audit item always records the
            real ``now`` timestamp so the audit trail is accurate.  Used by the
            availability-to-grants migration to backdate grants to the VIN's
            original ``available_since`` date.
        only_missing: When True, targets that already have ANY row (revoked,
            expired, or excluded) are added to ``GrantResult.skipped`` and are
            NOT re-granted.  Only targets with no row at all are planned.
    """
    # --- Validate: exactly one of vins / fleet_id ---
    if fleet_id is not None and vins:
        raise ValueError("Exactly one of vins or fleet_id must be given, not both")
    if fleet_id is None and not vins:
        raise ValueError("Exactly one of vins or fleet_id must be given")
    if fleet_id is not None and fleet_members is None:
        raise ValueError("fleet_members is required when fleet_id is given")

    now_ts = _fmt(now)
    grant_ts = _fmt(granted_at) if granted_at is not None else now_ts

    # --- Load existing rows ---
    if fleet_id is not None:
        rows = load_grants(
            client=client, table_name=table_name, product_id=product_id,
            vins=[], fleet_ids=[fleet_id],
        )
        grant_keys_order = [f"fleet#{fleet_id}"]
    else:
        rows = load_grants(
            client=client, table_name=table_name, product_id=product_id,
            vins=[v.vin for v in vins], fleet_ids=[],
        )
        grant_keys_order = [f"vin#{v.vin}" for v in vins]

    existing: dict[str, Optional[GrantRow]] = {gk: None for gk in grant_keys_order}
    for row in rows:
        existing[row.target] = row

    # --- Plan ---
    # Each entry: (grant_key, new_item_dict, cond_expr, cond_eav, cond_ean, before_state)
    planned: list[tuple[str, dict, str, dict, dict, str]] = []
    unchanged: list[str] = []
    skipped: list[str] = []
    # Active rows whose ownership record is stale: grant_key → (attr, fresh value)
    stale: dict[str, tuple[str, object]] = {}

    if fleet_id is not None:
        gk = f"fleet#{fleet_id}"
        row = existing[gk]
        # decisions.md item 2: store covered_owners (VIN → fingerprint)
        covered_owners = {
            vin: ownership_fingerprint(sold_to=v.sold_to, subject_key=v.subject_key)
            for vin, v in fleet_members.items()  # type: ignore[union-attr]
        }
        if _is_active(row, now):
            if not only_missing and row.covered_owners != covered_owners:  # type: ignore[union-attr]
                stale[gk] = ("covered_owners", covered_owners)
            else:
                unchanged.append(gk)
        elif only_missing and row is not None:
            # only_missing=True: an existing row (revoked/expired) → skip, not re-grant
            skipped.append(gk)
        else:
            before_state = row.state if row is not None else "none"
            item: dict = {
                "grant_key": gk,
                "product_id": product_id,
                "target_type": "fleet",
                "state": "granted",
                "granted_at": grant_ts,
                "granted_by": actor,
                "covered_owners": covered_owners,
                "updated_at": now_ts,
                "request_id": request_id,
            }
            if expires_at is not None:
                item["expires_at"] = _fmt(expires_at)
            cond, eav, ean = _grant_condition(row, now_ts)
            planned.append((gk, item, cond, eav, ean, before_state))
    else:
        for v in vins:
            gk = f"vin#{v.vin}"
            row = existing[gk]
            fresh_fp = ownership_fingerprint(sold_to=v.sold_to, subject_key=v.subject_key)
            if _is_active(row, now):
                if not only_missing and row.owner_fingerprint != fresh_fp:  # type: ignore[union-attr]
                    stale[gk] = ("owner_fingerprint", fresh_fp)
                else:
                    unchanged.append(gk)
            elif only_missing and row is not None:
                # only_missing=True: an existing row (revoked/expired) → skip, not re-grant
                skipped.append(gk)
            else:
                before_state = row.state if row is not None else "none"
                item = {
                    "grant_key": gk,
                    "product_id": product_id,
                    "target_type": "vin",
                    "state": "granted",
                    "granted_at": grant_ts,
                    "granted_by": actor,
                    "owner_fingerprint": fresh_fp,
                    "updated_at": now_ts,
                    "request_id": request_id,
                }
                if expires_at is not None:
                    item["expires_at"] = _fmt(expires_at)
                cond, eav, ean = _grant_condition(row, now_ts)
                planned.append((gk, item, cond, eav, ean, before_state))

    # --- Refreshes: re-read the full items so every other field is kept ---
    # audit before/after of the ownership record and granted_at, per refreshed grant_key
    refresh_audit: dict[str, tuple] = {}
    refreshed: list[str] = []
    if stale:
        raw_by_gk = _fetch_raw_items(
            client=client, table_name=table_name,
            grant_keys=list(stale), product_id=product_id,
        )
        for gk, (attr, value) in stale.items():
            raw = raw_by_gk.get(gk)
            if raw is None or not _is_active(row_to_grant(raw), now):
                # Revoked, expired or removed between the two reads.
                raise GrantConflict(f"{gk} changed while planning", written=0)
            if raw.get(attr) == value:
                unchanged.append(gk)  # refreshed by someone else in between
                continue
            item, cond, eav, ean = _refresh_item(raw, attr, value, actor, now_ts, request_id)
            planned.append((gk, item, cond, eav, ean, "granted"))
            refresh_audit[gk] = (attr, raw.get(attr), value, raw.get("granted_at"), item["granted_at"],
                                 raw.get("covered_since"), item.get("covered_since"))
            refreshed.append(gk)

    n_planned = len(planned)

    # --- expected_count check (before writing anything) ---
    if expected_count is not None and expected_count != n_planned:
        raise CountMismatch(n_planned)

    all_targets = tuple(gk for gk, *_ in planned) + tuple(unchanged)
    planned_rows = tuple(row_to_grant(item) for _gk, item, *_rest in planned)

    if dry_run or not planned:
        return GrantResult(
            planned=n_planned, written=0, unchanged=len(unchanged), targets=all_targets,
            skipped=tuple(skipped), refreshed=tuple(refreshed), planned_rows=planned_rows,
        )

    # --- Build and commit chunks ---
    date_str = now.strftime("%Y-%m-%d")
    chunk_ops_list: list[list[dict]] = []
    audit_items: list[dict] = []

    for chunk_idx, i in enumerate(range(0, n_planned, _CHUNK_SIZE)):
        chunk = planned[i: i + _CHUNK_SIZE]
        ops: list[dict] = []
        chunk_gks: list[str] = []
        chunk_before: list[str] = []

        for gk, item, cond, eav, ean, before_state in chunk:
            chunk_gks.append(gk)
            chunk_before.append(before_state)
            put: dict = {
                "TableName": table_name,
                "Item": _s(item),
                "ConditionExpression": cond,
            }
            if eav:
                put["ExpressionAttributeValues"] = eav
            if ean:
                put["ExpressionAttributeNames"] = ean
            ops.append({"Put": put})

        chunk_ops_list.append(ops)
        before_entries: list[dict] = []
        after_entries: list[dict] = []
        for gk, bs in zip(chunk_gks, chunk_before):
            b: dict = {"target": gk, "state": bs}
            a: dict = {"target": gk, "state": "granted"}
            if gk in refresh_audit:
                # A refresh changes only the ownership record: audit its old and new value.
                attr, old, new, old_at, new_at, old_since, new_since = refresh_audit[gk]
                b[attr] = old
                a[attr] = new
                b["granted_at"] = old_at
                a["granted_at"] = new_at
                if attr == "covered_owners":
                    b["covered_since"] = old_since
                    a["covered_since"] = new_since
            before_entries.append(b)
            after_entries.append(a)
        audit: dict = {
            "grant_key": f"audit#{date_str}",
            "product_id": f"{now_ts}#{request_id}#{chunk_idx}",
            "action": "grant",
            "actor": actor,
            "product": product_id,
            "targets": chunk_gks,
            "before": before_entries,
            "after": after_entries,
            "count": len(chunk_gks),
            "request_id": request_id,
            "at": now_ts,
        }
        chunk_refreshed = [gk for gk in chunk_gks if gk in refresh_audit]
        if chunk_refreshed:
            audit["ownership_refreshed"] = chunk_refreshed
        audit_items.append(audit)

    _commit_chunks(
        client=client, table_name=table_name,
        chunks=chunk_ops_list, audit_items=audit_items,
    )

    return GrantResult(
        planned=n_planned,
        written=n_planned,
        unchanged=len(unchanged),
        targets=all_targets,
        skipped=tuple(skipped),
        refreshed=tuple(refreshed),
        planned_rows=planned_rows,
    )


# ---------------------------------------------------------------------------
# revoke
# ---------------------------------------------------------------------------

def _fetch_raw_items(
    *,
    client,
    table_name: str,
    grant_keys: Sequence[str],
    product_id: str,
) -> dict[str, dict]:
    """BatchGetItem for specific grant_keys; returns grant_key → raw deserialized item.

    Loops on UnprocessedKeys just like ``load_grants``.  Used internally by ``revoke``
    to obtain full item state for the conditional Put workaround.
    """
    raw_keys = [
        {"grant_key": {"S": gk}, "product_id": {"S": product_id}}
        for gk in grant_keys
    ]
    if not raw_keys:
        return {}
    result: dict[str, dict] = {}
    pending = raw_keys[:]
    while pending:
        batch, pending = pending[:100], pending[100:]
        while True:
            resp = client.batch_get_item(RequestItems={table_name: {"Keys": batch, "ConsistentRead": True}})
            for raw in resp.get("Responses", {}).get(table_name, []):
                item = _d(raw)
                result[item["grant_key"]] = item
            unproc = resp.get("UnprocessedKeys", {}).get(table_name, {})
            if unproc:
                batch = list(unproc.get("Keys", []))
            else:
                break
    return result


def revoke(
    *,
    client,
    table_name: str,
    product_id: str,
    actor: str,
    now: datetime,
    request_id: str,
    vins: Sequence[str] = (),
    fleet_id: Optional[str] = None,
    expected_count: Optional[int] = None,
    dry_run: bool = False,
) -> GrantResult:
    """Revoke a product from VINs or a fleet.

    For VIN revokes (decisions.md 2026-11-09 item 1):
    * Active grant → state set to ``revoked`` (as before).
    * No row, or only an expired row → exclusion row written (state=revoked,
      no owner_fingerprint). This stops fleet-grant delivery for the VIN.
    * Already-revoked row → ``unchanged``.
    * ``planned`` counts both active revokes and new exclusion rows.

    Fleet revoke is unchanged: only active fleet grants are revoked; missing or
    already-revoked fleet grants are ``unchanged``.

    Implementation note: uses conditional ``Put`` (not ``Update``) inside the
    transaction because moto 5.0.10 has a bug that rejects ``Update`` operations
    in ``transact_write_items``.
    """
    # --- Validate: exactly one of vins / fleet_id ---
    if fleet_id is not None and vins:
        raise ValueError("Exactly one of vins or fleet_id must be given, not both")
    if fleet_id is None and not vins:
        raise ValueError("Exactly one of vins or fleet_id must be given")

    now_ts = _fmt(now)

    # --- Determine grant keys ---
    if fleet_id is not None:
        grant_keys_ordered: list[str] = [f"fleet#{fleet_id}"]
    else:
        grant_keys_ordered = [f"vin#{vin}" for vin in vins]

    # --- Fetch full raw items (needed for the Put reconstruction) ---
    raw_by_gk = _fetch_raw_items(
        client=client, table_name=table_name,
        grant_keys=grant_keys_ordered, product_id=product_id,
    )

    # --- Plan ---
    # Each entry: (grant_key, new_item_dict, cond_expr, cond_eav, cond_ean, before_state)
    planned: list[tuple[str, dict, str, dict, dict, str]] = []
    unchanged: list[str] = []

    if fleet_id is not None:
        # Fleet revoke: unchanged behavior (only revoke active fleet grants)
        gk = f"fleet#{fleet_id}"
        raw = raw_by_gk.get(gk)
        if raw is None or not _is_active(row_to_grant(raw), now):
            unchanged.append(gk)
        else:
            revoked_item = {
                **raw,
                "state": "revoked",
                "revoked_at": now_ts,
                "revoked_by": actor,
                "updated_at": now_ts,
            }
            planned.append((
                gk, revoked_item,
                "#st = :granted",
                {":granted": {"S": "granted"}},
                {"#st": "state"},
                "granted",
            ))
    else:
        # VIN revoke with exclusion-row logic (decisions.md item 1)
        for gk in grant_keys_ordered:
            raw = raw_by_gk.get(gk)
            if raw is None:
                # No row → write exclusion row
                exclusion = _build_exclusion_item(gk, product_id, actor, now_ts, request_id)
                cond, eav, ean = _grant_condition(None, now_ts)
                planned.append((gk, exclusion, cond, eav, ean, "none"))
            else:
                row = row_to_grant(raw)
                if row.state == "revoked":
                    # Already revoked → unchanged
                    unchanged.append(gk)
                elif _is_active(row, now):
                    # Active grant → normal revoke (reconstruct full item)
                    revoked_item = {
                        **raw,
                        "state": "revoked",
                        "revoked_at": now_ts,
                        "revoked_by": actor,
                        "updated_at": now_ts,
                    }
                    planned.append((
                        gk, revoked_item,
                        "#st = :granted",
                        {":granted": {"S": "granted"}},
                        {"#st": "state"},
                        "granted",
                    ))
                else:
                    # Expired (state=granted, expires_at in the past) → exclusion row
                    exclusion = _build_exclusion_item(gk, product_id, actor, now_ts, request_id)
                    cond, eav, ean = _grant_condition(row, now_ts)
                    planned.append((gk, exclusion, cond, eav, ean, "granted"))

    n_planned = len(planned)

    # --- expected_count check ---
    if expected_count is not None and expected_count != n_planned:
        raise CountMismatch(n_planned)

    all_targets = tuple(gk for gk, *_ in planned) + tuple(unchanged)
    planned_rows = tuple(row_to_grant(item) for _gk, item, *_rest in planned)

    if dry_run or not planned:
        return GrantResult(
            planned=n_planned, written=0, unchanged=len(unchanged), targets=all_targets,
            planned_rows=planned_rows,
        )

    # --- Build and commit chunks ---
    date_str = now.strftime("%Y-%m-%d")
    chunk_ops_list: list[list[dict]] = []
    audit_items_list: list[dict] = []

    for chunk_idx, i in enumerate(range(0, n_planned, _CHUNK_SIZE)):
        chunk = planned[i: i + _CHUNK_SIZE]
        ops: list[dict] = []
        chunk_gks: list[str] = []
        chunk_before: list[str] = []

        for gk, item, cond, eav, ean, before_state in chunk:
            chunk_gks.append(gk)
            chunk_before.append(before_state)
            put: dict = {
                "TableName": table_name,
                "Item": _s(item),
                "ConditionExpression": cond,
            }
            if eav:
                put["ExpressionAttributeValues"] = eav
            if ean:
                put["ExpressionAttributeNames"] = ean
            ops.append({"Put": put})

        chunk_ops_list.append(ops)
        audit_items_list.append({
            "grant_key": f"audit#{date_str}",
            "product_id": f"{now_ts}#{request_id}#{chunk_idx}",
            "action": "revoke",
            "actor": actor,
            "product": product_id,
            "targets": chunk_gks,
            "before": [
                {"target": gk, "state": bs}
                for gk, bs in zip(chunk_gks, chunk_before)
            ],
            "after": [{"target": gk, "state": "revoked"} for gk in chunk_gks],
            "count": len(chunk_gks),
            "request_id": request_id,
            "at": now_ts,
        })

    _commit_chunks(
        client=client, table_name=table_name,
        chunks=chunk_ops_list, audit_items=audit_items_list,
    )

    return GrantResult(
        planned=n_planned,
        written=n_planned,
        unchanged=len(unchanged),
        targets=all_targets,
        planned_rows=planned_rows,
    )
