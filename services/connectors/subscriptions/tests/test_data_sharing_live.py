# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Live check of the data-sharing gate on a deployed stage (spec 2026-11-09-cs-data-products, task 4.2).

Lives under a ``tests`` directory so the service-wide ``consumer_id`` guard
(``_lib/tests/test_consumer_id_is_immutable_service_wide.py``), which lints production code only, doesn't
count its fixture rows as a second writer. Runs only with ``LIVE_TESTS=1``. Talks to the real tables and invokes the deployed
Lambdas (``cms-<stage>-subscriptions-records`` and ``-admin-data-sharing``):

    LIVE_TESTS=1 CS_LIVE_STAGE=staging AWS_DEFAULT_REGION=us-west-2 [CS_LIVE_PLAN_DATE=YYYY-MM-DD] \\
      ../../../.venv-dp/bin/python -m pytest tests/test_data_sharing_live.py -v

Writes go to test targets only, and teardown removes them:
- two test subscription rows (consumer ``livecheck-<run>``) for ``charging-sessions-v1``
  (live-tier telemetry rows carry flat signals, so ``telemetry-hifi-v1`` withholds them all as
  ``not_in_product_format`` before any grant check: they can't exercise the gate);
- the ``charging-sessions-v1`` VIN rows of three live-tier cars with charging sessions in the
  last 3 days that no other subscription to that
  product enrolls: setup saves each car's row (the grants migration gave every live-tier car
  one) and removes it, so the car starts covered by its fleet grant only; teardown puts the
  saved row back exactly;
- an owner-registry entry and consent rows for a test subject ``owner#LIVECHECK-<run>``;
- the test subscriptions' delivery-stats rows.
Audit items stay: they record what the check did.

