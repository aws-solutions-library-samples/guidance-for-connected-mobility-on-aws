# SPDX-License-Identifier: Apache-2.0
"""Tests for backfill_vehicle_attributes.py (spec 2026-12-17-platform-core-modules § 10, M1 backfill).

botocore Stubber on a real DynamoDB client: an unexpected call (a write in a dry run, an extra page) fails the
test, and every expected write is matched on its exact parameters, including the condition.
"""
import io
import os
import sys

import boto3
import pytest
from botocore.stub import Stubber

_SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import backfill_vehicle_attributes as bva  # noqa: E402

MODELS = "cms-test-model-manifest"
VEHICLES = "cms-test-storage-vehicles"
COND = "attribute_exists(#k) AND attribute_not_exists(#f)"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("MODEL_MANIFEST_TABLE_NAME", MODELS)
    monkeypatch.setenv("VEHICLES_TABLE_NAME", VEHICLES)
    for k in ("AWS_PROFILE", "AWS_SESSION_TOKEN"):
        monkeypatch.delenv(k, raising=False)


@pytest.fixture
def client():
    return boto3.client("dynamodb", region_name="us-west-2", aws_access_key_id="x",
                        aws_secret_access_key="x", endpoint_url="http://127.0.0.1:9")


def model_row(name, version, **extra):
    row = {"pk": {"S": f"MODEL#{name}#{version}"}, "sk": {"S": f"MODEL#{name}"}}
    row.update(extra)
    return row


def car(vid, vin=None, **extra):
    row = {"vehicleId": {"S": vid}, "vin": {"S": vin or vid}}
    row.update(extra)
    return row


def meridian(vid, model="Windrose", year="2024", **extra):
    return car(vid, make={"S": "Meridian"}, model={"S": model}, year={"N": year}, **extra)


def scan_resp(items, lek=None):
    resp = {"Items": items}
    if lek:
        resp["LastEvaluatedKey"] = lek
    return resp


def write_params(table, key, field, av, key_attr):
    return {
        "TableName": table,
        "Key": key,
        "UpdateExpression": "SET #f = :v",
        "ConditionExpression": COND,
        "ExpressionAttributeNames": {"#f": field, "#k": key_attr},
        "ExpressionAttributeValues": {":v": av},
    }


def vwrite(st, vid, field, value):
    st.add_response("update_item", {}, write_params(VEHICLES, {"vehicleId": {"S": vid}}, field,
                                                    {"S": value}, "vehicleId"))


def mwrite(st, name, version, field, av):
    st.add_response("update_item", {}, write_params(
        MODELS, {"pk": {"S": f"MODEL#{name}#{version}"}, "sk": {"S": f"MODEL#{name}"}}, field, av, "pk"))


def run(client, apply):
    out = io.StringIO()
    bf = bva.run(client, "test", apply, out=out)
    return bf, out.getvalue()


# ── dry run ────────────────────────────────────────────────────────────────

def test_dry_run_writes_nothing_and_prints_counts(client):
    with Stubber(client) as st:
        st.add_response("scan", scan_resp([model_row("MERIDIAN-WINDROSE", "1")]),
                        {"TableName": MODELS, "ConsistentRead": True})
        st.add_response("scan", scan_resp([meridian("MRDN0000000000001", purchaseDate={"S": "2024-05-02"})]),
                        {"TableName": VEHICLES})
        bf, out = run(client, apply=False)
        st.assert_no_pending_responses()  # and no update_item was queued: any write would raise
    assert "DRY RUN" in out
    assert bf.counts["model.bodyType"]["would-write"] == 1
    assert bf.counts["model.batteryCapacityKwh"]["would-write"] == 1
    for f in bva.VEHICLE_FIELDS:
        assert bf.counts[f"vehicles.{f}"]["would-write"] == 1, f
        assert bf.counts[f"vehicles.{f}"]["written"] == 0
    assert "vehicles.inServiceDate" in out and "would-write=1" in out


# ── apply ──────────────────────────────────────────────────────────────────

def test_apply_writes_each_field_with_its_own_condition(client):
    vid = "MRDN0000000000002"
    with Stubber(client) as st:
        st.add_response("scan", scan_resp([]), {"TableName": MODELS, "ConsistentRead": True})
        st.add_response("scan", scan_resp([meridian(
            vid, model="Crestwind", year="2026",
            startingFacts={"M": {"inServiceDate": {"S": "2026-02-03T10:11:12Z"}}},
            purchaseDate={"S": "2020-01-01"})]), {"TableName": VEHICLES})
        vwrite(st, vid, "inServiceDate", "2026-02-03")  # startingFacts wins; date-time keeps its date part
        vwrite(st, vid, "plant", "MRD-PDX2")
        vwrite(st, vid, "buildDate", "2025-10-15")
        vwrite(st, vid, "market", "US")
        vwrite(st, vid, "trim", "Standard")
        bf, out = run(client, apply=True)
        st.assert_no_pending_responses()
    for f in bva.VEHICLE_FIELDS:
        assert bf.counts[f"vehicles.{f}"]["written"] == 1, f
    assert "APPLY" in out


