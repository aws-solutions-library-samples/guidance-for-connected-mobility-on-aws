# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Model-manifest checks shared by the seeds (spec ``.kiro/specs/2026-12-07-retire-cms-fleet-model`` D2, D6, D10; T1.2).

- :func:`require_active_model`: a seed that writes vehicle rows directly calls it before its first write, so a car
  can only name an ACTIVE model (D2). Same version rule as ``main_api._load_model_manifest`` (highest ACTIVE
  ``modelManifestVersion``, int-cast with a string fallback), but the Scan follows ``LastEvaluatedKey``.
- :func:`check_activation`: a row may be ACTIVE only when its ``decoderManifestRef`` has a published
  ``CURRENT_BUILD`` pointer and equals the ref of the model's current highest ACTIVE version (D6's same-ref rule); a
  RETIRED row never. ``seed_model_manifests.py --activate`` (DRAFT rows only) uses it; the data-processing API carries a
  copy (separate Lambda bundle).
- :func:`active_models_naming`: the ACTIVE rows naming a decoder manifest ref; ``--unpublish`` refuses while any
  exists (D6).

All read only; none writes. The tables are boto3 ``Table`` resources.
"""
from __future__ import annotations

from typing import Iterable, List, Optional


class ModelNotActive(Exception):
    """No ACTIVE row for the model. ``statuses`` lists the statuses its rows have (empty: no row at all)."""

    def __init__(self, name: str, statuses: Iterable):
        self.name = name
        self.statuses = sorted(str(s) for s in statuses)
        found = ", ".join(self.statuses) if self.statuses else "no rows"
        super().__init__(f"model {name!r} has no ACTIVE version ({found})")


class ActivationRefused(Exception):
    """A model row may not become ACTIVE. ``reason`` is one of the ``REASON_*`` codes."""

    def __init__(self, name: str, version, reason: str, detail: str = ""):
        self.name, self.version, self.reason, self.detail = name, str(version), reason, detail
        super().__init__(f"model {name!r} version {self.version}: {reason}" + (f" ({detail})" if detail else ""))


REASON_NO_ROW = "no_row"
REASON_RETIRED = "model_retired"
REASON_NO_REF = "no_decoder_manifest_ref"
REASON_NOT_PUBLISHED = "ref_not_published"
REASON_REF_CHANGE = "MODEL_REF_CHANGE"


def _version_key(item: dict):
    v = item.get("modelManifestVersion", "0")
    try:
        return (1, int(v))
    except (ValueError, TypeError):
        return (0, str(v))


def model_rows(table, name: str) -> List[dict]:
    """Every row of one model (``sk = MODEL#<name>``), over all Scan pages."""
    kwargs = {
        "FilterExpression": "sk = :sk",
        "ExpressionAttributeValues": {":sk": f"MODEL#{name}"},
        "ConsistentRead": True,
    }
    rows: List[dict] = []
    while True:
        resp = table.scan(**kwargs)
        rows.extend(resp.get("Items", []))
        if "LastEvaluatedKey" not in resp:
            return rows
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def active_models_naming(model_table, ref: str) -> List[dict]:
    """Every ACTIVE model row (any model, any version) whose ``decoderManifestRef`` is ``ref``, over all Scan pages.

    Not only each model's highest ACTIVE version: a lower ACTIVE version still names the ref, and
    ``generate_decoder_manifest.py --unpublish`` refuses while any row does (spec D6). The rows are re-checked here
    after the server-side filter, so the result never depends on the filter alone.
    """
    kwargs = {
        "FilterExpression": "#st = :active AND decoderManifestRef = :ref",
        "ExpressionAttributeNames": {"#st": "status"},
        "ExpressionAttributeValues": {":active": "ACTIVE", ":ref": ref},
        "ConsistentRead": True,
    }
    rows: List[dict] = []
    while True:
        resp = model_table.scan(**kwargs)
        rows.extend(r for r in resp.get("Items", [])
                    if r.get("status") == "ACTIVE" and r.get("decoderManifestRef") == ref)
        if "LastEvaluatedKey" not in resp:
            return rows
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def highest_active(rows: List[dict]) -> Optional[dict]:
    """The ACTIVE row with the highest version, or None."""
    active = [r for r in rows if r.get("status") == "ACTIVE"]
    return max(active, key=_version_key) if active else None


def require_active_model(table, name: str) -> dict:
    """The model's highest ACTIVE row; :class:`ModelNotActive` when it has none (DRAFT, RETIRED or no row)."""
    rows = model_rows(table, name)
    best = highest_active(rows)
    if best is None:
        raise ModelNotActive(name, [r.get("status") for r in rows])
    return best


def published_pointer(decoder_table, ref: str) -> Optional[dict]:
    """The ``CURRENT_BUILD`` item of ``DECODER#<ref>#1`` when it is a usable pointer, else None.

    Usable: a ``syncId`` whose base (before the last ``@``) is ``ref``, and an ``s3Key`` (a pointer without one is a
    SKIP for the resolver, spec D3).
    """
    item = decoder_table.get_item(
        Key={"pk": f"DECODER#{ref}#1", "sk": "CURRENT_BUILD"}, ConsistentRead=True,
    ).get("Item")
    if not item:
        return None
    sync_id, s3_key = item.get("syncId"), item.get("s3Key")
    if not isinstance(sync_id, str) or "@" not in sync_id or sync_id.rsplit("@", 1)[0] != ref:
        return None
    if not isinstance(s3_key, str) or not s3_key:
        return None
    return item


def check_activation(model_table, decoder_table, name: str, version) -> dict:
    """The row ``(name, version)`` when it may be ACTIVE; :class:`ActivationRefused` otherwise.

    Refuses when the row doesn't exist, is RETIRED (a retired model stays a record, D2), has no
    ``decoderManifestRef``, names a ref other than the model's current highest ACTIVE version's
    (``MODEL_REF_CHANGE``), or names a ref without a published pointer. The DRAFT-only rule of ``--activate`` (only the
    seed's own DRAFT rows move, D10) is the caller's: an ACTIVE row passes here, since activating it changes nothing.
    """
    rows = model_rows(model_table, name)
    row = next((r for r in rows if str(r.get("modelManifestVersion")) == str(version)), None)
    if row is None:
        raise ActivationRefused(name, version, REASON_NO_ROW)
    if row.get("status") == "RETIRED":
        raise ActivationRefused(name, version, REASON_RETIRED)
    ref = row.get("decoderManifestRef")
    if not isinstance(ref, str) or not ref.strip():
        raise ActivationRefused(name, version, REASON_NO_REF)
    current = highest_active(rows)
    if current is not None and current.get("decoderManifestRef") != ref:
        raise ActivationRefused(
            name, version, REASON_REF_CHANGE,
            f"ACTIVE version {current.get('modelManifestVersion')} names {current.get('decoderManifestRef')!r}",
        )
    if published_pointer(decoder_table, ref) is None:
        raise ActivationRefused(name, version, REASON_NOT_PUBLISHED, f"DECODER#{ref}#1 has no usable CURRENT_BUILD")
    return row