Checks (4.2 Accept): each condition withholds with the right reason (recipient_barred,
not_granted from a VIN exclusion beside a fleet grant and from a revoked VIN grant,
ownership_changed, no_consent, consent_revoked); a consent revoke stops the VIN at the next
pull; the Coverage funnel reconciles with the stats rows; the stats ``ADD vins_delivered``;
the vehicles read the gate uses; a revoke and an ownership refresh in real transactions; the
safety-events ``timestamp`` unit.
"""
from __future__ import annotations

import json
import os
import sys
import time
import uuid
from datetime import date, datetime, timedelta, timezone

import pytest

if os.environ.get("LIVE_TESTS") != "1":
    pytest.skip("live check: set LIVE_TESTS=1", allow_module_level=True)

import boto3  # noqa: E402
from boto3.dynamodb.conditions import Key  # noqa: E402

_SUBS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _SUBS_DIR not in sys.path:
    sys.path.insert(0, _SUBS_DIR)

from _lib import consent as _consent  # noqa: E402
from _lib import grants as _grants  # noqa: E402
from _lib.delivery_stats import read_window  # noqa: E402
from _lib.entitlement import VehicleFacts, ownership_fingerprint  # noqa: E402
from _lib.gate import GateTables, load_vehicle_facts  # noqa: E402

STAGE = os.environ.get("CS_LIVE_STAGE", "staging")
REGION = os.environ.get("AWS_DEFAULT_REGION", "us-west-2")
PRODUCT = "charging-sessions-v1"
PURPOSE = "energy_and_charging"
WINDOW = timedelta(days=3)
RUN = uuid.uuid4().hex[:8]
CONSUMER = f"livecheck-{RUN}"
SUB_OK = f"livecheck-{RUN}-ok"
SUB_BARRED = f"livecheck-{RUN}-barred"
OWNER_ID = f"LIVECHECK-{RUN}"
OWNER_SUBJECT = f"owner#{OWNER_ID}"
ACTOR = f"livecheck:{RUN}"
INSURER_SUB = "01M73AE3PZPDJ0S691FK0T5C7W"  # seeded insurance-partner archetype
INSURER_CONSUMER = "48516350-a091-7030-3f5a-ac3e383b3644"

_client = boto3.client("dynamodb", region_name=REGION)
_ddb = boto3.resource("dynamodb", region_name=REGION)
_lambda = boto3.client("lambda", region_name=REGION)
_cfn = boto3.client("cloudformation", region_name=REGION)


def _outputs() -> dict:
    stack = _cfn.describe_stacks(StackName=f"cms-{STAGE}-subscriptions")["Stacks"][0]
    return {o["OutputKey"]: o["OutputValue"] for o in stack.get("Outputs", [])}


OUT = _outputs()
GRANTS = OUT["DataGrantsTableName"]
CONSENT = OUT["ConsentTableName"]
STATS = OUT["DeliveryStatsTableName"]
SUBS = OUT["SubscriptionTableName"]
VEHICLES = f"cms-{STAGE}-storage-vehicles"
CHARGING = f"cms-{STAGE}-storage-charging-sessions"
LIVE_PLAN = f"cms-{STAGE}-storage-live-plan"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def _pull(sub_id: str, consumer: str, since: datetime, limit: int = 1000) -> dict:
    ev = {
        "requestContext": {"requestId": f"livecheck-{uuid.uuid4().hex[:8]}",
                           "authorizer": {"claims": {"sub": consumer, "cognito:groups": "subscriber"}}},
        "pathParameters": {"id": sub_id},
        "queryStringParameters": {"since": str(_ms(since)), "limit": str(limit)},
    }
    r = _lambda.invoke(FunctionName=f"cms-{STAGE}-subscriptions-records", Payload=json.dumps(ev).encode())
    payload = json.loads(r["Payload"].read())
    assert payload.get("statusCode") == 200, payload
    return json.loads(payload["body"])


def _coverage(days: int = 1) -> dict:
    ev = {
        "httpMethod": "GET",
        "resource": "/admin/products/{productId}/coverage",
        "pathParameters": {"productId": PRODUCT},
        "queryStringParameters": {"days": str(days)},
        "requestContext": {"requestId": f"livecheck-{RUN}-cov", "authorizer": {"claims": {
            "sub": f"livecheck-operator-{RUN}", "email": "livecheck@example.com",
            "cognito:groups": "connected-services"}}},
    }
    r = _lambda.invoke(FunctionName=f"cms-{STAGE}-subscriptions-admin-data-sharing",
                       Payload=json.dumps(ev).encode())
    payload = json.loads(r["Payload"].read())
    assert payload.get("statusCode") == 200, payload
    return json.loads(payload["body"])


def _delivered_vins(body: dict) -> set:
    return {r.get("vin") for r in body["records"]}


def _withheld(body: dict) -> dict:
    """VIN → set of reasons."""
    out: dict = {}
    for w in body["withheld"]:
        out.setdefault(w["vin"], set()).add(w["reason"])
    return out


def _vehicle_id(vin: str) -> str:
    items = _ddb.Table(VEHICLES).query(IndexName="vin-index",
                                       KeyConditionExpression=Key("vin").eq(vin))["Items"]
    assert len(items) == 1, (vin, items)
    return items[0]["vehicleId"]


def _facts(vins: list) -> dict:
    resolved = {v: _vehicle_id(v) for v in vins}
    return load_vehicle_facts(client=_client, tables=GateTables(vehicles=VEHICLES, grants=GRANTS,
                                                                consent=CONSENT), resolved=resolved)


def _grant_row(vin: str) -> dict | None:
    item = _client.get_item(TableName=GRANTS, ConsistentRead=True, Key={
        "grant_key": {"S": f"vin#{vin}"}, "product_id": {"S": PRODUCT}}).get("Item")
    return _grants._d(item) if item else None


# ---------------------------------------------------------------------------
# Setup / teardown
# ---------------------------------------------------------------------------

def _pick_vins() -> list:
    """Three of today's live-tier cars in fleets granted the product, with sessions in WINDOW."""
    # The live tier plans by local day; after ~00:00Z the UTC date has no plan yet.
    today = os.environ.get("CS_LIVE_PLAN_DATE") or _now().date().isoformat()
    rows, kw = [], {"FilterExpression": "planDate = :d", "ExpressionAttributeValues": {":d": today},
                    "ProjectionExpression": "vin, vehicleId, fleetId"}
    while True:
        r = _ddb.Table(LIVE_PLAN).scan(**kw)
        rows += r["Items"]
        if "LastEvaluatedKey" not in r:
            break
        kw["ExclusiveStartKey"] = r["LastEvaluatedKey"]
    others = set()
    for s in _ddb.Table(SUBS).scan()["Items"]:
        if s.get("product_id") == PRODUCT and s.get("state") == "active":
            others |= set(s.get("vehicle_scope") or ())
    since = (_now() - WINDOW).strftime("%Y-%m-%dT%H:%M:%S")
    granted_fleets = {g["grant_key"][len("fleet#"):] for g in _ddb.Table(GRANTS).query(
        IndexName="product-index", KeyConditionExpression=Key("product_id").eq(PRODUCT))["Items"]
        if g["grant_key"].startswith("fleet#") and g.get("state") == "granted"}
    picked, seen = [], set()
    for row in sorted(rows, key=lambda r: r["vin"]):
        v, f = row["vin"], row.get("fleetId")
        if v in seen or v in others or f not in granted_fleets:
            continue
        seen.add(v)
        n = _ddb.Table(CHARGING).query(
            KeyConditionExpression=Key("vehicleId").eq(row["vehicleId"]) & Key("sessionStartTime").gte(since),
            Select="COUNT")["Count"]
        if n:
            picked.append(v)
        if len(picked) == 3:
            return picked
    pytest.skip(f"fewer than 3 live-tier cars with charging sessions in the window (got {picked})")


