# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The entitlement rule: a record reaches a subscriber only if every condition holds.

Spec `.kiro/specs/2026-11-09-cs-data-products/spec.md` D1-D9 and decisions.md
("Reason set and fleet-grant ownership"). PRD M8: each condition has a test that
withholds with its reason, and each is mutation-checked.

Conventions in this file:
* ``T0`` is the record's collection time; ``NOW`` is the pull.
* Every "withholds" test starts from ``_ok()`` (which delivers) and breaks one fact,
  so a test can only pass because of the fact it names.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from _lib.entitlement import (
    REASON_BELOW_MIN_GROUP,
    REASON_CONSENT_REVOKED,
    REASON_FORMAT,
    REASON_INACTIVE,
    REASON_NO_CONSENT,
    REASON_NOT_ENROLLED,
    REASON_NOT_GRANTED,
    REASON_OWNERSHIP_CHANGED,
    REASON_RECIPIENT_BARRED,
    ConsentState,
    Decision,
    GrantRow,
    VehicleFacts,
    evaluate_aggregate_row,
    evaluate_vin,
    ownership_fingerprint,
    recipient_barred,
)

VIN = "MRDN0000001000003"
OTHER_VIN = "MRDN0000001000004"
FLEET = "demo-lastmile-delivery"
FLEET_SUBJECT = f"fleet#{FLEET}"
OWNER_SUBJECT = "owner#DRV-MRDN-0015"
SOLD_TO = "CUST-004000DA"

T0 = datetime(2026, 11, 5, 12, 0, tzinfo=timezone.utc)
NOW = datetime(2026, 11, 9, 12, 0, tzinfo=timezone.utc)
BEFORE = T0 - timedelta(days=10)
BETWEEN = T0 + timedelta(days=1)  # after collection, before the pull

#: As `_lib/catalog.restrictions` returns it: one key per known recipient category.
RESTRICTIONS = {
    "fleet_platform": [],
    "insurer": [],
    "energy_partner": [],
    "repair_network": [],
    "consumer_reporting": ["precise_location", "driving_behavior"],
}

PRODUCT = {
    "product_id": "charging-sessions-v1",
    "status": "active",
    "purpose": "energy_and_charging",
    "personal_data": True,
    "data_categories": ["charging_sessions"],
    "consent_requirement": "standard",
}
SENSITIVE_PRODUCT = {
    "product_id": "driving-behavior-v1",
    "status": "active",
    "purpose": "insurance",
    "personal_data": True,
    "data_categories": ["driving_behavior", "precise_location"],
    "consent_requirement": "explicit_purpose",
}
AGG_PRODUCT = {
    "product_id": "charging-demand-by-area-v1",
    "status": "active",
    "purpose": "energy_and_charging",
    "personal_data": False,
    "data_categories": ["aggregated"],
    "consent_requirement": "none",
    "min_group_size": 10,
}


def _sub(product, **kw):
    row = {
        "subscription_id": "01SUB",
        "product_id": product["product_id"],
        "state": "active",
        "vehicle_scope": {VIN},
        "recipient_category": "energy_partner",
    }
    row.update(kw)
    return row


def _vehicle(**kw):
    v = VehicleFacts(vin=VIN, fleet_id=FLEET, sold_to=SOLD_TO, subject_key=FLEET_SUBJECT)
    return replace(v, **kw)


def _vin_grant(product=PRODUCT, **kw):
    g = GrantRow(
        target=f"vin#{VIN}",
        product_id=product["product_id"],
        state="granted",
        granted_at=BEFORE,
        owner_fingerprint=ownership_fingerprint(sold_to=SOLD_TO, subject_key=FLEET_SUBJECT),
    )
    return replace(g, **kw)


def _fleet_grant(product=PRODUCT, **kw):
    g = GrantRow(
        target=f"fleet#{FLEET}",
        product_id=product["product_id"],
        state="granted",
        granted_at=BEFORE,
        covered_owners={
            VIN: ownership_fingerprint(sold_to=SOLD_TO, subject_key=FLEET_SUBJECT),
            OTHER_VIN: ownership_fingerprint(sold_to=None, subject_key=FLEET_SUBJECT),
        },
    )
    return replace(g, **kw)


