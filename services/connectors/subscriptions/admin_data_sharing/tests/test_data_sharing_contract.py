# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Data-sharing admin API contract test (task 5.A2).

Invokes the real admin_data_sharing.handler on fixed moto data.

  UPDATE_DATA_SHARING_CONTRACT=1 pytest ... test_data_sharing_contract.py
      → regenerates modules/connected_services_ui/src/api/__fixtures__/data-sharing-contract.json

  pytest ... test_data_sharing_contract.py
      → asserts the fixture matches handler output on the same fixed inputs.

Killed mutants (applied, broke test, then restored):
  M1: added "extra_key": "extra" to a delivery subscription row in the handler
      → test_data_sharing_contract_file_matches_handlers FAILED ✓
      (on-disk has no extra_key; handler output has it → diff)
  M2: dropped "history" key from _handle_consent_vehicle response
      → test_data_sharing_contract_file_matches_handlers FAILED ✓
      (on-disk has history; handler output omits it → diff)
"""
from __future__ import annotations

import datetime as _real_dt
import difflib
import json
import os
import pathlib
from unittest.mock import patch

import pytest

import admin_data_sharing.handler as handler_mod
from admin_data_sharing.tests.conftest import (
    CONSUMER_ID,
    FLEET_ID,
    PRODUCT_ID,
    PRODUCT_PURPOSE,
    PROFILES_TABLE,
    SUBS_TABLE,
    SUB_ID,
    VIN1,
    VIN2,
    VEHICLES_TABLE,
    consent_coverage_event,
    consent_requests_event,
    consent_vehicle_event,
    coverage_event,
    delivery_event,
    seed_fleet_consent,
    seed_fleet_grant,
    seed_stats,
    seed_subscription,
)

# ---------------------------------------------------------------------------
# Fixed clock — 2026-11-15T12:00:00Z
# ---------------------------------------------------------------------------

FIXED_NOW = _real_dt.datetime(2026, 11, 15, 12, 0, 0, tzinfo=_real_dt.timezone.utc)
FIXED_DATE = FIXED_NOW.date()


class _FixedDatetime(_real_dt.datetime):
    """datetime subclass that freezes now() so two runs produce identical bytes."""

    @classmethod
    def now(cls, tz=None):  # type: ignore[override]
        return FIXED_NOW if tz is None else FIXED_NOW.astimezone(tz)


# ---------------------------------------------------------------------------
# Extra test-data constants (not in conftest)
# ---------------------------------------------------------------------------

VIN3 = "MRDN0000001000005"           # NOT in vehicles table → not_granted
VIN_OWNER = "MRDN0000001000006"      # in vehicles table; will get owner registry
VEHICLE_ID_OWNER = "veh-owner-01"
OWNER_ID = "OWNER-001"
SUB_WITH_TERMS = "sub-with-terms"
CONSUMER_WITH_TERMS = "consumer-with-terms"
LABEL_WITH_TERMS = "Partner Insurer"

# Fixed timestamps for consent history (passed as effective_at → deterministic sk)
_T_GRANT = _real_dt.datetime(2026, 11, 10, 10, 0, 0, tzinfo=_real_dt.timezone.utc)
_T_REVOKE = _real_dt.datetime(2026, 11, 12, 10, 0, 0, tzinfo=_real_dt.timezone.utc)

# Fixed last_pull_at values (passed to seed_stats → deterministic delivery response)
_PULL_TS_A = "2026-11-15T11:00:00.000Z"   # sub-00001
_PULL_TS_B = "2026-11-15T10:00:00.000Z"   # sub-with-terms

# ---------------------------------------------------------------------------
# Fixture path
# ---------------------------------------------------------------------------

_FIXTURE_PATH = (
    pathlib.Path(__file__).parents[5]
    / "modules" / "connected_services_ui" / "src"
    / "api" / "__fixtures__" / "data-sharing-contract.json"
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _body(resp: dict) -> object:
    return json.loads(resp["body"])


def _entry(resp: dict) -> dict:
    return {"status": resp["statusCode"], "body": _body(resp)}


def _invoke(event: dict) -> dict:
    """Call the real handler with FIXED_NOW patched in."""
    with patch("admin_data_sharing.handler.datetime", _FixedDatetime):
        return handler_mod.handler(event, None)


# ---------------------------------------------------------------------------
# Build contract
# ---------------------------------------------------------------------------


def _build_contract(ddb) -> dict:
    """Seed all state and invoke every route; return the contract dict."""
    from _lib import consent as c_mod

    # --- Extra fixtures not provided by conftest.ddb ---

    # VIN_OWNER: fleet vehicle that will gain an owner registry entry
    ddb.put_item(TableName=VEHICLES_TABLE, Item={
        "vehicleId": {"S": VEHICLE_ID_OWNER},
        "vin": {"S": VIN_OWNER},
        "fleetId": {"S": FLEET_ID},
    })

    # Profile for the subscriber-with-terms row
    ddb.put_item(TableName=PROFILES_TABLE, Item={
        "subscriber_id": {"S": CONSUMER_WITH_TERMS},
        "label": {"S": LABEL_WITH_TERMS},
        "recipient_category": {"S": "insurer"},
        "created_at": {"S": "2026-11-01T00:00:00.000Z"},
        "updated_at": {"S": "2026-11-01T00:00:00.000Z"},
    })

    # --- Subscriptions ---

    # Sub without terms (uses conftest CONSUMER_ID → label "Acme Fleet Platform")
    # VINs: VIN1 (fleet grant + fleet consent → deliver), VIN2 (fleet grant, same
    # fleet consent → also delivers; withheld in stats reflects a past pull),
    # VIN3 (not in vehicles table → not_granted)
    seed_subscription(ddb, vins=(VIN1, VIN2, VIN3))

    # Sub with every terms field
    ddb.put_item(TableName=SUBS_TABLE, Item={
        "subscription_id": {"S": SUB_WITH_TERMS},
        "consumer_id": {"S": CONSUMER_WITH_TERMS},
        "product_id": {"S": PRODUCT_ID},
        "state": {"S": "active"},
        "vehicle_scope": {"SS": [VIN1, VIN2]},
        "recipient_category": {"S": "insurer"},
        "tier": {"S": "Premium"},
        "schema_version": {"S": "1.0.0"},
        "terms_version": {"S": "v2.0"},
        "terms_accepted_at": {"S": "2026-11-02T00:00:00.000Z"},
        "created_at": {"S": "2026-11-02T00:00:00.000Z"},
    })

    # Sub created before Group 3: no recipient_category, no terms, no scope, and its
    # subscriber has no profile (review g5 cycle 1 A-W1/A-W2: null, null, 0).
    ddb.put_item(TableName=SUBS_TABLE, Item={
        "subscription_id": {"S": "sub-bare-0003"},
        "consumer_id": {"S": "consumer-without-profile"},
        "product_id": {"S": PRODUCT_ID},
        "state": {"S": "active"},
        "created_at": {"S": "2026-10-01T00:00:00.000Z"},
    })

    # --- Grants & consent ---

    # Fleet grant covering VIN1 (sold_to=CUST-001) and VIN2 (no sold_to)
    seed_fleet_grant(ddb)

    # Fleet consent for fleet#FLEET_ID/energy_and_charging (granted)
    # → both VIN1 and VIN2 resolve to fleet#FLEET_ID and will deliver
    seed_fleet_consent(ddb, state="granted")

    # --- Stats (day fixed at FIXED_DATE; last_pull_at fixed strings) ---

    # sub-00001: delivered VIN1; withheld VIN2 (no_consent from an earlier pull)
    # and VIN3 (not_granted).  Two distinct withheld reasons with VIN lists.
    seed_stats(
        ddb,
        sub_id=SUB_ID,
        day=FIXED_DATE,
        delivered=1,
        vins_delivered=[VIN1],
        withheld={"no_consent": 1, "not_granted": 1},
        vins_withheld={"no_consent": [VIN2], "not_granted": [VIN3]},
        last_pull_at=_PULL_TS_A,
    )

    # sub-with-terms: delivered VIN1 and VIN2
    seed_stats(
        ddb,
        sub_id=SUB_WITH_TERMS,
        day=FIXED_DATE,
        delivered=2,
        vins_delivered=[VIN1, VIN2],
        last_pull_at=_PULL_TS_B,
    )

    # --- Owner registry + consent history for VIN_OWNER ---

    c_mod.register_owner(
        client=ddb,
        table_name="test-consent",
        vin=VIN_OWNER,
        owner_id=OWNER_ID,
        actor="test-actor",
        now=_T_GRANT,
        request_id="reg-001",
    )
    # Grant first
    c_mod.record_consent(
        client=ddb,
        table_name="test-consent",
        subject_key=f"owner#{OWNER_ID}",
        purpose=PRODUCT_PURPOSE,
        state="granted",
        explicit=True,
        notice_version="v1.0",
        channel="companion_app",
        actor="test-actor",
        now=_T_GRANT,
        request_id="con-grant-001",
    )
    # Then revoke → history now has two events (granted then revoked)
    c_mod.record_consent(
        client=ddb,
        table_name="test-consent",
        subject_key=f"owner#{OWNER_ID}",
        purpose=PRODUCT_PURPOSE,
        state="revoked",
        explicit=True,
        notice_version="v1.0",
        channel="companion_app",
        actor="test-actor",
        now=_T_REVOKE,
        request_id="con-revoke-001",
    )

    # --- DSRs: three states (received, in_progress, completed) × two regimes ---

    # DSR1: access / ccpa / received — overdue (50 days > 45-day CCPA window)
    c_mod.create_dsr(
        client=ddb, table_name="test-consent",
        request_type="access", regime="ccpa",
        subject_key=f"fleet#{FLEET_ID}",
        received_at=FIXED_NOW - _real_dt.timedelta(days=50),
        state="received",
        actor="test-actor", now=FIXED_NOW, request_id="dsr-contract-001",
    )
    # DSR2: deletion / gdpr / in_progress — not overdue (1-month window, 10 days in)
    c_mod.create_dsr(
        client=ddb, table_name="test-consent",
        request_type="deletion", regime="gdpr",
        subject_key=f"fleet#{FLEET_ID}",
        received_at=FIXED_NOW - _real_dt.timedelta(days=10),
        state="in_progress",
        actor="test-actor", now=FIXED_NOW, request_id="dsr-contract-002",
    )
    # DSR3: opt_out_of_sharing / ccpa / completed — not overdue (state = completed)
    c_mod.create_dsr(
        client=ddb, table_name="test-consent",
        request_type="opt_out_of_sharing", regime="ccpa",
        subject_key=f"owner#{OWNER_ID}",
        received_at=FIXED_NOW - _real_dt.timedelta(days=60),
        state="completed",
        actor="test-actor", now=FIXED_NOW, request_id="dsr-contract-003",
    )

    # -------------------------------------------------------------------
    # Invoke handlers and build contract cases
    # -------------------------------------------------------------------

    # 1. coverage: funnel from live eval, withheld from stats (two reasons + VIN lists)
    coverage_resp = _invoke(coverage_event())

    # 2. delivery: two subs, one with every terms field.
    # Sort subscriptions by subscription_id for deterministic order across DDB scan calls.
    delivery_resp = _invoke(delivery_event())
    delivery_body = json.loads(delivery_resp["body"])
    delivery_body["subscriptions"].sort(key=lambda s: s["subscription_id"])
    delivery_case = {"status": delivery_resp["statusCode"], "body": delivery_body}

    # 3. consent_coverage: per-purpose valid/revoked/never_asked counts
    consent_coverage_resp = _invoke(consent_coverage_event())

    # 4. consent_vehicle_owner: VIN_OWNER has owner registry + grant then revoke → 2 history events
    consent_owner_resp = _invoke(consent_vehicle_event(vin=VIN_OWNER))

    # 5. consent_vehicle_fleet: VIN2 has no owner registry → fleet subject
    consent_fleet_resp = _invoke(consent_vehicle_event(vin=VIN2))

    # 6. consent_requests: three DSRs (received/in_progress/completed), ccpa + gdpr
    consent_requests_resp = _invoke(consent_requests_event())

    # 7. forbidden: missing group → 403
    forbidden_resp = _invoke(coverage_event(groups=()))

    return {
        "coverage": _entry(coverage_resp),
        "delivery": delivery_case,
        "consent_coverage": _entry(consent_coverage_resp),
        "consent_vehicle_owner": _entry(consent_owner_resp),
        "consent_vehicle_fleet": _entry(consent_fleet_resp),
        "consent_requests": _entry(consent_requests_resp),
        "forbidden": _entry(forbidden_resp),
    }


# ---------------------------------------------------------------------------
# Test
# ---------------------------------------------------------------------------


def test_data_sharing_contract_file_matches_handlers(ddb) -> None:
    """data-sharing-contract.json is the exact output of the real handlers on fixed inputs.

    Killed mutants:
    - "extra_key": "extra" added to a delivery subscription dict in the handler
      → test fails (key present in handler output, absent on disk)
    - "history" key dropped from _handle_consent_vehicle response
      → test fails (key absent in handler output, present on disk)
    """
    contract = _build_contract(ddb)

    if os.environ.get("UPDATE_DATA_SHARING_CONTRACT") == "1":
        _FIXTURE_PATH.parent.mkdir(parents=True, exist_ok=True)
        _FIXTURE_PATH.write_text(
            json.dumps(contract, indent=2, ensure_ascii=False) + "\n"
        )
        pytest.skip(
            "data-sharing-contract.json regenerated — "
            "re-run without UPDATE_DATA_SHARING_CONTRACT=1 to assert"
        )

    assert _FIXTURE_PATH.exists(), (
        f"data-sharing-contract.json not found at {_FIXTURE_PATH}.\n"
        "Run with UPDATE_DATA_SHARING_CONTRACT=1 to generate it."
    )
    # Text, not parsed values (review g5 cycle 1 A-W6): Python's `True == 1` would let a
    # bool-to-int drift through, and the portal's `=== true` checks would see it.
    on_disk_text = _FIXTURE_PATH.read_text()
    expected_text = json.dumps(contract, indent=2, ensure_ascii=False) + "\n"
    if on_disk_text != expected_text:
        diff = "\n".join(difflib.unified_diff(
            on_disk_text.splitlines(),
            expected_text.splitlines(),
            fromfile="on_disk", tofile="from_handlers", lineterm="",
        ))
        pytest.fail(
            "data-sharing-contract.json does not match handler output.\n"
            "Run with UPDATE_DATA_SHARING_CONTRACT=1 to regenerate.\n\n" + diff
        )