@pytest.fixture(scope="module")
def env():
    vins = _pick_vins()
    template = _ddb.Table(SUBS).get_item(Key={"subscription_id": INSURER_SUB})["Item"]
    base = {k: template[k] for k in ("schema_version", "terms_version", "tier", "delivery_target")
            if k in template}
    # As subscription_crud creates it: the pull route's quota counter updates a nested map.
    base["quota"] = {"limit": template["quota"]["limit"], "requests_in_window": 0, "window_start": ""}
    now_iso = _now().isoformat(timespec="milliseconds").replace("+00:00", "Z")
    for sid, cat in ((SUB_OK, "fleet_platform"), (SUB_BARRED, "consumer_reporting")):
        _ddb.Table(SUBS).put_item(Item={
            **base, "subscription_id": sid, "consumer_id": CONSUMER, "product_id": PRODUCT,
            "state": "active", "recipient_category": cat, "vehicle_scope": set(vins),
            "created_at": now_iso, "terms_accepted_at": now_iso,
        }, ConditionExpression="attribute_not_exists(subscription_id)")
    reg = _client.get_item(TableName=CONSENT, Key={"pk": {"S": f"vin#{vins[2]}"},
                                                  "sk": {"S": "subject"}}).get("Item")
    assert reg is None, f"{vins[2]} already has an owner registry entry; not a test target"
    saved = {}
    for v in vins:
        key = {"grant_key": {"S": f"vin#{v}"}, "product_id": {"S": PRODUCT}}
        saved[v] = _client.get_item(TableName=GRANTS, Key=key, ConsistentRead=True).get("Item")
        if saved[v] is not None:
            _client.delete_item(TableName=GRANTS, Key=key)
    state = {"vins": vins, "t0": _now(), "since": _now() - WINDOW, "saved": saved}
    try:
        yield state
    finally:
        for sid in (SUB_OK, SUB_BARRED):
            _ddb.Table(SUBS).delete_item(Key={"subscription_id": sid})
            for it in _ddb.Table(STATS).query(KeyConditionExpression=Key("subscription_id").eq(sid))["Items"]:
                _ddb.Table(STATS).delete_item(Key={"subscription_id": sid, "sk": it["sk"]})
        for v in vins:
            if saved.get(v) is not None:
                _client.put_item(TableName=GRANTS, Item=saved[v])
            else:
                _client.delete_item(TableName=GRANTS, Key={"grant_key": {"S": f"vin#{v}"},
                                                           "product_id": {"S": PRODUCT}})
        _client.delete_item(TableName=CONSENT, Key={"pk": {"S": f"vin#{vins[2]}"}, "sk": {"S": "subject"}})
        for it in _ddb.Table(CONSENT).query(
                KeyConditionExpression=Key("pk").eq(f"subject#{OWNER_SUBJECT}"))["Items"]:
            _ddb.Table(CONSENT).delete_item(Key={"pk": it["pk"], "sk": it["sk"]})