def _consent(product=PRODUCT, **kw):
    c = ConsentState(
        subject_key=FLEET_SUBJECT,
        purpose=product["purpose"],
        state="granted",
        explicit=True,
        granted_at=BEFORE,
    )
    return replace(c, **kw)


def _decide(product=PRODUCT, *, subscription=None, vehicle="default", grants=None,
            consent="default", collected_at=T0, conforms=True, vin=VIN):
    ent = evaluate_vin(
        product=product,
        subscription=subscription if subscription is not None else _sub(product),
        vin=vin,
        vehicle=_vehicle() if vehicle == "default" else vehicle,
        grants=[_vin_grant(product)] if grants is None else grants,
        consent=_consent(product) if consent == "default" else consent,
        restrictions=RESTRICTIONS,
        now=NOW,
    )
    return ent.decide(collected_at, conforms=conforms)


def _withheld(decision: Decision, reason: str) -> None:
    assert decision == Decision(deliver=False, reason=reason)


# ---------------------------------------------------------------- baseline

class TestBaselineDelivers:
    def test_vin_grant_and_consent_deliver(self):
        assert _decide() == Decision(deliver=True, reason=None)

    def test_fleet_grant_delivers(self):
        assert _decide(grants=[_fleet_grant()]) == Decision(deliver=True, reason=None)

    def test_sensitive_product_with_explicit_consent_delivers(self):
        p = SENSITIVE_PRODUCT
        sub = _sub(p, recipient_category="insurer")
        assert _decide(p, subscription=sub, grants=[_vin_grant(p)],
                       consent=_consent(p)) == Decision(deliver=True, reason=None)

    def test_blanket_consent_on_non_sensitive_product_delivers(self):
        assert _decide(consent=_consent(explicit=False)).deliver is True

    def test_owner_subject_delivers_with_owner_consent(self):
        v = _vehicle(subject_key=OWNER_SUBJECT)
        g = _vin_grant(owner_fingerprint=ownership_fingerprint(
            sold_to=SOLD_TO, subject_key=OWNER_SUBJECT))
        c = _consent(subject_key=OWNER_SUBJECT)
        assert _decide(vehicle=v, grants=[g], consent=c).deliver is True


# ------------------------------------------------- condition 1: active, barred

class TestActiveAndRecipient:
    def test_retired_product_withholds_inactive(self):
        _withheld(_decide({**PRODUCT, "status": "retired"}), REASON_INACTIVE)

    def test_product_without_status_withholds_inactive(self):
        p = {k: v for k, v in PRODUCT.items() if k != "status"}
        _withheld(_decide(p), REASON_INACTIVE)

    def test_inactive_subscription_withholds_inactive(self):
        _withheld(_decide(subscription=_sub(PRODUCT, state="suspended")), REASON_INACTIVE)

    def test_consumer_reporting_recipient_barred_from_sensitive_product(self):
        p = SENSITIVE_PRODUCT
        sub = _sub(p, recipient_category="consumer_reporting")
        _withheld(_decide(p, subscription=sub, grants=[_vin_grant(p)], consent=_consent(p)),
                  REASON_RECIPIENT_BARRED)

    def test_consumer_reporting_not_barred_from_non_sensitive_product(self):
        sub = _sub(PRODUCT, recipient_category="consumer_reporting")
        assert _decide(subscription=sub).deliver is True

    def test_unknown_recipient_category_barred_from_sensitive_product(self):
        p = SENSITIVE_PRODUCT
        for cat in ("data_broker", "Consumer_Reporting"):
            sub = _sub(p, recipient_category=cat)
            _withheld(_decide(p, subscription=sub, grants=[_vin_grant(p)], consent=_consent(p)),
                      REASON_RECIPIENT_BARRED)

    def test_unknown_recipient_category_not_barred_from_unrestricted_product(self):
        sub = _sub(PRODUCT, recipient_category="data_broker")
        assert _decide(subscription=sub).deliver is True

    def test_recipient_barred_helper(self):
        assert recipient_barred(SENSITIVE_PRODUCT, "consumer_reporting", RESTRICTIONS) is True
        assert recipient_barred(SENSITIVE_PRODUCT, "insurer", RESTRICTIONS) is False
        assert recipient_barred(PRODUCT, "consumer_reporting", RESTRICTIONS) is False

    def test_missing_recipient_category_on_sensitive_product_is_barred(self):
        # Default deny: an unknown recipient can't be shown not to be barred.
        p = SENSITIVE_PRODUCT
        sub = _sub(p)
        del sub["recipient_category"]
        _withheld(_decide(p, subscription=sub, grants=[_vin_grant(p)], consent=_consent(p)),
                  REASON_RECIPIENT_BARRED)