def test_condition_failure_counts_as_kept(client):
    vid = "MRDN0000000000003"
    with Stubber(client) as st:
        st.add_response("scan", scan_resp([]), {"TableName": MODELS, "ConsistentRead": True})
        st.add_response("scan", scan_resp([car(vid, purchaseDate={"S": "2023-07-09"})]), {"TableName": VEHICLES})
        st.add_client_error("update_item", service_error_code="ConditionalCheckFailedException",
                            expected_params=write_params(VEHICLES, {"vehicleId": {"S": vid}}, "inServiceDate",
                                                         {"S": "2023-07-09"}, "vehicleId"))
        bf, _ = run(client, apply=True)
        st.assert_no_pending_responses()
    assert bf.counts["vehicles.inServiceDate"]["kept"] == 1
    assert bf.counts["vehicles.inServiceDate"]["written"] == 0


def test_value_already_on_row_is_kept_without_a_write(client):
    vid = "MRDN0000000000004"
    with Stubber(client) as st:
        st.add_response("scan", scan_resp([]), {"TableName": MODELS, "ConsistentRead": True})
        st.add_response("scan", scan_resp([meridian(vid, purchaseDate={"S": "2024-01-01"},
                                                    trim={"S": "Extended Range"},
                                                    inServiceDate={"S": "2023-12-30"})]),
                        {"TableName": VEHICLES})
        vwrite(st, vid, "plant", "MRD-PDX1")
        vwrite(st, vid, "buildDate", "2023-10-15")
        vwrite(st, vid, "market", "US")
        bf, _ = run(client, apply=True)
        st.assert_no_pending_responses()
    assert bf.counts["vehicles.trim"]["kept"] == 1
    assert bf.counts["vehicles.inServiceDate"]["kept"] == 1


# ── refusals and skips ─────────────────────────────────────────────────────

@pytest.mark.parametrize("bad", ["2025-3-1", "03/01/2025", "2025-02-30", "2025-03-01 10:00", "soon", ""])
def test_bad_dates_refused_and_counted_never_written(client, bad):
    with Stubber(client) as st:
        st.add_response("scan", scan_resp([]), {"TableName": MODELS, "ConsistentRead": True})
        st.add_response("scan", scan_resp([car("X1", startingFacts={"M": {"inServiceDate": {"S": bad}}},
                                               purchaseDate={"S": "2024-01-01"})]) if bad else
                        scan_resp([car("X1", purchaseDate={"S": "2025-3-1"})]),
                        {"TableName": VEHICLES})
        bf, _ = run(client, apply=True)
        st.assert_no_pending_responses()
    assert bf.counts["vehicles.inServiceDate"]["refused"] == 1
    assert bf.counts["vehicles.inServiceDate"]["written"] == 0


def test_normalize_date_rules():
    assert bva.normalize_date("2025-03-01") == "2025-03-01"
    assert bva.normalize_date("2025-03-01T00:00:00+00:00") == "2025-03-01"
    assert bva.normalize_date("2025-03-01T00:00:00.123Z") == "2025-03-01"
    assert bva.normalize_date("2025-3-1") is None
    assert bva.normalize_date("2025-03-01T") is None


@pytest.mark.parametrize("bench", [
    car("MRBS0000000000001", purchaseDate={"S": "2024-01-01"}),
    meridian("MRDN0000000000009", purchaseDate={"S": "2024-01-01"}, silBench={"BOOL": True}),
])
def test_bench_rows_skipped(client, bench):
    with Stubber(client) as st:
        st.add_response("scan", scan_resp([]), {"TableName": MODELS, "ConsistentRead": True})
        st.add_response("scan", scan_resp([bench]), {"TableName": VEHICLES})
        bf, _ = run(client, apply=True)
        st.assert_no_pending_responses()
    for f in bva.VEHICLE_FIELDS:
        assert bf.counts[f"vehicles.{f}"]["skipped"] == 1, f
        assert bf.counts[f"vehicles.{f}"]["written"] == 0


