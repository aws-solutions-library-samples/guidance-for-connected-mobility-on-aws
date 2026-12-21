# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Re-granting an active row whose ownership record is stale (review c3 W1).

decisions.md 2026-11-10 ~14:58Z: granting an active row whose ownership changed
refreshes its ownership record (VIN `owner_fingerprint`, fleet `covered_owners`);
consent is still checked for the new owner. `effect` is computed from the rows the
library writes, so preview, confirm and the rule afterwards agree:

  P1  VIN grant, stale fingerprint, new owner consented → refresh, effect [VIN1],
      the rule delivers afterwards.
  P1b same, new owner not consented → refresh written, effect empty, no_consent.
  P2  fleet grant, stale fingerprint for VIN1 → refresh, effect [VIN1].
  P3  fleet row without covered_owners → refresh with the real map, effect [VIN1].
  P4  fleet grant with current covered_owners → unchanged, effect empty.

A VIN refresh restarts the grant (granted_at = now), so a record collected before it,
under the previous owner, stays withheld (D2; review c4 W1).

Mutants: see `.kiro/specs/2026-11-09-cs-data-products/mutants/run_fix_group3_mutants.py`
(names and results recorded in tasks.md Fix Group 3).
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone

_SUBSCRIPTIONS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _SUBSCRIPTIONS_DIR not in sys.path:
    sys.path.insert(0, _SUBSCRIPTIONS_DIR)

import admin_grants.handler as h  # noqa: E402
from _lib import catalog as _cat  # noqa: E402
from _lib import consent as _con  # noqa: E402
from _lib.entitlement import evaluate_vin  # noqa: E402
from _lib.grants import load_grants  # noqa: E402
from admin_grants.tests.conftest import (  # noqa: E402
    CONSENT_TABLE, FLEET_ID, FLEET_REF, GRANTS_TABLE, PRODUCT_ID, PRODUCT_PURPOSE,
    SUB_ID, SUBS_TABLE, VEHICLES_TABLE, VIN1, VIN2, post_event,
)
from admin_grants.tests.test_handler import (  # noqa: E402
    _put_consent, _put_grant, _put_subscription,
)

FP1_NOW = "CUST-001|fleet#demo-lastmile-delivery"  # VIN1's current facts (conftest)
FP2_NOW = "-|fleet#demo-lastmile-delivery"         # VIN2: no sold_to
FP1_OLD = "CUST-PREVIOUS|fleet#demo-lastmile-delivery"
OLD_TS = "2026-10-01T00:00:00.000Z"


def _body(resp: dict) -> dict:
    return json.loads(resp["body"])


def _grant(ddb, *, confirm: bool, expected: int | None = None, fleet: bool = False) -> dict:
    req: dict = {"product_id": PRODUCT_ID}
    if fleet:
        req["fleet_ref"] = FLEET_REF
    else:
        req["vins"] = [VIN1]
    if confirm:
        req.update(confirm=True, expected_count=expected)
    resp = h.handler(post_event(body=req), None)
    assert resp["statusCode"] == 200, resp
    return _body(resp)


def _rule(ddb, vin: str = VIN1, collected_at: datetime | None = None):
    """The entitlement rule's decision now for a record of `vin` collected at
    `collected_at` (default: now), from the stored rows."""
    doc = _cat.load_catalog()
    product = {p["product_id"]: p for p in doc["products"]}[PRODUCT_ID]
    facts = h._load_vehicle_facts_for_vins(ddb, VEHICLES_TABLE, CONSENT_TABLE, [vin])[vin]
    grants = load_grants(client=ddb, table_name=GRANTS_TABLE, product_id=PRODUCT_ID,
                         vins=[vin], fleet_ids=[FLEET_ID])
    consents = _con.load_consents(client=ddb, table_name=CONSENT_TABLE,
                                  subject_keys=[facts.subject_key], purpose=PRODUCT_PURPOSE)
    sub = h._load_subscriptions_for_product(ddb, SUBS_TABLE, PRODUCT_ID)[0]
    now = datetime.now(timezone.utc)
    return evaluate_vin(product=product, subscription=sub, vin=vin, vehicle=facts,
                        grants=grants, consent=consents.get(facts.subject_key),
                        restrictions=_cat.restrictions(doc), now=now).decide(
        collected_at or now, conforms=True)