# ------------------------------------------------------ condition 2: enrolled

class TestEnrolled:
    def test_vin_not_in_scope_withholds_not_enrolled(self):
        _withheld(_decide(subscription=_sub(PRODUCT, vehicle_scope={OTHER_VIN})),
                  REASON_NOT_ENROLLED)

    def test_list_scope_is_accepted(self):
        assert _decide(subscription=_sub(PRODUCT, vehicle_scope=[VIN])).deliver is True


# ----------------------------------------------------------- record format

class TestFormat:
    def test_non_conforming_row_withholds_format(self):
        _withheld(_decide(conforms=False), REASON_FORMAT)

    def test_row_without_collection_time_withholds_format(self):
        _withheld(_decide(collected_at=None), REASON_FORMAT)

    def test_format_code_is_the_existing_one(self):
        # CMS's consumer documents this code (decisions.md 2026-11-09).
        assert REASON_FORMAT == "not_in_product_format"


# -------------------------------------------------------- condition 3: grant

class TestGrant:
    def test_no_grant_withholds_not_granted(self):
        _withheld(_decide(grants=[]), REASON_NOT_GRANTED)

    def test_grant_for_another_product_withholds_not_granted(self):
        _withheld(_decide(grants=[_vin_grant(product_id="diagnostics-v1")]), REASON_NOT_GRANTED)

    def test_grant_for_another_vin_withholds_not_granted(self):
        _withheld(_decide(grants=[_vin_grant(target=f"vin#{OTHER_VIN}")]), REASON_NOT_GRANTED)

    def test_grant_for_another_fleet_withholds_not_granted(self):
        _withheld(_decide(grants=[_fleet_grant(target="fleet#demo-field-service")]),
                  REASON_NOT_GRANTED)

    def test_revoked_grant_withholds_not_granted(self):
        _withheld(_decide(grants=[_vin_grant(state="revoked", revoked_at=BETWEEN)]),
                  REASON_NOT_GRANTED)

    def test_grant_revoked_before_collection_withholds(self):
        _withheld(_decide(grants=[_vin_grant(state="revoked", revoked_at=T0 - timedelta(days=1))]),
                  REASON_NOT_GRANTED)

    def test_expired_grant_withholds_not_granted(self):
        _withheld(_decide(grants=[_vin_grant(expires_at=BETWEEN)]), REASON_NOT_GRANTED)

    def test_grant_expiring_after_the_pull_delivers(self):
        assert _decide(grants=[_vin_grant(expires_at=NOW + timedelta(days=1))]).deliver is True

    def test_grant_created_after_collection_withholds(self):
        # D2: a grant made later does not cover a record collected earlier.
        _withheld(_decide(grants=[_vin_grant(granted_at=BETWEEN)]), REASON_NOT_GRANTED)

    def test_unknown_grant_state_withholds(self):
        _withheld(_decide(grants=[_vin_grant(state="pending")]), REASON_NOT_GRANTED)

    def test_one_valid_grant_among_invalid_ones_delivers(self):
        grants = [_vin_grant(product_id="diagnostics-v1"), _fleet_grant()]
        assert _decide(grants=grants).deliver is True

    def test_vin_revoke_excludes_despite_active_fleet_grant(self):
        grants = [_fleet_grant(), _vin_grant(state="revoked", revoked_at=BETWEEN)]
        _withheld(_decide(grants=grants), REASON_NOT_GRANTED)

    def test_vin_exclusion_without_prior_vin_grant_excludes(self):
        exclusion = _vin_grant(state="revoked", granted_at=BETWEEN, revoked_at=BETWEEN,
                               owner_fingerprint=None)
        _withheld(_decide(grants=[_fleet_grant(), exclusion]), REASON_NOT_GRANTED)

    def test_vin_exclusion_without_revoked_at_excludes(self):
        _withheld(_decide(grants=[_fleet_grant(), _vin_grant(state="revoked", revoked_at=None)]),
                  REASON_NOT_GRANTED)

    def test_regranted_vin_beside_fleet_grant_delivers(self):
        assert _decide(grants=[_fleet_grant(), _vin_grant()]).deliver is True

    def test_expired_vin_grant_is_not_an_exclusion(self):
        grants = [_fleet_grant(), _vin_grant(expires_at=BETWEEN)]
        assert _decide(grants=grants).deliver is True

    def test_revoke_of_another_vin_does_not_exclude(self):
        other = _vin_grant(target=f"vin#{OTHER_VIN}", state="revoked", revoked_at=BETWEEN)
        assert _decide(grants=[_fleet_grant(), other]).deliver is True

    def test_vin_exclusion_for_another_product_does_not_exclude(self):
        other = _vin_grant(product_id="diagnostics-v1", state="revoked", revoked_at=BETWEEN)
        assert _decide(grants=[_fleet_grant(), other]).deliver is True

    def test_car_with_no_fleet_not_covered_by_fleet_grant(self):
        _withheld(_decide(vehicle=_vehicle(fleet_id=None), grants=[_fleet_grant()]),
                  REASON_NOT_GRANTED)

    def test_unknown_vehicle_withholds_not_granted(self):
        _withheld(_decide(vehicle=None), REASON_NOT_GRANTED)


