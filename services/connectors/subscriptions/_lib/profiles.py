# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Subscriber profile store.

Spec `.kiro/specs/2026-11-09-cs-data-products/interfaces.md` § `_lib/profiles.py`.

Table env: ``SUBSCRIBER_PROFILES_TABLE_NAME`` (no fallback — same discipline as
every other table-name helper in this service; refusing to guess prevents a
misconfigured Lambda from silently targeting the wrong stage's data).

Profile item: PK ``subscriber_id`` (string, the Cognito sub), attrs ``label``,
``recipient_category``, ``created_at``, ``updated_at``.

Writes use the low-level DynamoDB client and ``boto3.dynamodb.types.TypeSerializer``,
consistent with grants.py and consent.py in this _lib layer.
"""
from __future__ import annotations

import os
import re
from typing import Sequence

from boto3.dynamodb.types import TypeDeserializer, TypeSerializer

# ---------------------------------------------------------------------------
# Validation constants (exported so admin_provision_subscriber can import them
# without re-deriving the same rules).
# ---------------------------------------------------------------------------

#: Label pattern — printable ASCII minus the most-abused injection characters.
#: Email shapes are separately refused even though '@' already fails this pattern,
#: so the error message is specific.
LABEL_RE: re.Pattern = re.compile(r"^[A-Za-z0-9 ()&,./-]{1,60}$")

#: Valid recipient categories.  Mirrors the catalog's ``recipient_categories``
#: list (products.json 2.0.0).  If the catalog gains a new category this set
#: must be updated to match.
VALID_RECIPIENT_CATEGORIES: frozenset[str] = frozenset(
    {
        "fleet_platform",
        "insurer",
        "energy_partner",
        "repair_network",
        "consumer_reporting",
    }
)


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class ProfileValidationError(ValueError):
    """Raised by ``validate_profile_inputs`` and ``put_profile`` on bad input.

    Subclasses ``ValueError`` so callers can catch either specifically.
    """


# ---------------------------------------------------------------------------
# Validation (pure — no I/O)
# ---------------------------------------------------------------------------


def validate_profile_inputs(*, label: str, recipient_category: str) -> None:
    """Validate *label* and *recipient_category*; raise ``ProfileValidationError`` on failure.

    Exported so ``admin_provision_subscriber._validate_body`` can call it
    before any Cognito I/O — keeping the validation logic in one place.

    Args:
        label: Human-readable name for the subscriber.
        recipient_category: Catalog category for the subscriber.

    Raises:
        ProfileValidationError: when either value is invalid.
    """
    # Email check first — '@' fails the regex anyway, but the specific message
    # tells the caller exactly what went wrong.
    if "@" in label:
        raise ProfileValidationError("label must not be an email address")
    if not LABEL_RE.match(label):
        raise ProfileValidationError(
            f"label {label!r} does not match required pattern "
            r"^[A-Za-z0-9 ()&,./-]{1,60}$"
        )
    if recipient_category not in VALID_RECIPIENT_CATEGORIES:
        raise ProfileValidationError(
            f"unknown recipient_category {recipient_category!r}; "
            f"valid: {sorted(VALID_RECIPIENT_CATEGORIES)}"
        )


# ---------------------------------------------------------------------------
# Env helper
# ---------------------------------------------------------------------------


def profiles_table_name() -> str:
    """Resolve the profiles table name from env; raise ``RuntimeError`` when unset.

    No stage-derived fallback — same policy as ``subscription_crud.handler._table_name``
    and ``admin_provision_subscriber.handler._required_env``.
    """
    name = os.environ.get("SUBSCRIBER_PROFILES_TABLE_NAME", "").strip()
    if not name:
        raise RuntimeError(
            "SUBSCRIBER_PROFILES_TABLE_NAME is unset — refusing to fall back "
            "to a stage-derived default (see subscription_crud/handler.py _table_name())"
        )
    return name


# ---------------------------------------------------------------------------
# I/O
# ---------------------------------------------------------------------------

_ser = TypeSerializer()
_des = TypeDeserializer()


def put_profile(
    *,
    client,
    table_name: str,
    consumer_id: str,
    label: str,
    recipient_category: str,
    now: str,
) -> None:
    """Write (or replace) the subscriber profile for *consumer_id*.

    Validates *label* and *recipient_category* before any DDB call; raises
    ``ProfileValidationError`` on invalid input.

    Args:
        client: Low-level boto3 DynamoDB client.
        table_name: Profiles table name (from ``profiles_table_name()``).
        consumer_id: Cognito sub of the subscriber.
        label: Human-readable subscriber name.
        recipient_category: Catalog category (must be in ``VALID_RECIPIENT_CATEGORIES``).
        now: ISO-8601 UTC timestamp string for ``created_at`` / ``updated_at``.
    """
    validate_profile_inputs(label=label, recipient_category=recipient_category)
    item = {
        "subscriber_id": consumer_id,
        "label": label,
        "recipient_category": recipient_category,
        "created_at": now,
        "updated_at": now,
    }
    client.put_item(
        TableName=table_name,
        Item={k: _ser.serialize(v) for k, v in item.items()},
    )


def get_profile(*, client, table_name: str, consumer_id: str) -> dict | None:
    """Return the profile for *consumer_id*, or ``None`` if absent.

    Args:
        client: Low-level boto3 DynamoDB client.
        table_name: Profiles table name.
        consumer_id: Cognito sub to look up.

    Returns:
        Deserialized profile dict, or ``None`` if no item exists.
    """
    resp = client.get_item(
        TableName=table_name,
        Key={"subscriber_id": {"S": consumer_id}},
    )
    raw = resp.get("Item")
    if not raw:
        return None
    return {k: _des.deserialize(v) for k, v in raw.items()}


def get_profiles(
    *,
    client,
    table_name: str,
    consumer_ids: Sequence[str],
) -> dict[str, dict]:
    """Batch-fetch profiles for multiple consumer IDs.

    Returns a dict keyed by ``consumer_id``.  IDs that have no profile row are
    absent from the result (not present with ``None``).  Loops
    ``UnprocessedKeys`` to ensure all requested items are returned.

    Args:
        client: Low-level boto3 DynamoDB client.
        table_name: Profiles table name.
        consumer_ids: Sequence of Cognito subs to look up.

    Returns:
        ``{consumer_id: profile_dict}`` for every ID that has a profile.
    """
    if not consumer_ids:
        return {}

    result: dict[str, dict] = {}
    keys = [{"subscriber_id": {"S": cid}} for cid in consumer_ids]

    for i in range(0, len(keys), 100):
        batch = keys[i : i + 100]
        resp = client.batch_get_item(
            RequestItems={table_name: {"Keys": batch}}
        )
        for raw in resp.get("Responses", {}).get(table_name, []):
            item = {k: _des.deserialize(v) for k, v in raw.items()}
            result[item["subscriber_id"]] = item

        # Handle throttling/partial responses.
        unprocessed = resp.get("UnprocessedKeys") or {}
        while unprocessed:
            resp = client.batch_get_item(RequestItems=unprocessed)
            for raw in resp.get("Responses", {}).get(table_name, []):
                item = {k: _des.deserialize(v) for k, v in raw.items()}
                result[item["subscriber_id"]] = item
            unprocessed = resp.get("UnprocessedKeys") or {}

    return result