def _row(ddb, grant_key: str) -> dict:
    from boto3.dynamodb.types import TypeDeserializer
    item = ddb.get_item(TableName=GRANTS_TABLE, Key={
        "grant_key": {"S": grant_key}, "product_id": {"S": PRODUCT_ID}})["Item"]
    return {k: TypeDeserializer().deserialize(v) for k, v in item.items()}


def _setup(ddb, *, consent: bool = True) -> None:
    _put_subscription(ddb, vins=[VIN1], recipient_category="fleet_platform")
    if consent:
        _put_consent(ddb, subject_key=f"fleet#{FLEET_ID}", state="granted", explicit=True)


class TestVinRefresh:
    def test_p1_resold_car_regrant_refreshes_and_resumes_delivery(self, ddb):
        _setup(ddb)
        _put_grant(ddb, grant_key=f"vin#{VIN1}", owner_fingerprint=FP1_OLD, granted_at=OLD_TS)
        assert _rule(ddb).reason == "ownership_changed"

        preview = _grant(ddb, confirm=False)
        assert (preview["planned"], preview["unchanged"]) == (1, 0)
        assert preview["effect"] == {"enrolled_vins_changed": [VIN1], "subscriptions": [SUB_ID]}

        confirm = _grant(ddb, confirm=True, expected=1)
        assert confirm["written"] == 1
        assert confirm["effect"] == preview["effect"]

        assert _row(ddb, f"vin#{VIN1}")["owner_fingerprint"] == FP1_NOW
        assert _rule(ddb).deliver is True, "the screen said delivery resumes; it must"

        again = _grant(ddb, confirm=False)
        assert (again["planned"], again["unchanged"]) == (0, 1)
        assert again["effect"]["enrolled_vins_changed"] == []

    def test_p1b_new_owner_not_consented_refresh_written_no_effect(self, ddb):
        _setup(ddb, consent=False)
        _put_grant(ddb, grant_key=f"vin#{VIN1}", owner_fingerprint=FP1_OLD)
        preview = _grant(ddb, confirm=False)
        assert preview["planned"] == 1
        assert preview["effect"]["enrolled_vins_changed"] == []
        confirm = _grant(ddb, confirm=True, expected=1)
        assert confirm["written"] == 1 and confirm["effect"]["enrolled_vins_changed"] == []
        assert _rule(ddb).reason == "no_consent", "consent is still checked for the new owner"

    def test_refresh_withholds_records_from_before_it(self, ddb):
        """review c4 W1: the new owner's consent predates a record collected under the
        previous owner; after the refresh that record is still withheld (D2)."""
        _setup(ddb)  # the fleet's explicit consent is from 2026-11-01
        _put_grant(ddb, grant_key=f"vin#{VIN1}", owner_fingerprint=FP1_OLD, granted_at=OLD_TS)
        before_sale = datetime(2026, 11, 5, tzinfo=timezone.utc)
        _grant(ddb, confirm=True, expected=1)
        assert _rule(ddb, collected_at=before_sale).reason == "not_granted"
        assert _rule(ddb).deliver is True

    def test_refresh_restarts_grant_and_audits_the_ownership_change(self, ddb):
        _setup(ddb)
        _put_grant(ddb, grant_key=f"vin#{VIN1}", owner_fingerprint=FP1_OLD, granted_at=OLD_TS)
        _grant(ddb, confirm=True, expected=1)
        row = _row(ddb, f"vin#{VIN1}")
        assert row["granted_at"] > OLD_TS, "a VIN refresh restarts the grant (D2)"
        assert row["state"] == "granted"
        assert row["ownership_refreshed_by"]
        from boto3.dynamodb.types import TypeDeserializer
        des = TypeDeserializer()
        items = [{k: des.deserialize(v) for k, v in raw.items()}
                 for raw in ddb.scan(TableName=GRANTS_TABLE)["Items"]]
        audits = [it for it in items if str(it["grant_key"]).startswith("audit#")]
        assert len(audits) == 1
        a = audits[0]
        assert a["ownership_refreshed"] == [f"vin#{VIN1}"]
        assert a["before"] == [{"target": f"vin#{VIN1}", "state": "granted",
                                "owner_fingerprint": FP1_OLD, "granted_at": OLD_TS}]
        assert a["after"] == [{"target": f"vin#{VIN1}", "state": "granted",
                               "owner_fingerprint": FP1_NOW, "granted_at": row["granted_at"]}]