# ---------------------------------------------- condition 5: ownership change

class TestOwnership:
    def test_resold_car_on_vin_grant_withholds(self):
        _withheld(_decide(vehicle=_vehicle(sold_to="CUST-0040014E")), REASON_OWNERSHIP_CHANGED)

    def test_first_sale_after_vin_grant_withholds(self):
        g = _vin_grant(owner_fingerprint=ownership_fingerprint(sold_to=None, subject_key=FLEET_SUBJECT))
        _withheld(_decide(grants=[g]), REASON_OWNERSHIP_CHANGED)

    def test_subject_change_fleet_to_owner_withholds(self):
        v = _vehicle(subject_key=OWNER_SUBJECT)
        _withheld(_decide(vehicle=v, consent=_consent(subject_key=OWNER_SUBJECT)),
                  REASON_OWNERSHIP_CHANGED)

    def test_vin_grant_without_fingerprint_withholds(self):
        _withheld(_decide(grants=[_vin_grant(owner_fingerprint=None)]), REASON_OWNERSHIP_CHANGED)

    def test_resold_member_on_fleet_grant_withholds(self):
        _withheld(_decide(vehicle=_vehicle(sold_to="CUST-0040014E"), grants=[_fleet_grant()]),
                  REASON_OWNERSHIP_CHANGED)

    def test_fleet_member_sold_after_grant_withholds(self):
        v = VehicleFacts(vin=OTHER_VIN, fleet_id=FLEET, sold_to=SOLD_TO, subject_key=FLEET_SUBJECT)
        _withheld(_decide(vin=OTHER_VIN, vehicle=v, grants=[_fleet_grant()],
                          subscription=_sub(PRODUCT, vehicle_scope={OTHER_VIN})),
                  REASON_OWNERSHIP_CHANGED)

    def test_fleet_member_subject_change_to_owner_withholds(self):
        v = _vehicle(subject_key=OWNER_SUBJECT)
        _withheld(_decide(vehicle=v, grants=[_fleet_grant()],
                          consent=_consent(subject_key=OWNER_SUBJECT)),
                  REASON_OWNERSHIP_CHANGED)

    def test_fleet_row_without_owner_map_withholds(self):
        _withheld(_decide(grants=[_fleet_grant(covered_owners=None)]), REASON_OWNERSHIP_CHANGED)

    def test_car_that_joined_fleet_after_grant_is_not_granted(self):
        """Security review c1 W1: a car not in the grant's member map isn't covered
        until the fleet is re-granted (decisions.md 2026-11-10 ~17:16Z)."""
        g = _fleet_grant(covered_owners={
            OTHER_VIN: ownership_fingerprint(sold_to=None, subject_key=FLEET_SUBJECT)})
        _withheld(_decide(grants=[g]), REASON_NOT_GRANTED)

    def test_member_covered_from_its_own_start_only(self):
        """A member added or re-owned on a re-grant is covered from its
        `covered_since`, not from the fleet's `granted_at`."""
        base = _fleet_grant()
        since = T0 + timedelta(hours=1)
        late = _fleet_grant(covered_since={VIN: since})
        assert _decide(grants=[base]).deliver is True
        _withheld(_decide(grants=[late]), REASON_NOT_GRANTED)
        assert _decide(grants=[_fleet_grant(covered_since={VIN: T0})]).deliver is True

    def test_fingerprint_distinguishes_sold_to_and_subject(self):
        a = ownership_fingerprint(sold_to=SOLD_TO, subject_key=FLEET_SUBJECT)
        assert a != ownership_fingerprint(sold_to=None, subject_key=FLEET_SUBJECT)
        assert a != ownership_fingerprint(sold_to=SOLD_TO, subject_key=OWNER_SUBJECT)
        assert ownership_fingerprint(sold_to="", subject_key=FLEET_SUBJECT) == \
            ownership_fingerprint(sold_to=None, subject_key=FLEET_SUBJECT)


