# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Admin grants API contract test.

Invokes the real admin_grants.handler.handler on fixed moto data.

  UPDATE_GRANTS_CONTRACT=1 pytest ... test_grants_contract.py
      → regenerates modules/connected_services_ui/src/api/__fixtures__/grants-contract.json

  pytest ... test_grants_contract.py
      → asserts the fixture matches handler output on the same fixed inputs.

Killed mutants (each applied to a restored copy; confirmed to fail before restore):
  - Extra key added to list row in handler → test fails (key set mismatch)
  - `effect` dropped from grant preview body in handler → test fails (key count differs)
  - `_compute_effect_from_rule` patched to return empty lists → revoke_preview_effect and
    grant_preview_effect cases produce {"enrolled_vins_changed":[],"subscriptions":[]}
    instead of non-empty; fixture diff detected → test fails
  - `consent_state` always forced to "none" in handler list path → list_consented case
    produces all consent_state="none" instead of "granted"/"revoked"; fixture diff → test fails
"""
from __future__ import annotations

import difflib
import json
import os
import pathlib
import sys
from datetime import datetime, timezone
from unittest.mock import patch

import boto3
import pytest
from moto import mock_aws

_SUBSCRIPTIONS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _SUBSCRIPTIONS_DIR not in sys.path:
    sys.path.insert(0, _SUBSCRIPTIONS_DIR)

import admin_grants.handler as _h  # noqa: E402
from admin_grants.tests.conftest import (  # noqa: E402
    CONSUMER_ID, FLEET_ID, FLEET_REF, FLEET_TYPE, GRANTS_TABLE,
    LABEL, PRODUCT_ID, PROFILES_TABLE, SUBS_TABLE, CONSENT_TABLE,
    VEHICLES_TABLE, FLEETS_TABLE,
    VIN1, VIN2, SUB_ID,
    get_event, post_event,
)

# ---------------------------------------------------------------------------
# Fixed clock — 2026-11-10T12:00:00Z
# ---------------------------------------------------------------------------

_CI_NOW = datetime(2026, 11, 10, 12, 0, 0, tzinfo=timezone.utc)

# ---------------------------------------------------------------------------
# Extra VINs for the list case
# ---------------------------------------------------------------------------

_VIN_EXPIRED = "EXPTEST0000000001"   # grant has expires_at < _CI_NOW → "expired"
_VIN_REVOKED = "REVTEST0000000001"   # grant state = revoked → "revoked"
_N_PAD = 96                          # padding rows; together with the 5 above = 101
_PAD_FMT = "ZPADTEST{:09d}"          # Z,P,A,D,T,E,S,T + 9 digits = 17 chars (all valid VIN chars)

# ---------------------------------------------------------------------------
# Fixture path
# ---------------------------------------------------------------------------
# File: services/connectors/subscriptions/admin_grants/tests/test_grants_contract.py
# parents[5] = worktree root (cms-wt-cs-dp-a1/)

_FIXTURE_PATH = (
    pathlib.Path(__file__).parents[5]
    / "modules" / "connected_services_ui" / "src"
    / "api" / "__fixtures__" / "grants-contract.json"
)

# ---------------------------------------------------------------------------
# Env vars required by the handler
# ---------------------------------------------------------------------------

_ENV = {
    "DATA_GRANTS_TABLE_NAME": GRANTS_TABLE,
    "CONSENT_TABLE_NAME": CONSENT_TABLE,
    "VEHICLES_TABLE_NAME": VEHICLES_TABLE,
    "FLEETS_TABLE_NAME": FLEETS_TABLE,
    "SUBSCRIPTION_PLANE_TABLE_NAME": SUBS_TABLE,
    "SUBSCRIBER_PROFILES_TABLE_NAME": PROFILES_TABLE,
    "AWS_DEFAULT_REGION": "us-east-1",
    "DEPLOYMENT_STAGE": "staging",
}

# ---------------------------------------------------------------------------
# Fixed datetime — overrides only .now(); fromisoformat and all else inherited
# ---------------------------------------------------------------------------


class _FixedDatetime(datetime):
    @classmethod
    def now(cls, tz=None):  # type: ignore[override]
        return _CI_NOW


# ---------------------------------------------------------------------------
# DDB table creation (mirrors conftest.py exactly)
# ---------------------------------------------------------------------------


def _create_tables(client) -> None:
    client.create_table(
        TableName=GRANTS_TABLE,
        KeySchema=[
            {"AttributeName": "grant_key", "KeyType": "HASH"},
            {"AttributeName": "product_id", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "grant_key", "AttributeType": "S"},
            {"AttributeName": "product_id", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
        GlobalSecondaryIndexes=[{
            "IndexName": "product-index",
            "KeySchema": [
                {"AttributeName": "product_id", "KeyType": "HASH"},
                {"AttributeName": "grant_key", "KeyType": "RANGE"},
            ],
            "Projection": {"ProjectionType": "ALL"},
        }],
    )
    client.create_table(
        TableName=CONSENT_TABLE,
        KeySchema=[
            {"AttributeName": "pk", "KeyType": "HASH"},
            {"AttributeName": "sk", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "pk", "AttributeType": "S"},
            {"AttributeName": "sk", "AttributeType": "S"},
            {"AttributeName": "purpose", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
        GlobalSecondaryIndexes=[{
            "IndexName": "purpose-index",
            "KeySchema": [
                {"AttributeName": "purpose", "KeyType": "HASH"},
                {"AttributeName": "pk", "KeyType": "RANGE"},
            ],
            "Projection": {"ProjectionType": "ALL"},
        }],
    )
    client.create_table(
        TableName=VEHICLES_TABLE,
        KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
        AttributeDefinitions=[
            {"AttributeName": "vehicleId", "AttributeType": "S"},
            {"AttributeName": "vin", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
        GlobalSecondaryIndexes=[{
            "IndexName": "vin-index",
            "KeySchema": [{"AttributeName": "vin", "KeyType": "HASH"}],
            "Projection": {"ProjectionType": "KEYS_ONLY"},
        }],
    )
    client.create_table(
        TableName=FLEETS_TABLE,
        KeySchema=[{"AttributeName": "fleetId", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "fleetId", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    client.create_table(
        TableName=SUBS_TABLE,
        KeySchema=[{"AttributeName": "subscription_id", "KeyType": "HASH"}],
        AttributeDefinitions=[
            {"AttributeName": "subscription_id", "AttributeType": "S"},
            {"AttributeName": "consumer_id", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
        GlobalSecondaryIndexes=[{
            "IndexName": "ConsumerIdIndex",
            "KeySchema": [{"AttributeName": "consumer_id", "KeyType": "HASH"}],
            "Projection": {"ProjectionType": "ALL"},
        }],
    )
    client.create_table(
        TableName=PROFILES_TABLE,
        KeySchema=[{"AttributeName": "subscriber_id", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "subscriber_id", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )


def _seed_base(client) -> None:
    """Seed fleet, 2 vehicles, and subscriber profile — mirrors conftest."""
    client.put_item(
        TableName=FLEETS_TABLE,
        Item={
            "fleetId": {"S": FLEET_ID},
            "fleetType": {"S": FLEET_TYPE},
            "fleetName": {"S": "Last Mile Delivery (internal)"},
        },
    )
    client.put_item(
        TableName=VEHICLES_TABLE,
        Item={
            "vehicleId": {"S": "veh-00001"},
            "vin": {"S": VIN1},
            "fleetId": {"S": FLEET_ID},
            "sold_to": {"S": "CUST-001"},
        },
    )
    client.put_item(
        TableName=VEHICLES_TABLE,
        Item={
            "vehicleId": {"S": "veh-00002"},
            "vin": {"S": VIN2},
            "fleetId": {"S": FLEET_ID},
        },
    )
    client.put_item(
        TableName=PROFILES_TABLE,
        Item={
            "subscriber_id": {"S": CONSUMER_ID},
            "label": {"S": LABEL},
            "recipient_category": {"S": "fleet_platform"},
            "created_at": {"S": "2026-11-01T00:00:00.000Z"},
            "updated_at": {"S": "2026-11-01T00:00:00.000Z"},
        },
    )


# ---------------------------------------------------------------------------
# Grant/subscription seed helpers
# ---------------------------------------------------------------------------


def _put_grant(client, *, grant_key, state="granted", target_type="vin",
               granted_by="admin@example.com",
               granted_at="2026-11-01T00:00:00.000Z",
               revoked_at=None, expires_at=None, covered_owners=None,
               owner_fingerprint=None) -> None:
    item: dict = {
        "grant_key": {"S": grant_key},
        "product_id": {"S": PRODUCT_ID},
        "state": {"S": state},
        "target_type": {"S": target_type},
        "granted_at": {"S": granted_at},
        "granted_by": {"S": granted_by},
        "updated_at": {"S": granted_at},
        "request_id": {"S": "seed-001"},
    }
    if revoked_at:
        item["revoked_at"] = {"S": revoked_at}
        item["revoked_by"] = {"S": "admin@example.com"}
    if expires_at:
        item["expires_at"] = {"S": expires_at}
    if covered_owners is not None:
        item["covered_owners"] = {"M": {k: {"S": v} for k, v in covered_owners.items()}}
    if owner_fingerprint is not None:
        item["owner_fingerprint"] = {"S": owner_fingerprint}
    client.put_item(TableName=GRANTS_TABLE, Item=item)


def _put_subscription(client, *, vins=None, recipient_category="fleet_platform") -> None:
    item: dict = {
        "subscription_id": {"S": SUB_ID},
        "consumer_id": {"S": CONSUMER_ID},
        "product_id": {"S": PRODUCT_ID},
        "state": {"S": "active"},
    }
    if vins:
        item["vehicle_scope"] = {"SS": list(vins)}
    if recipient_category is not None:
        item["recipient_category"] = {"S": recipient_category}
    client.put_item(TableName=SUBS_TABLE, Item=item)


# ---------------------------------------------------------------------------
# Case seed functions
# ---------------------------------------------------------------------------


def _seed_list(client) -> None:
    """101 grant rows across all 5 states; handler returns 100 + next_cursor."""
    # fleet# sorts before vin#, so fleet row is always row 1 → state = "granted"
    _put_grant(client, grant_key=f"fleet#{FLEET_ID}", target_type="fleet",
               covered_owners={VIN1: "CUST-001", VIN2: "-"})
    # vin#EXP… sorts before vin#MRD → row 2 → state = "expired"
    _put_grant(client, grant_key=f"vin#{_VIN_EXPIRED}",
               expires_at="2026-01-01T00:00:00.000Z")
    # VIN1 is in subscription scope → state = "enrolled"
    _put_grant(client, grant_key=f"vin#{VIN1}")
    _put_subscription(client, vins=[VIN1])
    # VIN2 not in any subscription → state = "unclaimed"
    _put_grant(client, grant_key=f"vin#{VIN2}")
    # vin#REV… sorts before vin#ZPA → state = "revoked"
    _put_grant(client, grant_key=f"vin#{_VIN_REVOKED}", state="revoked",
               revoked_at="2026-11-01T00:00:00.000Z")
    # 96 padding rows so total = 101 and limit=100 forces a next_cursor
    for i in range(1, _N_PAD + 1):
        _put_grant(client, grant_key=f"vin#{_PAD_FMT.format(i)}")


def _seed_vin1_grant(client) -> None:
    _put_grant(client, grant_key=f"vin#{VIN1}")


# ---------------------------------------------------------------------------
# Extended constants for effect / consent cases
# ---------------------------------------------------------------------------

_FLEET_SUBJECT = f"fleet#{FLEET_ID}"
_PURPOSE = "energy_and_charging"
_VIN_UNRESV = "UNRESVTEST0000001"       # well-formed 17-char VIN, no vehicle row
_VIN1_FP = f"CUST-001|{_FLEET_SUBJECT}"  # ownership_fingerprint for VIN1


# ---------------------------------------------------------------------------
# Consent seed helper
# ---------------------------------------------------------------------------

def _put_fleet_consent_explicit(client) -> None:
    """Seed explicit granted fleet consent for energy_and_charging purpose."""
    client.put_item(
        TableName=CONSENT_TABLE,
        Item={
            "pk": {"S": f"subject#{_FLEET_SUBJECT}"},
            "sk": {"S": f"purpose#{_PURPOSE}"},
            "subject_key": {"S": _FLEET_SUBJECT},
            "subject_type": {"S": "fleet_customer"},
            "purpose": {"S": _PURPOSE},
            "state": {"S": "granted"},
            "explicit": {"BOOL": True},
            "granted_at": {"S": "2026-11-01T00:00:00.000Z"},
            "notice_version": {"S": "v1.0"},
            "channel": {"S": "fleet_agreement"},
            "updated_at": {"S": "2026-11-01T00:00:00.000Z"},
        },
    )


# ---------------------------------------------------------------------------
# Effect / consent seed functions (new contract cases)
# ---------------------------------------------------------------------------

def _seed_revoke_preview_effect(client) -> None:
    """VIN1 enrolled+granted (with correct owner_fingerprint)+explicitly consented.

    Revoking VIN1 flips deliver True→False for SUB_ID → effect non-empty.
    """
    _put_grant(client, grant_key=f"vin#{VIN1}", owner_fingerprint=_VIN1_FP)
    _put_subscription(client, vins=[VIN1])
    _put_fleet_consent_explicit(client)


def _seed_grant_preview_effect(client) -> None:
    """VIN1 enrolled+explicitly consented, NO grant yet.

    Granting VIN1 flips deliver False→True for SUB_ID → effect non-empty.
    """
    _put_subscription(client, vins=[VIN1])
    _put_fleet_consent_explicit(client)


def _seed_list_consented(client) -> None:
    """3-row list page: fleet + VIN1 (granted consent, held_by with label)
    + VIN2 (revoked consent via registered owner).
    """
    # Register VIN2 to a test owner → distinct subject_key from the fleet
    client.put_item(
        TableName=CONSENT_TABLE,
        Item={
            "pk": {"S": f"vin#{VIN2}"},
            "sk": {"S": "subject"},
            "owner_id": {"S": "OWN-REVK-TEST"},
        },
    )
    # Revoked consent for VIN2's owner subject → consent_state = "revoked"
    client.put_item(
        TableName=CONSENT_TABLE,
        Item={
            "pk": {"S": "subject#owner#OWN-REVK-TEST"},
            "sk": {"S": f"purpose#{_PURPOSE}"},
            "subject_key": {"S": "owner#OWN-REVK-TEST"},
            "subject_type": {"S": "owner"},
            "purpose": {"S": _PURPOSE},
            "state": {"S": "revoked"},
            "explicit": {"BOOL": True},
            "granted_at": {"S": "2026-11-01T00:00:00.000Z"},
            "revoked_at": {"S": "2026-11-05T00:00:00.000Z"},
            "notice_version": {"S": "v1.0"},
            "channel": {"S": "fleet_agreement"},
            "updated_at": {"S": "2026-11-05T00:00:00.000Z"},
        },
    )
    # Fleet consent (granted+explicit) → fleet row + VIN1: consent_state = "granted"
    _put_fleet_consent_explicit(client)
    # Fleet grant (vehicle_count = 2)
    _put_grant(client, grant_key=f"fleet#{FLEET_ID}", target_type="fleet",
               covered_owners={VIN1: "CUST-001", VIN2: "-"})
    # VIN1 enrolled (held_by with subscriber label)
    _put_grant(client, grant_key=f"vin#{VIN1}", owner_fingerprint=_VIN1_FP)
    # VIN2 unclaimed (revoked consent)
    _put_grant(client, grant_key=f"vin#{VIN2}")
    # Subscription with VIN1 in scope; profile already seeded in _seed_base
    _put_subscription(client, vins=[VIN1])


def _run_case_grant_conflict() -> dict:
    """Drive handler to 409 grant_conflict by patching _lib_grant to raise GrantConflict.

    moto cannot trigger a DDB TransactionCanceledException in a deterministic
    single-writer test, so the library call is patched per the fence allowance.
    """
    from _lib.grants import GrantConflict as _GC  # noqa: PLC0415
    _exc = _GC("test conflict", written=0)
    with mock_aws():
        _h._ddb_client = None
        client = boto3.client("dynamodb", region_name="us-east-1")
        _create_tables(client)
        _seed_base(client)
        with patch.dict(os.environ, _ENV):
            with patch("admin_grants.handler.datetime", _FixedDatetime):
                with patch("admin_grants.handler._lib_grant", side_effect=_exc):
                    resp = _h.handler(
                        post_event(body={"product_id": PRODUCT_ID, "vins": [VIN1]}),
                        None,
                    )
        _h._ddb_client = None
    return {"status": resp["statusCode"], "body": json.loads(resp["body"])}


# ---------------------------------------------------------------------------
# Case runner
# ---------------------------------------------------------------------------


def _run_case(seed_fn, event) -> dict:
    """Run handler on a fresh moto DDB with a fixed clock."""
    with mock_aws():
        _h._ddb_client = None
        client = boto3.client("dynamodb", region_name="us-east-1")
        _create_tables(client)
        _seed_base(client)
        if seed_fn is not None:
            seed_fn(client)
        with patch.dict(os.environ, _ENV):
            with patch("admin_grants.handler.datetime", _FixedDatetime):
                resp = _h.handler(event, None)
        _h._ddb_client = None
    return {"status": resp["statusCode"], "body": json.loads(resp["body"])}


# ---------------------------------------------------------------------------
# Build contract
# ---------------------------------------------------------------------------


def _build_contract() -> dict:
    return {
        # GET — 100 rows (all 5 states present) + next_cursor set
        "list": _run_case(
            _seed_list,
            get_event(product=PRODUCT_ID),
        ),
        # POST preview: VINs target
        "grant_preview_vins": _run_case(
            None,
            post_event(body={"product_id": PRODUCT_ID, "vins": [VIN1]}),
        ),
        # POST preview: fleet target — response includes vehicle_count
        "grant_preview_fleet": _run_case(
            None,
            post_event(body={"product_id": PRODUCT_ID, "fleet_ref": FLEET_REF}),
        ),
        # POST confirm grant
        "grant_confirm": _run_case(
            None,
            post_event(body={
                "product_id": PRODUCT_ID, "vins": [VIN1],
                "confirm": True, "expected_count": 1,
            }),
        ),
        # POST confirm grant with wrong expected_count → 409
        "grant_count_changed": _run_case(
            None,
            post_event(body={
                "product_id": PRODUCT_ID, "vins": [VIN1],
                "confirm": True, "expected_count": 5,
            }),
        ),
        # POST with invalid VIN characters → 400
        "grant_bad_vin": _run_case(
            None,
            post_event(body={"product_id": PRODUCT_ID, "vins": ["BAD-VIN!!"]}),
        ),
        # POST revoke preview
        "revoke_preview": _run_case(
            _seed_vin1_grant,
            post_event(
                body={"product_id": PRODUCT_ID, "vins": [VIN1]},
                resource="/admin/grants/revoke",
            ),
        ),
        # POST revoke confirm
        "revoke_confirm": _run_case(
            _seed_vin1_grant,
            post_event(
                body={
                    "product_id": PRODUCT_ID, "vins": [VIN1],
                    "confirm": True, "expected_count": 1,
                },
                resource="/admin/grants/revoke",
            ),
        ),
        # GET without operator group → 403
        "forbidden": _run_case(
            None,
            get_event(product=PRODUCT_ID, groups=()),
        ),
        # --- Extended cases: non-empty effect and non-"none" consent_state ---
        # POST revoke preview: enrolled+granted+consented VIN → effect non-empty
        "revoke_preview_effect": _run_case(
            _seed_revoke_preview_effect,
            post_event(body={"product_id": PRODUCT_ID, "vins": [VIN1]},
                       resource="/admin/grants/revoke"),
        ),
        # POST grant preview: enrolled+consented VIN with no grant → effect non-empty
        "grant_preview_effect": _run_case(
            _seed_grant_preview_effect,
            post_event(body={"product_id": PRODUCT_ID, "vins": [VIN1]}),
        ),
        # POST grant preview: well-formed VIN with no vehicle row → unresolved_vins
        "grant_preview_unresolved": _run_case(
            None,
            post_event(body={"product_id": PRODUCT_ID, "vins": [_VIN_UNRESV]}),
        ),
        # GET list page with granted+revoked consent_state and held_by with label
        "list_consented": _run_case(
            _seed_list_consented,
            get_event(product=PRODUCT_ID),
        ),
        # 409 grant_conflict (driven via patched library call; see _run_case_grant_conflict)
        "grant_conflict": _run_case_grant_conflict(),
    }


# ---------------------------------------------------------------------------
# Test
# ---------------------------------------------------------------------------


def test_grants_contract_file_matches_handlers() -> None:
    """grants-contract.json is the exact output of the real handler on fixed inputs.

    Killed mutants (applied to a copy, confirmed to fail, then restored):
    - Extra key added to list row in handler (e.g. raw_fleet_id exposed)
      → test fails: key set mismatch detected via diff
    - `effect` dropped from grant_preview_vins body
      → test fails: body key count differs from fixture
    """
    contract = _build_contract()

    # Security review g5 cycle 1 W1: the fixture's stored rows carry operator emails
    # (`granted_by`/`revoked_by`); no case the screens render from may carry one, so a
    # regenerate can't freeze a leak into the contract. Checked before the regenerate.
    contract_text = json.dumps(contract, ensure_ascii=False)
    assert "@" not in contract_text, "an operator email reached a grants response"
    assert '"granted_by"' not in contract_text and '"revoked_by"' not in contract_text

    if os.environ.get("UPDATE_GRANTS_CONTRACT") == "1":
        _FIXTURE_PATH.parent.mkdir(parents=True, exist_ok=True)
        _FIXTURE_PATH.write_text(
            json.dumps(contract, indent=2, ensure_ascii=False) + "\n"
        )
        pytest.skip(
            "grants-contract.json regenerated — "
            "re-run without UPDATE_GRANTS_CONTRACT=1 to assert"
        )

    assert _FIXTURE_PATH.exists(), (
        f"grants-contract.json not found at {_FIXTURE_PATH}.\n"
        "Run with UPDATE_GRANTS_CONTRACT=1 to generate it."
    )
    # Text, not parsed values (review g5 cycle 1 A-W6): Python's `True == 1` would let a
    # bool-to-int drift through, and the portal's `=== true` checks would see it.
    on_disk_text = _FIXTURE_PATH.read_text()
    expected_text = json.dumps(contract, indent=2, ensure_ascii=False) + "\n"
    if on_disk_text != expected_text:
        diff = "\n".join(difflib.unified_diff(
            on_disk_text.splitlines(),
            expected_text.splitlines(),
            fromfile="on_disk", tofile="from_handler", lineterm="",
        ))
        pytest.fail(
            "grants-contract.json does not match handler output.\n"
            "Run with UPDATE_GRANTS_CONTRACT=1 to regenerate.\n\n"
            + diff
        )