class TestFleetRefresh:
    def test_p2_stale_member_fingerprint_refreshes(self, ddb):
        _setup(ddb)
        _put_grant(ddb, grant_key=f"fleet#{FLEET_ID}", target_type="fleet",
                   covered_owners={VIN1: FP1_OLD, VIN2: FP2_NOW})
        assert _rule(ddb).reason == "ownership_changed"
        preview = _grant(ddb, confirm=False, fleet=True)
        assert preview["planned"] == 1
        assert preview["effect"] == {"enrolled_vins_changed": [VIN1], "subscriptions": [SUB_ID]}
        confirm = _grant(ddb, confirm=True, expected=2, fleet=True)  # D10: member count
        assert confirm["written"] == 1 and confirm["effect"] == preview["effect"]
        assert _row(ddb, f"fleet#{FLEET_ID}")["covered_owners"] == {VIN1: FP1_NOW, VIN2: FP2_NOW}
        assert _rule(ddb).deliver is True

    def test_p2_previous_owners_records_stay_withheld_other_members_unaffected(self, ddb):
        """Security review c1 W1: after the refresh, VIN1's records from before it
        (the previous owner's) are withheld; VIN2's earlier records still deliver."""
        _put_subscription(ddb, vins=[VIN1, VIN2], recipient_category="fleet_platform")
        _put_consent(ddb, subject_key=f"fleet#{FLEET_ID}", state="granted", explicit=True)
        _put_grant(ddb, grant_key=f"fleet#{FLEET_ID}", target_type="fleet", granted_at=OLD_TS,
                   covered_owners={VIN1: FP1_OLD, VIN2: FP2_NOW})
        earlier = datetime(2026, 11, 5, tzinfo=timezone.utc)
        _grant(ddb, confirm=True, expected=2, fleet=True)
        assert _rule(ddb, VIN1, collected_at=earlier).reason == "not_granted"
        assert _rule(ddb, VIN1).deliver is True
        assert _rule(ddb, VIN2, collected_at=earlier).deliver is True

    def test_p3_fleet_row_without_covered_owners_refreshes_with_real_map(self, ddb):
        _setup(ddb)
        _put_grant(ddb, grant_key=f"fleet#{FLEET_ID}", target_type="fleet")
        assert _rule(ddb).reason == "ownership_changed"
        preview = _grant(ddb, confirm=False, fleet=True)
        assert preview["planned"] == 1
        assert preview["effect"]["enrolled_vins_changed"] == [VIN1]
        _grant(ddb, confirm=True, expected=2, fleet=True)
        assert _row(ddb, f"fleet#{FLEET_ID}")["covered_owners"] == {VIN1: FP1_NOW, VIN2: FP2_NOW}
        assert _rule(ddb).deliver is True

    def test_p4_current_fleet_grant_is_unchanged(self, ddb):
        _setup(ddb)
        _put_grant(ddb, grant_key=f"fleet#{FLEET_ID}", target_type="fleet",
                   covered_owners={VIN1: FP1_NOW, VIN2: FP2_NOW})
        assert _rule(ddb).deliver is True
        preview = _grant(ddb, confirm=False, fleet=True)
        assert (preview["planned"], preview["unchanged"]) == (0, 1)
        assert preview["effect"]["enrolled_vins_changed"] == []