# ------------------------------------------------------- condition 4: consent

class TestConsent:
    def test_no_consent_record_withholds_no_consent(self):
        _withheld(_decide(consent=None), REASON_NO_CONSENT)

    def test_no_subject_withholds_no_consent(self):
        v = _vehicle(subject_key=None)
        g = _vin_grant(owner_fingerprint=ownership_fingerprint(sold_to=SOLD_TO, subject_key=None))
        _withheld(_decide(vehicle=v, grants=[g]), REASON_NO_CONSENT)

    def test_consent_for_another_purpose_withholds_no_consent(self):
        _withheld(_decide(consent=_consent(purpose="insurance")), REASON_NO_CONSENT)

    def test_consent_of_another_subject_withholds_no_consent(self):
        _withheld(_decide(consent=_consent(subject_key="fleet#demo-field-service")),
                  REASON_NO_CONSENT)

    def test_revoked_consent_withholds_consent_revoked(self):
        _withheld(_decide(consent=_consent(state="revoked", revoked_at=BETWEEN)),
                  REASON_CONSENT_REVOKED)

    def test_consent_revoked_after_collection_still_withholds(self):
        # D2: revoking stops delivery at the next pull, even of earlier records.
        _withheld(_decide(consent=_consent(state="revoked", revoked_at=NOW - timedelta(minutes=1))),
                  REASON_CONSENT_REVOKED)

    def test_consent_given_after_collection_withholds_no_consent(self):
        _withheld(_decide(consent=_consent(granted_at=BETWEEN)), REASON_NO_CONSENT)

    def test_unknown_consent_state_withholds_no_consent(self):
        _withheld(_decide(consent=_consent(state="pending")), REASON_NO_CONSENT)

    def test_blanket_consent_on_sensitive_product_withholds_no_consent(self):
        p = SENSITIVE_PRODUCT
        sub = _sub(p, recipient_category="insurer")
        _withheld(_decide(p, subscription=sub, grants=[_vin_grant(p)],
                          consent=_consent(p, explicit=False)), REASON_NO_CONSENT)

    def test_sensitive_by_category_even_if_requirement_says_standard(self):
        # A sheet that mislabels a location product still needs explicit consent.
        p = {**SENSITIVE_PRODUCT, "consent_requirement": "standard"}
        sub = _sub(p, recipient_category="insurer")
        _withheld(_decide(p, subscription=sub, grants=[_vin_grant(p)],
                          consent=_consent(p, explicit=False)), REASON_NO_CONSENT)

    def test_explicit_requirement_even_without_sensitive_category(self):
        p = {**PRODUCT, "consent_requirement": "explicit_purpose"}
        _withheld(_decide(p, grants=[_vin_grant(p)], consent=_consent(p, explicit=False)),
                  REASON_NO_CONSENT)

    def test_personal_data_missing_is_treated_as_personal(self):
        p = {k: v for k, v in PRODUCT.items() if k != "personal_data"}
        _withheld(_decide(p, grants=[_vin_grant(p)], consent=None), REASON_NO_CONSENT)


# ---------------------------------------------------------------- precedence