# ---------------------------------------------------------------------------
# Checks, in order
# ---------------------------------------------------------------------------

def test_01_vehicles_read_carries_the_gate_facts(env):
    facts = _facts(env["vins"])
    for v in env["vins"]:
        f = facts[v]
        item = _ddb.Table(VEHICLES).get_item(Key={"vehicleId": _vehicle_id(v)})["Item"]
        assert f.fleet_id == item["fleetId"]
        assert f.subject_key == f"fleet#{item['fleetId']}"
        assert (f.sold_to or None) == (item.get("sold_to") or None)


def test_02_baseline_delivers_and_stats_add_vins(env):
    body = _pull(SUB_OK, CONSUMER, env["since"])
    env["baseline_body"] = body  # test_10 reads the delivered records; later tests withhold them all
    assert set(env["vins"]) <= _delivered_vins(body), body["withheld"]
    assert not set(_withheld(body)) & set(env["vins"]), body["withheld"]
    stats = read_window(client=_client, table_name=STATS, subscription_id=SUB_OK, end=_now().date(), days=1)
    row = stats[-1]
    assert int(row["delivered"]) == len(body["records"])
    assert set(env["vins"]) <= set(row.get("vins_delivered") or ()), "ADD vins_delivered on real DynamoDB"


def test_03_barred_recipient_withholds(env):
    body = _pull(SUB_BARRED, CONSUMER, env["since"])
    assert body["records"] == []
    w = _withheld(body)
    assert set(env["vins"]) <= set(w) and all(w[v] == {"recipient_barred"} for v in env["vins"])


def test_04_vin_exclusion_beside_fleet_grant(env):
    a = env["vins"][0]
    r = _grants.revoke(client=_client, table_name=GRANTS, product_id=PRODUCT, actor=ACTOR,
                       now=_now(), request_id=f"{RUN}-excl", vins=[a])
    assert (r.planned, r.written) == (1, 1)
    row = _grant_row(a)
    assert row["state"] == "revoked" and "owner_fingerprint" not in row
    body = _pull(SUB_OK, CONSUMER, env["since"])
    assert _withheld(body).get(a) == {"not_granted"}
    assert a not in _delivered_vins(body)
    assert set(env["vins"][1:]) <= _delivered_vins(body)


def test_05_ownership_refresh_and_revoke_in_real_transactions(env):
    b = env["vins"][1]
    true_f = _facts([b])[b]
    stale = VehicleFacts(vin=b, sold_to="CUST-LIVECHECK-STALE", fleet_id=true_f.fleet_id,
                         subject_key=true_f.subject_key)
    r1 = _grants.grant(client=_client, table_name=GRANTS, product_id=PRODUCT, actor=ACTOR,
                       now=_now(), request_id=f"{RUN}-stale", vins=[stale])
    assert r1.written == 1
    before = _grant_row(b)
    time.sleep(1.1)
    t_refresh = _now()
    r2 = _grants.grant(client=_client, table_name=GRANTS, product_id=PRODUCT, actor=ACTOR,
                       now=t_refresh, request_id=f"{RUN}-refresh", vins=[true_f])
    assert r2.refreshed == (f"vin#{b}",) and r2.written == 1
    after = _grant_row(b)
    assert after["owner_fingerprint"] == ownership_fingerprint(sold_to=true_f.sold_to,
                                                               subject_key=true_f.subject_key)
    assert after["granted_at"] > before["granted_at"], "a VIN refresh restarts the grant"
    assert after["updated_at"] != before["updated_at"]
    r3 = _grants.revoke(client=_client, table_name=GRANTS, product_id=PRODUCT, actor=ACTOR,
                        now=_now(), request_id=f"{RUN}-revoke", vins=[b])
    assert r3.written == 1 and _grant_row(b)["state"] == "revoked"
    body = _pull(SUB_OK, CONSUMER, env["since"])
    assert _withheld(body).get(b) == {"not_granted"}