def test_non_meridian_car_gets_only_in_service_date(client):
    with Stubber(client) as st:
        st.add_response("scan", scan_resp([]), {"TableName": MODELS, "ConsistentRead": True})
        st.add_response("scan", scan_resp([car("1FT0000000000001", make={"S": "Acme"}, model={"S": "Windrose"},
                                               purchaseDate={"S": "2022-06-06"})]), {"TableName": VEHICLES})
        vwrite(st, "1FT0000000000001", "inServiceDate", "2022-06-06")
        bf, _ = run(client, apply=True)
        st.assert_no_pending_responses()
    assert bf.counts["vehicles.plant"]["skipped"] == 1


# ── paging ─────────────────────────────────────────────────────────────────

def test_paging_followed_on_both_tables(client):
    lek_m = {"pk": {"S": "MODEL#MERIDIAN-WINDROSE#1"}, "sk": {"S": "MODEL#MERIDIAN-WINDROSE"}}
    lek_v = {"vehicleId": {"S": "A"}}
    with Stubber(client) as st:
        st.add_response("scan", scan_resp([model_row("MERIDIAN-WINDROSE", "1")], lek_m),
                        {"TableName": MODELS, "ConsistentRead": True})
        st.add_response("scan", scan_resp([model_row("MERIDIAN-ZEPHYR", "1")]),
                        {"TableName": MODELS, "ConsistentRead": True, "ExclusiveStartKey": lek_m})
        st.add_response("scan", scan_resp([car("A", purchaseDate={"S": "2024-01-01"})], lek_v),
                        {"TableName": VEHICLES})
        st.add_response("scan", scan_resp([car("B", purchaseDate={"S": "2024-02-02"})]),
                        {"TableName": VEHICLES, "ExclusiveStartKey": lek_v})
        bf, _ = run(client, apply=False)
        st.assert_no_pending_responses()
    assert bf.counts["model.bodyType"]["would-write"] == 2
    assert bf.counts["vehicles.inServiceDate"]["would-write"] == 2


# ── model rows ─────────────────────────────────────────────────────────────

def test_model_rows_of_every_version_written(client):
    with Stubber(client) as st:
        st.add_response("scan", scan_resp([
            model_row("MERIDIAN-WINDROSE", "1"),
            model_row("MERIDIAN-WINDROSE", "2"),
            model_row("MERIDIAN-SIROCCO", "1", powertrain={"S": "ICE_DIESEL"}),
            model_row("RETIRED-MODEL", "1"),
            {"pk": {"S": "DECODER#x"}, "sk": {"S": "DECODER#x"}},
        ]), {"TableName": MODELS, "ConsistentRead": True})
        for v in ("1", "2"):
            mwrite(st, "MERIDIAN-WINDROSE", v, "bodyType", {"S": "suv"})
            mwrite(st, "MERIDIAN-WINDROSE", v, "batteryCapacityKwh", {"N": "79"})
        mwrite(st, "MERIDIAN-SIROCCO", "1", "bodyType", {"S": "pickup"})
        st.add_response("scan", scan_resp([]), {"TableName": VEHICLES})
        bf, _ = run(client, apply=True)
        st.assert_no_pending_responses()
    assert bf.counts["model.bodyType"]["written"] == 3
    assert bf.counts["model.batteryCapacityKwh"]["written"] == 2
    # ICE Sirocco and the non-Meridian model get no battery.
    assert bf.counts["model.batteryCapacityKwh"]["skipped"] == 2


# ── catalogue checks ───────────────────────────────────────────────────────

def test_seed_values_pass_the_catalogue():
    cat = bva.load_catalogue()
    for seed in bva._MERIDIAN_BUILD_SEED.values():
        for f in ("plant", "market", "trim"):
            assert bva.check_value(cat[f], seed[f]), (f, seed[f])
    for kwh in bva._MODEL_BATTERY_KWH.values():
        assert bva.check_value(cat["batteryCapacityKwh"], kwh)
    for model in bva._MERIDIAN_BUILD_SEED:
        assert bva.check_value(cat["bodyType"], bva._MODEL_BODY_TYPE[model]), model


def test_catalogue_refuses_out_of_range_values():
    cat = bva.load_catalogue()
    assert not bva.check_value(cat["batteryCapacityKwh"], 0)
    assert not bva.check_value(cat["batteryCapacityKwh"], 301)
    assert not bva.check_value(cat["market"], "USA")
    assert not bva.check_value(cat["plant"], "mrd pdx")
    assert not bva.check_value(cat["bodyType"], "Pickup")
    assert not bva.check_value(cat["buildDate"], "2025-3-1")


def test_body_type_table_equals_the_seed_table():
    """The backfill's copy of the Meridian bodyType table is the seeds' table (import is reserved to writers)."""
    import vehicle_starting_facts

    assert bva._MODEL_BODY_TYPE == vehicle_starting_facts._MODEL_BODY_TYPE