class TestPrecedence:
    def test_format_before_grant(self):
        _withheld(_decide(conforms=False, grants=[]), REASON_FORMAT)

    def test_grant_before_ownership_and_consent(self):
        _withheld(_decide(grants=[], vehicle=_vehicle(sold_to="CUST-X"), consent=None),
                  REASON_NOT_GRANTED)

    def test_ownership_before_consent(self):
        _withheld(_decide(vehicle=_vehicle(sold_to="CUST-X"), consent=None),
                  REASON_OWNERSHIP_CHANGED)

    def test_consent_revoked_reported_over_no_consent(self):
        _withheld(_decide(consent=_consent(state="revoked", revoked_at=BETWEEN, granted_at=BETWEEN)),
                  REASON_CONSENT_REVOKED)

    def test_inactive_before_not_enrolled(self):
        _withheld(_decide(subscription=_sub(PRODUCT, state="cancelled", vehicle_scope=set())),
                  REASON_INACTIVE)

    def test_barred_before_everything(self):
        p = SENSITIVE_PRODUCT
        sub = _sub(p, recipient_category="consumer_reporting", state="cancelled")
        _withheld(_decide(p, subscription=sub, grants=[], consent=None, conforms=False),
                  REASON_RECIPIENT_BARRED)


# ---------------------------------------------------------------- aggregates

class TestAggregate:
    def test_group_at_minimum_delivers(self):
        assert evaluate_aggregate_row(product=AGG_PRODUCT, subscription=_sub(AGG_PRODUCT),
                                      group_size=10, restrictions=RESTRICTIONS) == \
            Decision(deliver=True, reason=None)

    def test_group_below_minimum_withholds(self):
        _withheld(evaluate_aggregate_row(product=AGG_PRODUCT, subscription=_sub(AGG_PRODUCT),
                                         group_size=9, restrictions=RESTRICTIONS),
                  REASON_BELOW_MIN_GROUP)

    def test_missing_group_size_withholds(self):
        _withheld(evaluate_aggregate_row(product=AGG_PRODUCT, subscription=_sub(AGG_PRODUCT),
                                         group_size=None, restrictions=RESTRICTIONS),
                  REASON_BELOW_MIN_GROUP)

    def test_aggregate_without_min_group_size_withholds(self):
        p = {k: v for k, v in AGG_PRODUCT.items() if k != "min_group_size"}
        _withheld(evaluate_aggregate_row(product=p, subscription=_sub(p), group_size=500,
                                         restrictions=RESTRICTIONS), REASON_BELOW_MIN_GROUP)

    def test_aggregate_inactive_subscription_withholds(self):
        _withheld(evaluate_aggregate_row(product=AGG_PRODUCT,
                                         subscription=_sub(AGG_PRODUCT, state="suspended"),
                                         group_size=50, restrictions=RESTRICTIONS),
                  REASON_INACTIVE)

    def test_personal_product_never_takes_the_aggregate_path(self):
        _withheld(evaluate_aggregate_row(product=PRODUCT, subscription=_sub(PRODUCT),
                                         group_size=500, restrictions=RESTRICTIONS),
                  REASON_FORMAT)

    def test_aggregate_product_never_takes_the_per_vin_path(self):
        ent = evaluate_vin(product=AGG_PRODUCT, subscription=_sub(AGG_PRODUCT), vin=VIN,
                           vehicle=_vehicle(), grants=[_vin_grant(AGG_PRODUCT)],
                           consent=_consent(AGG_PRODUCT), restrictions=RESTRICTIONS, now=NOW)
        _withheld(ent.decide(T0), REASON_FORMAT)


# ---------------------------------------------------------- purity / naive time

class TestTimeHandling:
    def test_naive_collection_time_is_refused(self):
        with pytest.raises(ValueError):
            _decide(collected_at=datetime(2026, 11, 5, 12, 0))

    def test_naive_now_is_refused(self):
        with pytest.raises(ValueError):
            evaluate_vin(product=PRODUCT, subscription=_sub(PRODUCT), vin=VIN, vehicle=_vehicle(),
                         grants=[_vin_grant()], consent=_consent(), restrictions=RESTRICTIONS,
                         now=datetime(2026, 11, 9, 12, 0))

    def test_module_is_pure(self):
        import ast
        import inspect

        import _lib.entitlement as mod
        tree = ast.parse(inspect.getsource(mod))
        imported = {a.name.split(".")[0] for n in ast.walk(tree)
                    if isinstance(n, (ast.Import, ast.ImportFrom))
                    for a in (n.names if isinstance(n, ast.Import) else [ast.alias(n.module or "")])}
        assert not imported & {"boto3", "botocore", "os", "time"}
        src = inspect.getsource(mod)
        assert "datetime.now" not in src and "utcnow" not in src