def test_06_owner_subject_ownership_consent_and_revoke(env):
    c = env["vins"][2]
    now = _now()
    _consent.register_owner(client=_client, table_name=CONSENT, vin=c, owner_id=OWNER_ID,
                            actor=ACTOR, now=now, request_id=f"{RUN}-reg")
    time.sleep(1)
    since = env["since"]
    # The fleet grant's member fingerprint no longer holds for the new subject.
    assert _withheld(_pull(SUB_OK, CONSUMER, since)).get(c) == {"ownership_changed"}

    f = _facts([c])[c]
    assert f.subject_key == OWNER_SUBJECT
    # Test code may back-date (the guard covers handlers): cover the pulled window.
    _grants.grant(client=_client, table_name=GRANTS, product_id=PRODUCT, actor=ACTOR, now=_now(),
                  request_id=f"{RUN}-cgrant", vins=[f], granted_at=now - WINDOW - timedelta(days=1))
    assert _withheld(_pull(SUB_OK, CONSUMER, since)).get(c) == {"no_consent"}

    _consent.record_consent(client=_client, table_name=CONSENT, subject_key=OWNER_SUBJECT, purpose=PURPOSE,
                            state="granted", explicit=True, notice_version="v1.0", channel="companion_app",
                            actor=ACTOR, now=_now(), request_id=f"{RUN}-cons",
                            effective_at=now - WINDOW - timedelta(days=1))
    body = _pull(SUB_OK, CONSUMER, since)
    assert c in _delivered_vins(body) and c not in _withheld(body)

    _consent.record_consent(client=_client, table_name=CONSENT, subject_key=OWNER_SUBJECT, purpose=PURPOSE,
                            state="revoked", explicit=True, notice_version="v1.0", channel="companion_app",
                            actor=ACTOR, now=_now(), request_id=f"{RUN}-consrev")
    body = _pull(SUB_OK, CONSUMER, since)
    assert c not in _delivered_vins(body), "one consent revoke stops the VIN at the next pull"
    assert _withheld(body).get(c) == {"consent_revoked"}


def test_07_coverage_reconciles_with_stats_rows(env):
    cov = _coverage(days=1)
    subs = [s for s in _ddb.Table(SUBS).scan()["Items"]
            if s.get("product_id") == PRODUCT and s.get("state") == "active"]
    delivered, vins, withheld = 0, set(), {}
    for s in subs:
        for row in read_window(client=_client, table_name=STATS, subscription_id=s["subscription_id"],
                               end=_now().date(), days=1):
            delivered += int(row.get("delivered", 0))
            vins |= set(row.get("vins_delivered") or ())
            for k, v in row.items():
                if k.startswith("withheld_"):
                    withheld[k[len("withheld_"):]] = withheld.get(k[len("withheld_"):], 0) + int(v)
    assert cov["funnel"]["records_delivered"] == delivered
    assert cov["funnel"]["delivered"] == len(vins)
    assert {w["reason"]: w["count"] for w in cov["withheld"]} == withheld
    for reason in ("recipient_barred", "not_granted", "ownership_changed", "no_consent", "consent_revoked"):
        assert withheld.get(reason, 0) > 0, reason


def test_08_safety_events_timestamp_is_epoch_ms(env):
    since = _now() - timedelta(days=7)
    body = _pull(INSURER_SUB, INSURER_CONSUMER, since)
    if not body["records"]:
        pytest.skip("no driving-behavior records in the last 7 days for the insurer archetype")
    lo, hi = _ms(since), _ms(_now() + timedelta(minutes=5))
    for rec in body["records"]:
        ts = int(rec["timestamp"])
        assert 10**12 < ts < 10**13, f"timestamp {ts} is not epoch ms"
        assert lo <= ts <= hi, f"timestamp {ts} outside the pulled window"


# ---------------------------------------------------------------------------
# 4b: live-tier telemetry under telemetry-hifi-v1 (after the 4b deploy)
# ---------------------------------------------------------------------------

TELEMETRY_PRODUCT = "telemetry-hifi-v1"
SUB_TELEM = f"livecheck-{RUN}-telem"
TELEMETRY = f"cms-{STAGE}-storage-telemetry"
_PROXY = os.path.abspath(os.path.join(_SUBS_DIR, "..", "..", "..", "modules", "cms_ui", "source",
                                      "handlers", "main_api", "connected_services_proxy.py"))


@pytest.fixture(scope="module")
def telem_env():
    """One live-tier car that reported in the last 30 minutes, whose fleet holds a telemetry-hifi-v1
    grant, in a test subscription (review c4b-1 W4: paginated plan scan, grant precondition)."""
    # The live tier plans by local day; after ~00:00Z the UTC date has no plan yet.
    today = os.environ.get("CS_LIVE_PLAN_DATE") or _now().date().isoformat()
    rows, kw = [], {"FilterExpression": "planDate = :d", "ExpressionAttributeValues": {":d": today},
                    "ProjectionExpression": "vin, vehicleId, fleetId"}
    while True:
        r = _ddb.Table(LIVE_PLAN).scan(**kw)
        rows += r["Items"]
        if "LastEvaluatedKey" not in r:
            break
        kw["ExclusiveStartKey"] = r["LastEvaluatedKey"]
    granted_fleets = {g["grant_key"][len("fleet#"):] for g in _ddb.Table(GRANTS).query(
        IndexName="product-index", KeyConditionExpression=Key("product_id").eq(TELEMETRY_PRODUCT))["Items"]
        if g["grant_key"].startswith("fleet#") and g.get("state") == "granted"}
    since_ms = _ms(_now() - timedelta(minutes=30))
    vin = None
    for row in sorted({r["vin"]: r for r in rows if r.get("fleetId") in granted_fleets}.values(),
                      key=lambda r: r["vin"]):
        n = _ddb.Table(TELEMETRY).query(
            KeyConditionExpression=Key("vehicleId").eq(row["vehicleId"]) & Key("timestamp").gte(since_ms),
            Select="COUNT", Limit=5)["Count"]
        if n:
            vin = row["vin"]
            break
    if vin is None:
        pytest.skip("no live-tier car reported telemetry in the last 30 minutes")
    template = _ddb.Table(SUBS).get_item(Key={"subscription_id": INSURER_SUB})["Item"]
    now_iso = _now().isoformat(timespec="milliseconds").replace("+00:00", "Z")
    _ddb.Table(SUBS).put_item(Item={
        **{k: template[k] for k in ("schema_version", "terms_version", "tier", "delivery_target") if k in template},
        "quota": {"limit": template["quota"]["limit"], "requests_in_window": 0, "window_start": ""},
        "subscription_id": SUB_TELEM, "consumer_id": CONSUMER, "product_id": TELEMETRY_PRODUCT,
        "state": "active", "recipient_category": "fleet_platform", "vehicle_scope": {vin},
        "created_at": now_iso, "terms_accepted_at": now_iso,
    }, ConditionExpression="attribute_not_exists(subscription_id)")
    try:
        yield {"vin": vin, "since": _now() - timedelta(minutes=30)}
    finally:
        _ddb.Table(SUBS).delete_item(Key={"subscription_id": SUB_TELEM})
        for it in _ddb.Table(STATS).query(KeyConditionExpression=Key("subscription_id").eq(SUB_TELEM))["Items"]:
            _ddb.Table(STATS).delete_item(Key={"subscription_id": SUB_TELEM, "sk": it["sk"]})


def test_09_live_tier_telemetry_is_delivered_in_the_product_format(telem_env):
    import importlib.util
    body = _pull(SUB_TELEM, CONSUMER, telem_env["since"])
    vin = telem_env["vin"]
    assert vin not in _withheld(body), body["withheld"]
    recs = [r for r in body["records"] if r["vin"] == vin]
    assert recs, "the live-tier car's records were not delivered"
    for r in recs:
        assert isinstance(r["signals"], dict) and r["signals"]
        assert int(r["timestamp"]) > 10**12
    # The live-tier campaign sends two frames (seen 2026-11-10 21:16Z, 120 records): a 30-signal
    # drive frame with speed and an 11-signal door frame; both carry the position.
    live = [r for r in recs if r.get("campaignSyncId") == "cms-live-vehicle-signals"]
    assert live and all({"lat", "lng"} <= set(r["signals"]) for r in live)
    assert any("speed" in r["signals"] for r in live)
    name = "cms_connected_services_proxy_live"
    spec = importlib.util.spec_from_file_location(name, _PROXY)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    served = mod.validate_records_shape(body)
    assert served["count"] == len(body["records"]) and served["withheld"] == [], \
        "CMS's consumer dropped a delivered record"


# ---------------------------------------------------------------------------
# Group 5 deploy (prompt 404): the three backend changes the screens read
# ---------------------------------------------------------------------------

def _forbidden_ids_anywhere(value) -> bool:
    if isinstance(value, dict):
        return any(k in ("fleetId", "driverId") or _forbidden_ids_anywhere(v) for k, v in value.items())
    if isinstance(value, list):
        return any(_forbidden_ids_anywhere(v) for v in value)
    return False


def _operator_invoke(fn: str, ev: dict) -> dict:
    ev.setdefault("requestContext", {}).update({
        "requestId": f"livecheck-{RUN}-{uuid.uuid4().hex[:6]}",
        "authorizer": {"claims": {"sub": f"livecheck-operator-{RUN}", "email": "livecheck@example.com",
                                  "cognito:groups": "connected-services"}}})
    r = _lambda.invoke(FunctionName=f"cms-{STAGE}-subscriptions-{fn}", Payload=json.dumps(ev).encode())
    payload = json.loads(r["Payload"].read())
    assert payload.get("statusCode") == 200, payload
    return payload


def test_10_records_carry_truncated_and_no_nested_ids(env):
    body = env["baseline_body"]  # test_02's pull, before tests 3-6 withhold the cars
    assert body["truncated"] is False, "a small pull is not cut by the byte budget"
    assert body["records"], "the pull should deliver something to check"
    assert not _forbidden_ids_anywhere(body["records"])
    later = _pull(SUB_OK, CONSUMER, env["since"])  # every car withheld by now: still a bool
    assert later["truncated"] is False


def test_11_delivery_route_carries_the_subscription_terms(env):
    payload = _operator_invoke("admin-data-sharing", {
        "httpMethod": "GET", "resource": "/admin/products/{productId}/delivery",
        "pathParameters": {"productId": PRODUCT}, "queryStringParameters": {"days": "1"}})
    subs = {s["subscription_id"]: s for s in json.loads(payload["body"])["subscriptions"]}
    row = _ddb.Table(SUBS).get_item(Key={"subscription_id": SUB_OK})["Item"]
    s = subs[SUB_OK]
    assert s["subscriber_label"] is None, "the livecheck consumer has no profile: null, not a default"
    assert s["recipient_category"] == "fleet_platform"
    for k in ("tier", "schema_version", "terms_version", "terms_accepted_at"):
        assert s[k] == (str(row[k]) if row.get(k) is not None else None), k
    assert s["vehicle_scope_count"] == len(env["vins"])
    # (the test's subscription ids embed CONSUMER by construction, so check keys, not the string)
    assert '"consumer_id"' not in payload["body"]
    assert all("consumer_id" not in sub for sub in subs.values())


def test_12_grants_list_carries_no_operator_identity(env):
    payload = _operator_invoke("admin-grants", {
        "httpMethod": "GET", "resource": "/admin/grants",
        "queryStringParameters": {"product": PRODUCT}})
    rows = json.loads(payload["body"])["rows"]
    assert rows, "the migrated grants should list"
    assert all("granted_by" not in r for r in rows)
    assert "@" not in payload["body"] and ACTOR not in payload["body"]
