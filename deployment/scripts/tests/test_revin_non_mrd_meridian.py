# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""revin_non_mrd_meridian: phases, gate, dry-run isolation and verify, on moto DynamoDB.

The moto tables carry the live staging key schemas and indexes (``_revin_fakes``), so a
wrong key, a missing index or a condition that does not hold fails here as it would live.
IoT is ``FakeIoT``. Every state file goes to ``tmp_path``; no test touches ``/tmp``.
"""
from __future__ import annotations

import json
import os
import sys
from decimal import Decimal

import boto3
import pytest
from moto import mock_aws

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(_HERE, "..")))
sys.path.insert(0, _HERE)

import readonly_guard  # noqa: E402
import rename_tesla_fleet as ren  # noqa: E402
import revin_iot  # noqa: E402
import revin_non_mrd_meridian as rv  # noqa: E402
from _revin_fakes import ACCOUNT, REGION, FakeIoT, create_cms_tables  # noqa: E402

CSP, DEM, Y5 = "CS" + "PR", "DE" + "MO", "5YJ" + "3E1EA1PF"
OLD_FLEET = "FLEET-" + "TES" + "LA-OFFBOARD"
NEW_FLEET = "FLEET-MERIDIAN-EV-OFFBOARD"
TESLA, MODEL3, DEMOMOTORS = "Te" + "sla", "Mo" + "del 3", "De" + "mo" + "Mo" + "tors"
F1_VIN = "JT" + "DKN3DU0A0123456"  # a carmaker-shaped VIN left by an older demo generation

C1, C2 = f"{CSP}0000000000001", f"{CSP}0000000000002"
D11, D12 = f"{DEM}0000000000011", f"{DEM}0000000000012"
Y1, Y2 = f"{Y5}000001", f"{Y5}000002"
N = {v: __import__("revin_map").new_vin(v) for v in (C1, C2, D11, D12, Y1, Y2)}
VID = {C1: "VEH-CS-DEMO-0001", C2: "VEH-CS-DEMO-0002", D11: "VEH-DEMO-PUB-011",
       D12: "VEH-DEMO-PUB-012", Y1: Y1, Y2: Y2}
DST = {**VID, Y1: N[Y1], Y2: N[Y2]}
COUNTS = {"csp": 2, "dem": 2, "5yj": 2}
SUBS = f"cms-staging-storage-subscriptions-{REGION}-{ACCOUNT}"
MODEL_TYPE = "MERIDIAN-AZIMUTH"  # a valid model thing type name (SDV OTA D4)


@pytest.fixture(autouse=True)
def _offline(monkeypatch, tmp_path):
    for k in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_SESSION_TOKEN", "AWS_ENDPOINT_URL",
              "AWS_ENDPOINT_URL_DYNAMODB", "AWS_ENDPOINT_URL_IOT"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "none"))
    monkeypatch.setattr(rv, "EXPECTED_COUNTS", dict(COUNTS))
    monkeypatch.setattr(rv, "SCAN_SEGMENTS", 1)  # moto does not partition parallel scans
    monkeypatch.setattr(revin_iot, "_REGISTRY_WAIT_S", 0.0)
    monkeypatch.setattr(revin_iot, "_DETACH_WAIT_S", 0.0)
    yield
    readonly_guard._uninstall_process_guard_for_tests()
    boto3.DEFAULT_SESSION = None


def _seed(ddb, iot) -> None:
    put = lambda t, item: ddb.Table(f"cms-staging-{t}").put_item(Item=item)  # noqa: E731
    fleets = {C1: "FLEET-MERIDIAN-ONBOARD", C2: "WPR-RENTAL", D11: "FLEET-DEMO-PUB",
              D12: "FLEET-DEMO-PUB", Y1: OLD_FLEET, Y2: OLD_FLEET}
    makes = {C1: "Meridian", C2: "Meridian", D11: "Meridian", D12: DEMOMOTORS, Y1: TESLA, Y2: TESLA}
    for f in set(fleets.values()):
        put("storage-fleets", {"fleetId": f, "fleetName": f.title(), "name": f.title(),
                               "status": "active", "createdAt": "2026-09-18"})
    put("storage-fleets", {"fleetId": OLD_FLEET, "fleetName": f"{TESLA} {MODEL3} offboard",
                           "name": f"{TESLA} offboard", "status": "active", "createdAt": "2026-09-18",
                           "data_source": "cloud-telemetry"})
    for old in (C1, C2, D11, D12, Y1, Y2):
        vid = VID[old]
        key = N[Y1] if old == Y1 else vid  # Y1: row already under the new key (a run that stopped part-way)
        row = {"vehicleId": key, "vin": old, "make": makes[old], "fleetId": fleets[old],
               "licensePlate": "SIM-1", "odometer": Decimal("1234"), "year": Decimal("2024"),
               "modelManifestName": MODEL_TYPE}  # SDV OTA D4: the thing type revin_iot assigns
        if old in (Y1, Y2):
            row["model"] = MODEL3
        put("storage-vehicles", row)
        put("storage-fleet-enrollment", {"PK": f"FLEET#{fleets[old]}", "SK": f"VEHICLE#{vid}",
                                         "vehicleId": vid, "fleetId": fleets[old], "enrolledAt": "2026-09-19"})
    put("storage-vehicles", {"vehicleId": "VEH-MRDN-0001", "vin": "MRDN0000000000001", "make": "Meridian"})
    for i in range(3):
        put("storage-telemetry", {"vehicleId": VID[D11], "timestamp": Decimal(1000 + i), "vin": F1_VIN})
    put("storage-telemetry", {"vehicleId": VID[D11], "timestamp": Decimal(2000), "speed": Decimal("10")})
    put("storage-telemetry", {"vehicleId": VID[C1], "timestamp": Decimal(1000), "vin": C1})
    put("storage-dtc-history", {"vehicleId": VID[D12], "timestamp": Decimal(5), "vin": F1_VIN, "code": "P0420"})
    put("storage-service-history", {"vehicleId": VID[C2], "serviceDate": "2026-01-01", "vin": C2,
                                    "narrative": f"serviced {C2}"})
    put("storage-safety-events", {"eventId": "ev-1", "vehicleId": VID[D11], "vin": F1_VIN})
    ddb.Table(SUBS).put_item(Item={"subscription_id": "sub-1", "consumer_id": "c", "created_at": "x",
                                   "vehicle_scope": {C1, C2, "MRDN0000000000001"}})
    put("campaigns", {"campaignId": f"uds-dtc-{D11}-sim1", "targetArn": f"vehicle:{D11}",
                      "status": "RUNNING", "sourceFleetId": "FLEET-DEMO-PUB"})
    put("campaigns", {"campaignId": "fleet-wide-1", "targetArn": "fleet:x", "status": "RUNNING"})
    for old in (D11, D12):
        cert = iot.add_thing(old, vehicle_id=VID[old])
        put("storage-vehicle-certificates", {
            "vehicleId": VID[old], "thingName": old, "vin": old, "certificateArn": cert,
            "certificateId": iot.certs[cert]["id"], "certificatePem": "P", "privateKey": "K",
            "publicKey": "U", "policyName": "CMS-Vehicle-IoT-Policy", "status": "ACTIVE"})
    iot.add_thing("MRDN0000000000001", vehicle_id="VEH-MRDN-0001")


@pytest.fixture
def world(monkeypatch):
    with mock_aws():
        client = boto3.client("dynamodb", region_name=REGION)
        create_cms_tables(client)
        ddb = boto3.resource("dynamodb", region_name=REGION)
        iot = FakeIoT()
        _seed(ddb, iot)
        monkeypatch.setattr(rv, "make_iot_client", lambda session: iot)
        yield ddb, client, iot


def _ctx(world, tmp_path, apply=True):
    ddb, client, iot = world
    return rv.Ctx(ddb, client, iot, apply=apply, state_dir=str(tmp_path), region=REGION,
                  account=ACCOUNT, sleep=lambda s: None)


def _main(tmp_path, *args, telemetry_scan: bool = False, account: str | None = ACCOUNT) -> int:
    acct = ["--account-id", account] if "--apply" in args and account and "--account-id" not in args else []
    try:
        return rv.main(["--stage", "staging", "--state-dir", str(tmp_path),
                        *([] if telemetry_scan else ["--skip-global-telemetry-scan"]), *acct, *args])
    finally:
        readonly_guard._uninstall_process_guard_for_tests()
        boto3.DEFAULT_SESSION = None


def _snapshot(client) -> dict:
    out = {}
    for name in client.list_tables()["TableNames"]:
        items = client.scan(TableName=name, ConsistentRead=True)["Items"]
        out[name] = sorted(json.dumps(i, sort_keys=True) for i in items)
    return out


def _rename(client, *, create_only=False, delete_only=False):
    return ren.rename_fleet(client, stage="staging", old_fleet_id=OLD_FLEET, new_fleet_id=NEW_FLEET,
                            apply=True, create_only=create_only, delete_only=delete_only)


def _migrate(world, tmp_path, through="verify"):
    _, client, _ = world
    assert _main(tmp_path, "--apply", "--phase", "baseline") == 0
    assert _rename(client, create_only=True)["error"] is None
    for ph in rv.PHASES[1:]:
        rc = _main(tmp_path, "--apply", "--phase", ph)
        assert rc == 0, ph
        if ph == through:
            break


def _verify_problems(world, tmp_path) -> dict:
    ctx = _ctx(world, tmp_path)
    cohort, h = rv.load_map(ctx.map_path(dry=False))
    return rv.phase_verify(ctx, cohort, h)


# ── dry run isolation (cycle-3 C-2) ───────────────────────────────────────

def test_dry_run_all_phases_writes_nothing_to_aws_and_only_dryrun_files(world, tmp_path):
    ddb, client, iot = world
    before = _snapshot(client)
    rc = _main(tmp_path)
    assert rc == 0
    assert _snapshot(client) == before
    assert iot.writes() == []
    names = sorted(os.listdir(tmp_path))
    assert names and all(n.startswith("revin_dryrun_") or n == "none" for n in names), names


def test_dry_run_installs_the_process_guard_before_any_client(world, tmp_path, monkeypatch):
    seen = {}
    real = rv.make_iot_client

    def spy(session):
        seen["guard"] = readonly_guard.process_guard_installed()
        return real(session)

    monkeypatch.setattr(rv, "make_iot_client", spy)
    _main(tmp_path, "--phase", "baseline")
    assert seen["guard"] is True


def test_dry_run_baseline_does_not_write_apply_time_files(world, tmp_path):
    assert _main(tmp_path, "--phase", "baseline") == 0
    assert not [n for n in os.listdir(tmp_path) if n.startswith(("revin_prebaseline", "revin_phase", "staging_"))]


def test_dry_run_records_do_not_open_the_apply_gate(world, tmp_path):
    assert _main(tmp_path) == 0
    assert _main(tmp_path, "--apply", "--phase", "events") == 2


# ── apply gate ────────────────────────────────────────────────────────────

def test_apply_needs_a_phase(world, tmp_path):
    assert _main(tmp_path, "--apply") == 2


def test_apply_without_a_phase_runs_nothing_even_with_a_map(world, tmp_path):
    _, client, _ = world
    assert _main(tmp_path, "--apply", "--phase", "baseline") == 0
    _rename(client, create_only=True)
    before = _snapshot(client)
    assert _main(tmp_path, "--apply") == 2
    assert _snapshot(client) == before
    assert not (tmp_path / "revin_phase_staging_vehicleid.json").exists()


def test_apply_write_phase_without_map_is_refused(world, tmp_path):
    assert _main(tmp_path, "--apply", "--phase", "vehicleid") == 2


def test_apply_baseline_writes_map_and_prebaselines_once(world, tmp_path):
    assert _main(tmp_path, "--apply", "--phase", "baseline") == 0
    m = tmp_path / "staging_vin_remap.tsv"
    lines = m.read_text().splitlines()
    assert len(lines) == 6 and all(len(l.split("\t")) == 3 for l in lines)
    assert f"{Y1}\t{Y1}\t{N[Y1]}" in lines, "5YJ rows name the pre-migration vehicleId"
    pre = sorted(n for n in os.listdir(tmp_path) if n.startswith("revin_prebaseline_cms_"))
    assert "revin_prebaseline_cms_storage_fleet_enrollment.json" in pre
    assert "revin_prebaseline_cms_campaigns.json" in pre
    mtimes = {n: os.stat(tmp_path / n).st_mtime_ns for n in pre + [m.name]}
    assert _main(tmp_path, "--apply", "--phase", "baseline") == 0
    assert {n: os.stat(tmp_path / n).st_mtime_ns for n in mtimes} == mtimes


def test_skipping_a_phase_is_refused(world, tmp_path):
    _, client, _ = world
    assert _main(tmp_path, "--apply", "--phase", "baseline") == 0
    _rename(client, create_only=True)
    assert _main(tmp_path, "--apply", "--phase", "events") == 2


def test_earlier_phase_cannot_rerun_after_a_later_one(world, tmp_path):
    _migrate(world, tmp_path, through="events")
    assert _main(tmp_path, "--apply", "--phase", "vehicleid") == 2
    assert _main(tmp_path, "--apply", "--phase", "events") == 0  # same phase: resume is fine


def test_record_for_another_map_does_not_open_the_gate(world, tmp_path):
    _migrate(world, tmp_path, through="vehicleid")
    rec = tmp_path / "revin_phase_staging_vehicleid.json"
    doc = json.loads(rec.read_text())
    doc["map_sha256"] = "0" * 64
    rec.write_text(json.dumps(doc))
    assert _main(tmp_path, "--apply", "--phase", "events") == 2


def test_vehicleid_refused_until_new_fleet_row_exists(world, tmp_path):
    """The fleet-row check on its own: enrollment already under the new PK, fleet row missing."""
    ddb, _, _ = world
    assert _main(tmp_path, "--apply", "--phase", "baseline") == 0
    en = ddb.Table("cms-staging-storage-fleet-enrollment")
    for vid in (Y1, Y2):
        old = en.get_item(Key={"PK": f"FLEET#{OLD_FLEET}", "SK": f"VEHICLE#{vid}"})["Item"]
        en.put_item(Item={**old, "PK": f"FLEET#{NEW_FLEET}", "fleetId": NEW_FLEET})
        en.delete_item(Key={"PK": f"FLEET#{OLD_FLEET}", "SK": f"VEHICLE#{vid}"})
    ctx = _ctx(world, tmp_path)
    cohort, _ = rv.load_map(ctx.map_path(dry=False))
    res = rv.phase_vehicleid(ctx, cohort)
    assert res["status"] == "refused" and "new fleet row" in res["problems"][0]


def test_stage_guard(world, tmp_path):
    assert rv.main(["--stage", "prod", "--state-dir", str(tmp_path)]) == 2


# ── full migration ────────────────────────────────────────────────────────

def test_full_migration_converges_and_verify_passes(world, tmp_path):
    ddb, client, iot = world
    _migrate(world, tmp_path)
    res = _verify_problems(world, tmp_path)
    assert res["status"] == "ok", res
    assert res["baseline_used"] is True
    v = lambda vid: ddb.Table("cms-staging-storage-vehicles").get_item(Key={"vehicleId": vid})["Item"]  # noqa: E731
    for old in (C1, C2, D11, D12, Y1, Y2):
        row = v(DST[old])
        assert row["vin"] == N[old] and row["make"] == "Meridian"
    assert v(DST[D12])["licensePlate"] == "SIM-1"
    assert v(N[Y2])["model"] == "Trailwind" and v(N[Y2])["fleetId"] == NEW_FLEET
    assert "Item" not in ddb.Table("cms-staging-storage-vehicles").get_item(Key={"vehicleId": Y2})
    # F1 rows now carry the vehicle's own new VIN; rows without vin stay without
    tel = ddb.Table("cms-staging-storage-telemetry").query(
        KeyConditionExpression=boto3.dynamodb.conditions.Key("vehicleId").eq(VID[D11]))["Items"]
    assert sorted(r.get("vin", "-") for r in tel) == ["-", N[D11], N[D11], N[D11]]
    sub = ddb.Table(SUBS).get_item(Key={"subscription_id": "sub-1"})["Item"]
    assert sub["vehicle_scope"] == {N[C1], N[C2], "MRDN0000000000001"}
    camp = ddb.Table("cms-staging-campaigns").get_item(Key={"campaignId": f"uds-dtc-{N[D11]}-sim1"})["Item"]
    assert camp["targetArn"] == f"vehicle:{N[D11]}" and camp["status"] == "RUNNING"
    assert "Item" not in ddb.Table("cms-staging-campaigns").get_item(Key={"campaignId": f"uds-dtc-{D11}-sim1"})
    assert D11 not in iot.things and N[D11] in iot.things
    # prose fields are history; left as written
    sh = ddb.Table("cms-staging-storage-service-history").get_item(
        Key={"vehicleId": VID[C2], "serviceDate": "2026-01-01"})["Item"]
    assert sh["vin"] == N[C2] and sh["narrative"] == f"serviced {C2}"
    assert _rename(client, delete_only=True)["error"] is None


def test_part_moved_5yj_vehicle_has_its_enrollment_moved_and_verified(world, tmp_path):
    """Cycle-3 C-3: a 5YJ vehicle whose vehicles row already sits under the new key (the shape
    the 2026-10-02 authoring write left, since restored) is finished, not skipped. Y2 covers the
    pre-migration shape all six have on staging now."""
    ddb, client, _ = world
    _migrate(world, tmp_path, through="vehicleid")
    en = ddb.Table("cms-staging-storage-fleet-enrollment")
    assert "Item" in en.get_item(Key={"PK": f"FLEET#{NEW_FLEET}", "SK": f"VEHICLE#{N[Y1]}"})
    assert "Item" not in en.get_item(Key={"PK": f"FLEET#{NEW_FLEET}", "SK": f"VEHICLE#{Y1}"})
    assert "Item" not in en.get_item(Key={"PK": f"FLEET#{OLD_FLEET}", "SK": f"VEHICLE#{Y1}"})


def test_rerunning_every_phase_after_success_changes_nothing(world, tmp_path):
    ddb, client, iot = world
    _migrate(world, tmp_path)
    before, iot_writes = _snapshot(client), len(iot.writes())
    for ph in ("anchor", "verify"):
        assert _main(tmp_path, "--apply", "--phase", ph) == 0
    ctx = _ctx(world, tmp_path)
    cohort, _ = rv.load_map(ctx.map_path(dry=False))
    for fn in (rv.phase_vehicleid, rv.phase_events, rv.phase_subscriptions, rv.phase_campaigns,
               rv.phase_iot, rv.phase_anchor):
        assert fn(ctx, cohort)["status"] == "ok", fn.__name__
    assert _snapshot(client) == before
    assert len(iot.writes()) == iot_writes


# ── verify catches every surface (cycle-3 C-4) ────────────────────────────

def _corrupt(world, what):
    ddb, client, iot = world
    T = lambda s: ddb.Table(f"cms-staging-{s}")  # noqa: E731
    if what == "vehicles.vin":
        T("storage-vehicles").update_item(Key={"vehicleId": VID[C1]}, UpdateExpression="SET vin = :v",
                                          ExpressionAttributeValues={":v": C1})
    elif what == "vehicles.make":
        T("storage-vehicles").update_item(Key={"vehicleId": VID[D12]}, UpdateExpression="SET #m = :v",
                                          ExpressionAttributeNames={"#m": "make"},
                                          ExpressionAttributeValues={":v": DEMOMOTORS})
    elif what == "vehicles.model":
        T("storage-vehicles").update_item(Key={"vehicleId": N[Y2]}, UpdateExpression="SET #m = :v",
                                          ExpressionAttributeNames={"#m": "model"},
                                          ExpressionAttributeValues={":v": MODEL3})
    elif what == "vehicles.fleetId":
        T("storage-vehicles").update_item(Key={"vehicleId": N[Y2]}, UpdateExpression="SET fleetId = :v",
                                          ExpressionAttributeValues={":v": OLD_FLEET})
    elif what == "vehicles.src_row":
        T("storage-vehicles").put_item(Item={"vehicleId": Y2, "vin": N[Y2], "make": "Meridian"})
    elif what == "enrollment.missing":
        T("storage-fleet-enrollment").delete_item(Key={"PK": "FLEET#WPR-RENTAL", "SK": f"VEHICLE#{VID[C2]}"})
    elif what == "enrollment.old_fleet":
        en = T("storage-fleet-enrollment")
        en.delete_item(Key={"PK": f"FLEET#{NEW_FLEET}", "SK": f"VEHICLE#{N[Y2]}"})
        en.put_item(Item={"PK": f"FLEET#{OLD_FLEET}", "SK": f"VEHICLE#{N[Y2]}", "vehicleId": N[Y2],
                          "fleetId": OLD_FLEET})
    elif what == "enrollment.src":
        T("storage-fleet-enrollment").put_item(Item={"PK": f"FLEET#{NEW_FLEET}", "SK": f"VEHICLE#{Y1}",
                                                     "vehicleId": Y1, "fleetId": NEW_FLEET})
    elif what == "telemetry.vin":
        T("storage-telemetry").update_item(Key={"vehicleId": VID[D11], "timestamp": Decimal(1000)},
                                           UpdateExpression="SET vin = :v", ExpressionAttributeValues={":v": F1_VIN})
    elif what == "telemetry.lost_row":
        T("storage-telemetry").delete_item(Key={"vehicleId": VID[D11], "timestamp": Decimal(1001)})
    elif what == "safety.vin":
        T("storage-safety-events").update_item(Key={"eventId": "ev-1"}, UpdateExpression="SET vin = :v",
                                               ExpressionAttributeValues={":v": F1_VIN})
    elif what == "dtc.vin":
        T("storage-dtc-history").update_item(Key={"vehicleId": VID[D12], "timestamp": Decimal(5)},
                                             UpdateExpression="SET vin = :v", ExpressionAttributeValues={":v": F1_VIN})
    elif what == "subscription.scope":
        ddb.Table(SUBS).update_item(Key={"subscription_id": "sub-1"}, UpdateExpression="SET vehicle_scope = :s",
                                    ExpressionAttributeValues={":s": {N[C2], "MRDN0000000000001"}})
    elif what == "campaign.old":
        T("campaigns").put_item(Item={"campaignId": f"uds-dtc-{D11}-sim1", "targetArn": f"vehicle:{D11}"})
    elif what == "campaign.lost":
        T("campaigns").delete_item(Key={"campaignId": f"uds-dtc-{N[D11]}-sim1"})
    elif what == "cert.thing":
        T("storage-vehicle-certificates").update_item(Key={"vehicleId": VID[D11]},
                                                      UpdateExpression="SET thingName = :v",
                                                      ExpressionAttributeValues={":v": D11})
    elif what == "cert.policy":
        T("storage-vehicle-certificates").update_item(Key={"vehicleId": VID[D11]},
                                                      UpdateExpression="SET policyName = :v",
                                                      ExpressionAttributeValues={":v": "CMS-Vehicle-IoT-Policy"})
    elif what == "iot.old_thing":
        iot.things[D12] = {"attributes": {}}
        iot.attach[D12] = []
    elif what == "iot.new_attr":
        iot.things[N[D12]]["attributes"] = {}
    elif what == "w3.trip":
        T("storage-trips").put_item(Item={"tripId": "t-1", "vehicleId": Y2})
    elif what == "vin_index.dup":
        T("storage-vehicles").put_item(Item={"vehicleId": "VEH-OTHER", "vin": N[C2]})
    else:  # pragma: no cover
        raise AssertionError(what)


@pytest.mark.parametrize("what", [
    "vehicles.vin", "vehicles.make", "vehicles.model", "vehicles.fleetId", "vehicles.src_row",
    "enrollment.missing", "enrollment.old_fleet", "enrollment.src", "telemetry.vin",
    "telemetry.lost_row", "safety.vin", "dtc.vin",
    "subscription.scope", "campaign.old", "campaign.lost", "cert.thing", "cert.policy",
    "iot.old_thing", "iot.new_attr", "w3.trip", "vin_index.dup",
    # "warranty.vin" removed: storage-warranty-claims deleted 2026-10-14 (CMS 06218ab6).
])
def test_verify_fails_when_any_surface_is_left_stale(world, tmp_path, what):
    _migrate(world, tmp_path)
    assert _verify_problems(world, tmp_path)["status"] == "ok"
    _corrupt(world, what)
    assert _verify_problems(world, tmp_path)["status"] == "failed", what


def test_verify_cli_exits_nonzero_when_stale(world, tmp_path):
    _migrate(world, tmp_path)
    _corrupt(world, "safety.vin")
    assert _main(tmp_path, "--apply", "--phase", "verify") == 1


# ── phase details ─────────────────────────────────────────────────────────

def test_vehicleid_copy_failure_deletes_nothing(world, tmp_path, monkeypatch):
    ddb, client, _ = world
    assert _main(tmp_path, "--apply", "--phase", "baseline") == 0
    _rename(client, create_only=True)
    monkeypatch.setattr(rv, "_put_copy", lambda table, item, keys: "skipped")
    ctx = _ctx(world, tmp_path)
    cohort, _ = rv.load_map(ctx.map_path(dry=False))
    res = rv.phase_vehicleid(ctx, cohort)
    assert res["status"] == "failed"
    assert "Item" in ddb.Table("cms-staging-storage-vehicles").get_item(Key={"vehicleId": Y2})
    assert ddb.Table("cms-staging-storage-fleet-enrollment").get_item(
        Key={"PK": f"FLEET#{NEW_FLEET}", "SK": f"VEHICLE#{Y1}"}).get("Item")


@pytest.mark.parametrize("table", ["storage-vehicles", "storage-fleet-enrollment", "storage-telemetry"])
def test_vehicleid_copy_failure_on_any_table_deletes_nothing(world, tmp_path, monkeypatch, table):
    """Each copy is verified on its own before any source row is deleted."""
    ddb, client, _ = world
    ddb.Table("cms-staging-storage-telemetry").put_item(Item={"vehicleId": Y2, "timestamp": Decimal(7)})
    assert _main(tmp_path, "--apply", "--phase", "baseline") == 0
    _rename(client, create_only=True)
    real = rv._put_copy
    monkeypatch.setattr(rv, "_put_copy",
                        lambda t, item, keys: "skipped" if t.name == f"cms-staging-{table}" else real(t, item, keys))
    ctx = _ctx(world, tmp_path)
    cohort, _ = rv.load_map(ctx.map_path(dry=False))
    res = rv.phase_vehicleid(ctx, cohort)
    assert res["status"] == "failed"
    assert "Item" in ddb.Table("cms-staging-storage-vehicles").get_item(Key={"vehicleId": Y2})
    assert ddb.Table("cms-staging-storage-fleet-enrollment").get_item(
        Key={"PK": f"FLEET#{NEW_FLEET}", "SK": f"VEHICLE#{Y2}"}).get("Item")
    assert ddb.Table("cms-staging-storage-telemetry").get_item(
        Key={"vehicleId": Y2, "timestamp": Decimal(7)}).get("Item")


def test_hand_written_ok_record_does_not_open_the_gate(world, tmp_path):
    """A record without applied: true at the apply path (seen 2026-10-02) is not a pass."""
    assert _main(tmp_path, "--apply", "--phase", "baseline") == 0
    rec = tmp_path / "revin_phase_staging_baseline.json"
    doc = json.loads(rec.read_text())
    doc.pop("applied")
    rec.write_text(json.dumps(doc))
    _, client, _ = world
    _rename(client, create_only=True)
    assert _main(tmp_path, "--apply", "--phase", "vehicleid") == 2


W3_EXPECTED = ["storage-charging-sessions", "storage-commands", "storage-drivers",
               "storage-maintenance-alerts", "storage-safety-events", "storage-subscriptions",
               "storage-trips", "storage-vehicle-certificates"]
# storage-warranty-claims removed 2026-10-14 (CMS 06218ab6, FI stage C 6.7); table deleted.


def test_w3_table_list_is_pinned():
    """Pinned here, not derived from the module, so dropping a table fails a test.
    Mutant (Decision 5): add storage-warranty-claims back → this test fails.
    """
    assert sorted(rv.W3_TABLES) == W3_EXPECTED


@pytest.mark.parametrize("table", W3_EXPECTED)
def test_rows_under_a_5yj_id_in_any_unmoved_table_stop_the_baseline(world, tmp_path, table):
    ddb, client, _ = world
    attr = "assignedVehicleId" if table == "storage-drivers" else "vehicleId"
    keys = {"storage-safety-events": {"eventId": "x"},
            "storage-maintenance-alerts": {"alertId": "x"}, "storage-trips": {"tripId": "x"},
            "storage-commands": {"commandId": "x"},
            "storage-charging-sessions": {"sessionStartTime": "x"},
            "storage-vehicle-certificates": {}, "storage-subscriptions": {},
            "storage-drivers": {"driverId": "x"}}[table]
    ddb.Table(f"cms-staging-{table}").put_item(Item={**keys, attr: Y2})
    assert _main(tmp_path, "--apply", "--phase", "baseline") == 2


def test_vehicleid_rechecks_unmoved_tables_after_the_baseline(world, tmp_path):
    """A row written under a 5YJ id after the baseline still stops that vehicle's move."""
    ddb, client, _ = world
    assert _main(tmp_path, "--apply", "--phase", "baseline") == 0
    _rename(client, create_only=True)
    ddb.Table("cms-staging-storage-trips").put_item(Item={"tripId": "late", "vehicleId": Y2})
    ctx = _ctx(world, tmp_path)
    cohort, _ = rv.load_map(ctx.map_path(dry=False))
    res = rv.phase_vehicleid(ctx, cohort)
    assert res["status"] == "failed" and res["failed"] == [rv.vdig(Y2)]
    assert "Item" in ddb.Table("cms-staging-storage-vehicles").get_item(Key={"vehicleId": Y2})


def test_iot_phase_fails_on_a_thing_for_a_vehicle_without_one(world, tmp_path):
    _, _, iot = world
    iot.add_thing(C1)
    ctx = _ctx(world, tmp_path, apply=False)
    res = rv.phase_iot(ctx, [rv.make_entry(VID[C1], C1)])
    assert res["status"] == "failed" and res["failed"] == [rv.vdig(C1)]


def test_vehicleid_refuses_two_differing_rows(world, tmp_path):
    ddb, client, _ = world
    ddb.Table("cms-staging-storage-vehicles").put_item(Item={"vehicleId": N[Y2], "vin": Y2, "make": TESLA})
    ctx = _ctx(world, tmp_path)
    e = rv.make_entry(Y2, Y2)
    with pytest.raises(rv.Refused, match="differ"):
        rv.move_vehicleid(ctx, e)


def test_vehicleid_src_equals_dst_is_refused(world, tmp_path):
    ctx = _ctx(world, tmp_path)
    with pytest.raises(rv.Refused):
        rv.move_vehicleid(ctx, {**rv.make_entry(Y2, Y2), "dst": Y2})


def test_events_update_is_conditional_on_the_read_vin(world, tmp_path, monkeypatch):
    ddb, client, _ = world
    ctx = _ctx(world, tmp_path)
    e = rv.make_entry(VID[D11], D11)
    real = rv.rows_for

    def racing(ctx_, suffix, by, vid, attr="vehicleId", count_only=False):
        out = real(ctx_, suffix, by, vid, attr, count_only)
        if suffix == "storage-safety-events" and not count_only:
            ddb.Table("cms-staging-storage-safety-events").update_item(
                Key={"eventId": "ev-1"}, UpdateExpression="SET vin = :v",
                ExpressionAttributeValues={":v": "SOMETHING-ELSE"})
        return out

    monkeypatch.setattr(rv, "rows_for", racing)
    res = rv._per_vehicle(ctx, [e], rv.overwrite_event_vins)
    assert res["status"] == "failed"
    assert ddb.Table("cms-staging-storage-safety-events").get_item(Key={"eventId": "ev-1"})["Item"]["vin"] == "SOMETHING-ELSE"


def test_events_update_never_recreates_a_row_deleted_after_the_read(world, tmp_path, monkeypatch):
    ddb, client, _ = world
    ctx = _ctx(world, tmp_path)
    e = rv.make_entry(VID[D11], D11)
    real = rv.rows_for

    def racing(ctx_, suffix, by, vid, attr="vehicleId", count_only=False):
        out = real(ctx_, suffix, by, vid, attr, count_only)
        if suffix == "storage-safety-events" and not count_only:
            ddb.Table("cms-staging-storage-safety-events").delete_item(Key={"eventId": "ev-1"})
        return out

    monkeypatch.setattr(rv, "rows_for", racing)
    res = rv._per_vehicle(ctx, [e], rv.overwrite_event_vins)
    assert res["status"] == "failed"
    assert "Item" not in ddb.Table("cms-staging-storage-safety-events").get_item(Key={"eventId": "ev-1"})


def test_subscription_update_is_conditional_on_the_read_scope(world, tmp_path, monkeypatch):
    ddb, client, _ = world
    ctx = _ctx(world, tmp_path)
    real = rv.subscription_rows

    def racing(ctx_):
        rows = real(ctx_)
        ddb.Table(SUBS).update_item(Key={"subscription_id": "sub-1"}, UpdateExpression="SET vehicle_scope = :s",
                                    ExpressionAttributeValues={":s": {C1, "MRDN0000000000009"}})
        return rows

    monkeypatch.setattr(rv, "subscription_rows", racing)
    res = rv.phase_subscriptions(ctx, [rv.make_entry(VID[C1], C1), rv.make_entry(VID[C2], C2)])
    assert res["status"] == "failed" and res["failed"] == 1
    assert ddb.Table(SUBS).get_item(Key={"subscription_id": "sub-1"})["Item"]["vehicle_scope"] == {
        C1, "MRDN0000000000009"}


def test_campaign_old_row_kept_when_new_row_does_not_verify(world, tmp_path, monkeypatch):
    ddb, client, _ = world
    ctx = _ctx(world, tmp_path)
    monkeypatch.setattr(rv, "_put_copy", lambda t, item, keys: "skipped")
    res = rv.phase_campaigns(ctx, [rv.make_entry(VID[D11], D11)])
    assert res["status"] == "failed"
    assert ddb.Table("cms-staging-campaigns").get_item(Key={"campaignId": f"uds-dtc-{D11}-sim1"}).get("Item")


def test_subscription_with_old_vin_outside_scope_fails(world, tmp_path):
    ddb, client, _ = world
    ddb.Table(SUBS).put_item(Item={"subscription_id": "sub-2", "note": f"for {C1}"})
    ctx = _ctx(world, tmp_path)
    cohort = [rv.make_entry(VID[C1], C1)]
    assert rv.phase_subscriptions(ctx, cohort)["status"] == "failed"


def test_no_subscriptions_table_is_refused(world, tmp_path):
    ddb, client, _ = world
    client.delete_table(TableName=SUBS)
    ctx = _ctx(world, tmp_path)
    with pytest.raises(rv.Refused):
        rv.subscription_rows(ctx)


def test_campaign_with_vin_inside_nested_attribute_fails(world, tmp_path):
    ddb, client, _ = world
    ddb.Table("cms-staging-campaigns").put_item(Item={"campaignId": "c-nested",
                                                      "targets": [f"vehicle:{D12}"]})
    ctx = _ctx(world, tmp_path)
    res = rv.phase_campaigns(ctx, [rv.make_entry(VID[D12], D12)])
    assert res["status"] == "failed"
    assert ddb.Table("cms-staging-campaigns").get_item(Key={"campaignId": "c-nested"}).get("Item")


def test_anchor_refuses_unexpected_make(world, tmp_path):
    ddb, client, _ = world
    ddb.Table("cms-staging-storage-vehicles").update_item(
        Key={"vehicleId": VID[C1]}, UpdateExpression="SET #m = :v", ExpressionAttributeNames={"#m": "make"},
        ExpressionAttributeValues={":v": "Ford"})
    ctx = _ctx(world, tmp_path)
    with pytest.raises(rv.Refused, match="make"):
        rv.flip_anchor(ctx, rv.make_entry(VID[C1], C1))


@pytest.mark.parametrize("attr,value", [("make", DEMOMOTORS), ("vin", "MRDN0000009999999")])
def test_anchor_condition_failure_in_other_state_fails(world, tmp_path, monkeypatch, attr, value):
    """The anchor write is conditional on BOTH the read vin and the read make."""
    ddb, client, _ = world
    ctx = _ctx(world, tmp_path)
    e = rv.make_entry(VID[C1], C1)
    real = rv.get_vehicle
    calls = {"n": 0}

    def racing(ctx_, vid):
        row = real(ctx_, vid)
        calls["n"] += 1
        if calls["n"] == 1:  # change the row between read and conditional write
            ddb.Table("cms-staging-storage-vehicles").update_item(
                Key={"vehicleId": vid}, UpdateExpression="SET #m = :v",
                ExpressionAttributeNames={"#m": attr}, ExpressionAttributeValues={":v": value})
        return row

    monkeypatch.setattr(rv, "get_vehicle", racing)
    with pytest.raises(rv.Refused, match="condition"):
        rv.flip_anchor(ctx, e)
    assert real(ctx, VID[C1])[attr] == value, "the raced value is not overwritten"


def test_anchor_on_5yj_refuses_while_src_row_exists(world, tmp_path):
    ctx = _ctx(world, tmp_path)
    with pytest.raises(rv.Refused, match="vehicleid"):
        rv.flip_anchor(ctx, rv.make_entry(Y2, Y2))


def test_anchor_records_failed_not_ok_when_a_vehicle_is_skipped(world, tmp_path):
    """Cycle-3 W-1: a vehicle the anchor could not flip makes the phase fail, never 'ok'."""
    _, client, _ = world
    _rename(client, create_only=True)
    ctx = _ctx(world, tmp_path)
    entries = [rv.make_entry(VID[C1], C1), rv.make_entry(Y2, Y2)]  # Y2's src row still exists
    res = rv.phase_anchor(ctx, entries)
    assert res["status"] == "failed"
    assert res["failed"] == [rv.vdig(Y2)]


def test_anchor_refused_when_new_fleet_row_missing(world, tmp_path):
    ctx = _ctx(world, tmp_path)
    assert rv.phase_anchor(ctx, [rv.make_entry(VID[C1], C1), rv.make_entry(Y2, Y2)])["status"] == "refused"


# ── cohort and map ────────────────────────────────────────────────────────

def test_live_cohort_derives_src_and_dst(world, tmp_path):
    ctx = _ctx(world, tmp_path, apply=False)
    cohort = {e["old_vin"]: e for e in rv.live_cohort(ctx)}
    assert cohort[Y1]["src"] == Y1 and cohort[Y1]["dst"] == N[Y1]
    assert cohort[Y2]["src"] == Y2 and cohort[Y2]["dst"] == N[Y2]
    assert cohort[D11]["src"] == cohort[D11]["dst"] == VID[D11]


def test_cohort_count_mismatch_is_refused(world, tmp_path, monkeypatch):
    monkeypatch.setattr(rv, "EXPECTED_COUNTS", {"csp": 79, "dem": 8, "5yj": 6})
    assert _main(tmp_path, "--phase", "baseline") == 2


def test_5yj_keyed_by_unexpected_id_is_refused(world, tmp_path):
    ddb, client, _ = world
    ddb.Table("cms-staging-storage-vehicles").put_item(Item={"vehicleId": "VEH-X", "vin": f"{Y5}000003"})
    with pytest.raises(rv.Refused):
        rv.live_cohort(_ctx(world, tmp_path, apply=False))


def test_new_vin_collision_is_refused(world, tmp_path):
    ddb, client, _ = world
    ddb.Table("cms-staging-storage-vehicles").put_item(Item={"vehicleId": "VEH-X", "vin": N[C2]})
    assert _main(tmp_path, "--apply", "--phase", "baseline") == 2


@pytest.mark.parametrize("bad", ["vehicleId\toldVin\tnewVin\n", f"{VID[C1]}\t{C1}\tMRDN0000009999999\n",
                                 f"{VID[C1]}\t{C1}\n"])
def test_load_map_rejects_malformed_lines(tmp_path, bad):
    p = tmp_path / "m.tsv"
    p.write_text(bad)
    with pytest.raises(rv.Refused):
        rv.load_map(str(p))


def test_map_matches_the_cvx_and_dms_reader_contract(tmp_path):
    """vehicleId<TAB>oldVin<TAB>newVin, no header; parsed by the CVX/DMS readers if present."""
    cohort = [rv.make_entry(VID[C1], C1), rv.make_entry(Y2, Y2)]
    p = tmp_path / "m.tsv"
    p.write_text(rv.map_text(cohort))
    parsed = [tuple(l.split("\t")) for l in p.read_text().splitlines()]
    assert parsed == [(VID[C1], C1, N[C1]), (Y2, Y2, N[Y2])]
    # The merged repo first (after task 3.0), else the authoring worktree.
    for repos, mod, rel in (
            (("guidance-for-agentic-vehicle-experience-on-aws", "cvx-wt-revin-mrdn"),
             "scrub_avx_findings_vin", "scripts"),
            (("guidance-for-dealer-management-system-on-aws", "dms-wt-revin-mrdn"),
             "scrub_repair_orders_vehicle_vin", "deployment/scripts")):
        found = [os.path.expanduser(f"~/{r}/{rel}") for r in repos
                 if os.path.exists(os.path.expanduser(f"~/{r}/{rel}/{mod}.py"))]
        if not found:
            pytest.skip(f"{mod}.py not found in {repos}; the reader contract was not checked")
        path = found[0]
        sys.path.insert(0, path)
        try:
            reader = __import__(mod)
            rows = reader.load_tsv(str(p))
        finally:
            sys.path.remove(path)
            sys.modules.pop(mod, None)
        flat = [tuple(r) if isinstance(r, tuple) else (r.vehicle_id, r.old_vin, r.new_vin) for r in rows]
        assert flat == [(VID[C1], C1, N[C1]), (Y2, Y2, N[Y2])], path


def test_apply_needs_the_account_id(world, tmp_path):
    """Security S2: --apply without --account-id is refused before any AWS call or file."""
    assert _main(tmp_path, "--apply", "--phase", "baseline", account=None) == 2
    assert not [n for n in os.listdir(tmp_path) if n.startswith(("revin_", "staging_vin_remap"))]


@pytest.mark.parametrize("args", [("--apply", "--phase", "baseline"), ()])
def test_a_different_account_is_refused(world, tmp_path, args):
    """Security S2: credentials for another account stop the run, apply or dry."""
    state = tmp_path / "not-yet"
    assert _main(state, *args, "--account-id", "9" * 12) == 2
    assert not state.exists(), "wrong credentials must leave nothing on disk, not even the state dir"


def test_state_files_are_private(world, tmp_path):
    """Security S3/S4: the state dir is 0700 even if it existed wider; files are 0600."""
    state = tmp_path / "state"
    state.mkdir(mode=0o755)
    os.chmod(state, 0o755)
    assert _main(state, "--apply", "--phase", "baseline") == 0
    stale = state / "revin_dryrun_staging_baseline.json"   # left by an earlier dry run, wider
    stale.write_text("{}")
    os.chmod(stale, 0o644)
    assert _main(state) == 0   # a dry run too (rewrites the stale file)
    assert (os.stat(state).st_mode & 0o777) == 0o700
    names = os.listdir(state)
    assert any(n.startswith("revin_prebaseline_") for n in names)
    assert any(n.startswith("revin_phase_") for n in names)
    assert any(n.startswith("revin_dryrun_") for n in names)
    wide = {n: oct(os.stat(state / n).st_mode & 0o777) for n in names
            if os.stat(state / n).st_mode & 0o077}
    assert not wide, wide


def test_plan_only_needs_no_aws(capsys):
    assert rv.main(["--plan-only"]) == 0
    readonly_guard._uninstall_process_guard_for_tests()
    out = capsys.readouterr().out
    assert "MRDN" in out


def test_event_table_plans_are_pinned_to_the_live_schemas():
    """describe-table, staging, 2026-10-02; pinned here so a wrong key or index fails.
    storage-warranty-claims removed 2026-10-14 (CMS 06218ab6, FI stage C 6.7); table deleted.
    Mutant (Decision 5): add storage-warranty-claims back → this test fails.
    """
    assert rv.EVENT_TABLES == {
        "storage-telemetry":       {"keys": ["vehicleId", "timestamp"], "by": "pk"},
        "storage-service-history": {"keys": ["vehicleId", "serviceDate"], "by": "pk"},
        "storage-dtc-history":     {"keys": ["vehicleId", "timestamp"], "by": "pk"},
        "storage-safety-events":   {"keys": ["eventId"], "by": "gsi"},
    }
    assert rv.PK_MOVED_TABLES == ("storage-telemetry", "storage-dtc-history", "storage-service-history")


def test_check_schemas_refuses_a_table_whose_key_differs(world, tmp_path, monkeypatch):
    ctx = _ctx(world, tmp_path)
    rv.check_schemas(ctx)
    monkeypatch.setitem(rv.EXPECTED_KEYS, "storage-safety-events", ["vehicleId", "timestamp"])
    with pytest.raises(rv.Refused, match="key schema"):
        rv.check_schemas(ctx)



# ── review cycle 1 (fresh session): C-1, C-2, W-2 and suggestions ─────────

def _proxy_table(ctx, suffix, **methods):
    """Wrap ctx's cached Table for ``suffix`` so named methods run a hook first."""
    real = ctx.t(suffix)

    class P:
        name = real.name

        def __getattr__(self, n):
            return getattr(real, n)

    p = P()
    for n, hook in methods.items():
        def call(*a, _n=n, _hook=hook, **kw):
            _hook(**kw)
            return getattr(real, _n)(*a, **kw)
        setattr(p, n, call)
    ctx._tables[suffix] = p
    return real


STRAY_ROWS = {
    "storage-telemetry": {"timestamp": Decimal(9999)},
    "storage-dtc-history": {"timestamp": Decimal(9999)},
    "storage-service-history": {"serviceDate": "2099-01-01"},
    "storage-safety-events": {"eventId": "stray"},
    # storage-warranty-claims removed 2026-10-14 (CMS 06218ab6, FI stage C 6.7)
    "storage-maintenance-alerts": {"alertId": "stray"},
    "storage-trips": {"tripId": "stray"},
    "storage-commands": {"commandId": "stray"},
    "storage-charging-sessions": {"sessionStartTime": "2099"},
    "storage-vehicle-certificates": {},
    "storage-subscriptions": {},          # the unsuffixed, vehicleId-keyed table
}


@pytest.mark.parametrize("table", sorted(STRAY_ROWS))
def test_verify_sees_rows_keyed_under_the_new_vin_as_vehicleid(world, tmp_path, table):
    """C-1: FW telemetry's fallback keys rows under vehicleId = VIN, and the processors downstream
    of it (geofence, maintenance) write under the same id; verify must see them in every
    vehicleId-keyed table, whatever its access path (PK, GSI, scan)."""
    ddb, _, _ = world
    _migrate(world, tmp_path)
    ddb.Table(f"cms-staging-{table}").put_item(Item={**STRAY_ROWS[table], "vehicleId": N[D11], "vin": N[D11]})
    res = _verify_problems(world, tmp_path)
    assert res["status"] == "failed"
    assert any("vehicleId = new VIN" in p and table in p for p in res["problems"][rv.vdig(D11)])


def test_events_can_repair_after_anchor(world, tmp_path):
    """W-2: a live writer stamps the old VIN after events; events re-runs as a recorded repair."""
    ddb, _, _ = world
    _migrate(world, tmp_path)
    ddb.Table("cms-staging-storage-telemetry").put_item(
        Item={"vehicleId": VID[D11], "timestamp": Decimal(8888), "vin": D11})
    assert _main(tmp_path, "--apply", "--phase", "verify") == 1
    assert _main(tmp_path, "--apply", "--phase", "events") == 0
    rec = json.loads((tmp_path / "revin_phase_staging_events.json").read_text())
    assert "anchor" in rec["repair_after"]
    assert _main(tmp_path, "--apply", "--phase", "verify") == 0


def test_campaigns_deletes_a_sync_stub_recreated_under_the_old_id(world, tmp_path):
    """W-2: CampaignSyncProcessor's unconditional update recreates a stub; campaigns removes it."""
    ddb, _, _ = world
    _migrate(world, tmp_path)
    ddb.Table("cms-staging-campaigns").put_item(Item={
        "campaignId": f"uds-dtc-{D11}-sim1", "lastSyncedAt": "x", "syncStatus": "SYNCED"})
    assert _main(tmp_path, "--apply", "--phase", "verify") == 1
    assert _main(tmp_path, "--apply", "--phase", "campaigns") == 0
    assert "Item" not in ddb.Table("cms-staging-campaigns").get_item(Key={"campaignId": f"uds-dtc-{D11}-sim1"})
    assert _main(tmp_path, "--apply", "--phase", "verify") == 0


def test_campaigns_refuses_a_stub_with_no_renamed_row(world, tmp_path):
    ddb, _, _ = world
    ddb.Table("cms-staging-campaigns").put_item(Item={"campaignId": f"uds-dtc-{D12}-x", "syncStatus": "S"})
    res = rv.phase_campaigns(_ctx(world, tmp_path), [rv.make_entry(VID[D12], D12)])
    assert res["status"] == "failed"
    assert ddb.Table("cms-staging-campaigns").get_item(Key={"campaignId": f"uds-dtc-{D12}-x"}).get("Item")


@pytest.mark.parametrize("phase", ["vehicleid", "iot", "anchor"])
def test_non_repair_phases_still_refuse_after_a_later_phase(world, tmp_path, phase):
    _migrate(world, tmp_path)
    assert _main(tmp_path, "--apply", "--phase", phase) == (0 if phase == "anchor" else 2)


def test_gate_refuses_after_a_failed_earlier_record(world, tmp_path):
    """C-2/O09: an applied but failed earlier phase keeps the gate closed."""
    _, client, _ = world
    assert _main(tmp_path, "--apply", "--phase", "baseline") == 0
    _rename(client, create_only=True)
    rec = tmp_path / "revin_phase_staging_baseline.json"
    doc = json.loads(rec.read_text())
    doc["status"] = "failed"
    rec.write_text(json.dumps(doc))
    assert _main(tmp_path, "--apply", "--phase", "vehicleid") == 2


def test_iot_phase_fails_when_a_remint_fails(world, tmp_path):
    """C-2/O35: one failed re-mint makes the phase fail (real remint_vehicle, FakeIoT)."""
    _, _, iot = world
    iot.fail["create_keys_and_certificate"] = (1, "ThrottlingException")
    ctx = _ctx(world, tmp_path)
    res = rv.phase_iot(ctx, [rv.make_entry(VID[D11], D11), rv.make_entry(VID[D12], D12)])
    assert res["status"] == "failed" and len(res["failed"]) == 1


def test_put_copy_never_overwrites_and_never_accepts_a_different_row(world, tmp_path):
    """C-2/O16, O17."""
    ddb, _, _ = world
    t = ddb.Table("cms-staging-storage-vehicles")
    t.put_item(Item={"vehicleId": "DEST", "vin": "A", "x": "keep"})
    with pytest.raises(rv.Refused, match="different content"):
        rv._put_copy(t, {"vehicleId": "DEST", "vin": "A", "x": "other"}, ["vehicleId"])
    assert t.get_item(Key={"vehicleId": "DEST"})["Item"]["x"] == "keep"
    assert rv._put_copy(t, {"vehicleId": "DEST", "vin": "A", "x": "keep"}, ["vehicleId"]) == "already copied"


@pytest.mark.parametrize("table,mutate", [
    ("storage-vehicles", lambda ddb: ddb.Table("cms-staging-storage-vehicles").update_item(
        Key={"vehicleId": Y2}, UpdateExpression="SET vin = :v", ExpressionAttributeValues={":v": "CHANGED"})),
    ("storage-fleet-enrollment", lambda ddb: ddb.Table("cms-staging-storage-fleet-enrollment").update_item(
        Key={"PK": f"FLEET#{NEW_FLEET}", "SK": f"VEHICLE#{Y2}"}, UpdateExpression="SET vehicleId = :v",
        ExpressionAttributeValues={":v": "SOMEONE"})),
])
def test_vehicleid_source_delete_is_conditional_on_the_row_read(world, tmp_path, table, mutate):
    """C-2/O23, O24: a source row changed after the copy is not deleted."""
    ddb, client, _ = world
    assert _main(tmp_path, "--apply", "--phase", "baseline") == 0
    _rename(client, create_only=True)
    ctx = _ctx(world, tmp_path)
    fired = {"n": 0}

    def hook(**kw):
        if not fired["n"]:
            fired["n"] = 1
            mutate(ddb)

    _proxy_table(ctx, table, delete_item=hook)
    res = rv.phase_vehicleid(ctx, [rv.make_entry(Y2, Y2)])
    assert res["status"] == "failed"
    key = {"vehicleId": Y2} if table == "storage-vehicles" else {"PK": f"FLEET#{NEW_FLEET}", "SK": f"VEHICLE#{Y2}"}
    assert ddb.Table(f"cms-staging-{table}").get_item(Key=key).get("Item"), "changed source row kept"


def test_verify_counts_legacy_rows_outside_the_cohort(world, tmp_path):
    """C-2/O37: the global check is the only one that sees rows outside the cohort keys."""
    ddb, _, _ = world
    _migrate(world, tmp_path)
    ddb.Table("cms-staging-storage-safety-events").put_item(
        Item={"eventId": "stray", "vehicleId": "VEH-NOT-IN-COHORT", "vin": C1})
    res = _verify_problems(world, tmp_path)
    assert res["status"] == "failed" and res["global_legacy_counts"]["storage-safety-events"] == 1
    assert rv.vdig(C1) not in res["problems"]


def test_verify_fails_while_the_old_certificate_exists(world, tmp_path):
    """C-2/O42."""
    ddb, _, iot = world
    _migrate(world, tmp_path)
    rec = ddb.Table("cms-staging-storage-vehicle-certificates").get_item(
        Key={"vehicleId": VID[D11]})["Item"]["oldCertificateArn"]
    iot.certs[rec] = {"id": rec.split(":cert/")[1], "status": "INACTIVE"}
    res = _verify_problems(world, tmp_path)
    assert "old certificate still exists" in res["problems"][rv.vdig(D11)]


def test_verify_fails_on_pending_attributes(world, tmp_path):
    """C-2/O44."""
    ddb, _, _ = world
    _migrate(world, tmp_path)
    ddb.Table("cms-staging-storage-vehicle-certificates").update_item(
        Key={"vehicleId": VID[D11]}, UpdateExpression="SET pendingCertificateId = :p",
        ExpressionAttributeValues={":p": "x"})
    res = _verify_problems(world, tmp_path)
    assert "certificate row still has pending attributes" in res["problems"][rv.vdig(D11)]


def test_moved_row_with_old_id_in_another_attribute_is_refused():
    """C-2/O21."""
    e = rv.make_entry(Y2, Y2)
    with pytest.raises(rv.Refused, match="old vehicleId"):
        rv._moved({"vehicleId": Y2, "vin": Y2, "note": f"was {Y2}"}, e)


def test_events_refuse_rows_left_under_the_5yj_source_id(world, tmp_path):
    """C-2/O27."""
    ddb, _, _ = world
    ddb.Table("cms-staging-storage-telemetry").put_item(Item={"vehicleId": Y2, "timestamp": Decimal(1), "vin": Y2})
    ctx = _ctx(world, tmp_path)
    with pytest.raises(rv.Refused, match="still under the old vehicleId"):
        rv.overwrite_event_vins(ctx, rv.make_entry(Y2, Y2))


def test_subscription_with_old_vin_in_scope_and_another_attribute_fails(world, tmp_path):
    """C-2/O29."""
    ddb, _, _ = world
    ddb.Table(SUBS).put_item(Item={"subscription_id": "sub-3", "vehicle_scope": {C1}, "label": f"for {C1}"})
    res = rv.phase_subscriptions(_ctx(world, tmp_path), [rv.make_entry(VID[C1], C1)])
    assert res["status"] == "failed"
    assert ddb.Table(SUBS).get_item(Key={"subscription_id": "sub-3"})["Item"]["vehicle_scope"] == {C1}


def test_campaign_naming_two_cohort_vins_fails(world, tmp_path):
    """C-2/O31."""
    ddb, _, _ = world
    ddb.Table("cms-staging-campaigns").put_item(Item={"campaignId": f"pair-{D11}-{D12}"})
    res = rv.phase_campaigns(_ctx(world, tmp_path), [rv.make_entry(VID[D11], D11), rv.make_entry(VID[D12], D12)])
    assert res["status"] == "failed"
    assert any("more than one" in p for p in res["problems"])


def test_campaign_nested_vin_reports_why(world, tmp_path):
    """S8/O32: the failure must be the nested-attribute refusal, not a ValidationException."""
    ddb, _, _ = world
    ddb.Table("cms-staging-campaigns").put_item(Item={"campaignId": "c-nested", "targets": [f"vehicle:{D12}"]})
    res = rv.phase_campaigns(_ctx(world, tmp_path), [rv.make_entry(VID[D12], D12)])
    assert any("non-string attribute" in p for p in res["problems"])


def test_apply_baseline_refuses_live_vehicles_missing_from_the_map(world, tmp_path):
    """C-2/O51."""
    ddb, _, _ = world
    assert _main(tmp_path, "--apply", "--phase", "baseline") == 0
    ddb.Table("cms-staging-storage-vehicles").put_item(Item={"vehicleId": "VEH-LATE", "vin": f"{CSP}0000000000077",
                                                            "make": "Meridian"})
    assert _main(tmp_path, "--apply", "--phase", "baseline") == 2


def test_prebaseline_for_another_map_is_refused(world, tmp_path):
    """C-2/O52, O53."""
    assert _main(tmp_path, "--apply", "--phase", "baseline") == 0
    p = tmp_path / "revin_prebaseline_cms_campaigns.json"
    doc = json.loads(p.read_text())
    doc["map_sha256"] = "0" * 64
    p.write_text(json.dumps(doc))
    assert _main(tmp_path, "--apply", "--phase", "baseline") == 2
    ctx = _ctx(world, tmp_path)
    _, h = rv.load_map(ctx.map_path(dry=False))
    with pytest.raises(rv.Refused, match="does not belong"):
        rv.read_baseline(ctx, h)


def test_anchor_already_flipped_row_missing_other_targets_fails(world, tmp_path):
    """C-2/O56."""
    ddb, _, _ = world
    ddb.Table("cms-staging-storage-vehicles").update_item(
        Key={"vehicleId": VID[D12]}, UpdateExpression="SET vin = :v", ExpressionAttributeValues={":v": N[D12]})
    with pytest.raises(rv.Refused, match="not the other target attributes"):
        rv.flip_anchor(_ctx(world, tmp_path), rv.make_entry(VID[D12], D12))


def test_check_schemas_refuses_a_missing_vehicleid_index(world, tmp_path):
    """C-2/O60."""
    _, client, _ = world
    client.delete_table(TableName="cms-staging-storage-trips")
    client.create_table(TableName="cms-staging-storage-trips", BillingMode="PAY_PER_REQUEST",
                        KeySchema=[{"AttributeName": "tripId", "KeyType": "HASH"}],
                        AttributeDefinitions=[{"AttributeName": "tripId", "AttributeType": "S"}])
    with pytest.raises(rv.Refused, match="missing index"):
        rv.check_schemas(_ctx(world, tmp_path))


def test_vehicleid_refused_while_enrollment_rows_remain_under_the_old_fleet(world, tmp_path):
    """S1: rename --create-only must have moved the enrollment rows first."""
    ddb, _, _ = world
    assert _main(tmp_path, "--apply", "--phase", "baseline") == 0
    ddb.Table("cms-staging-storage-fleets").put_item(Item={"fleetId": NEW_FLEET, "name": "x"})
    assert _main(tmp_path, "--apply", "--phase", "vehicleid") == 2
    assert "Item" in ddb.Table("cms-staging-storage-vehicles").get_item(Key={"vehicleId": Y2})


def test_enrollment_rows_ignore_a_stale_index_entry(world, tmp_path):
    """S1: a GSI entry whose base row no longer names the vehicle is not returned."""
    ddb, _, _ = world
    ctx = _ctx(world, tmp_path)
    real_query = ctx.t("storage-fleet-enrollment").query

    def stale(**kw):
        r = real_query(**kw)
        if kw.get("IndexName") == "vehicleId-index":
            r = {**r, "Items": r["Items"] + [{"PK": "FLEET#GONE", "SK": f"VEHICLE#{Y2}", "vehicleId": Y2}]}
        return r

    _proxy_table(ctx, "storage-fleet-enrollment")
    ctx._tables["storage-fleet-enrollment"].query = stale
    rows = rv.enrollment_rows(ctx, Y2)
    assert [r["PK"] for r in rows] == [f"FLEET#{OLD_FLEET}"]


def test_baseline_refuses_a_connected_5yj_vehicle(world, tmp_path):
    """S2: the copy would fire the CS availability listener under the old VIN."""
    ddb, _, _ = world
    ddb.Table("cms-staging-storage-vehicles").update_item(
        Key={"vehicleId": Y2}, UpdateExpression="SET connectionStatus = :c", ExpressionAttributeValues={":c": "connected"})
    assert _main(tmp_path, "--apply", "--phase", "baseline") == 2


def test_verify_checks_the_availability_table(world, tmp_path):
    ddb, _, _ = world
    _migrate(world, tmp_path)
    ddb.Table(f"cms-staging-storage-vehicle-availability-{REGION}-{ACCOUNT}").put_item(Item={"vin": Y2})
    res = _verify_problems(world, tmp_path)
    assert res["global_legacy_counts"]["vehicle-availability"] == 1
    assert res["availability_legacy_vin_digests"] == [rv.vdig(Y2)]   # task 3.16 names it by digest

def test_verify_tolerates_an_extra_campaign_for_the_new_vin(world, tmp_path):
    """S3: per-run DTC campaigns accumulate; an extra one under the new VIN is not a failure."""
    ddb, _, _ = world
    _migrate(world, tmp_path)
    ddb.Table("cms-staging-campaigns").put_item(Item={"campaignId": f"uds-dtc-{N[D11]}-sim2",
                                                      "targetArn": f"vehicle:{N[D11]}"})
    assert _verify_problems(world, tmp_path)["status"] == "ok"


def test_verify_records_a_per_vehicle_error_instead_of_crashing(world, tmp_path):
    """S4."""
    ddb, _, _ = world
    _migrate(world, tmp_path)
    ddb.Table("cms-staging-storage-vehicle-certificates").update_item(
        Key={"vehicleId": VID[D11]}, UpdateExpression="SET oldCertificateArn = :a",
        ExpressionAttributeValues={":a": "not-an-arn"})
    res = _verify_problems(world, tmp_path)
    assert res["status"] == "failed"
    assert any("could not finish" in p for p in res["problems"][rv.vdig(D11)])


def test_verify_fails_when_a_certificate_row_appears(world, tmp_path):
    """S5: certificate pre-baselines are compared."""
    ddb, _, _ = world
    _migrate(world, tmp_path)
    ddb.Table("cms-staging-storage-vehicle-certificates").put_item(Item={"vehicleId": VID[C1], "thingName": "x"})
    assert "certificate row appeared" in _verify_problems(world, tmp_path)["problems"][rv.vdig(C1)]


def test_default_state_dir_is_not_tmp():
    assert not rv.DEFAULT_STATE_DIR.startswith(("/tmp", "/private/tmp"))
    assert rv.build_parser().parse_args([]).state_dir == rv.DEFAULT_STATE_DIR


# ── review cycle 2 (fresh session): W-1 test gaps and suggestions ─────────

OUTSIDE_ROWS = {
    "storage-telemetry": {"vehicleId": "VEH-OTHER", "timestamp": Decimal(1)},
    "storage-dtc-history": {"vehicleId": "VEH-OTHER", "timestamp": Decimal(1)},
    "storage-service-history": {"vehicleId": "VEH-OTHER", "serviceDate": "2020-01-01"},
    "storage-safety-events": {"eventId": "x", "vehicleId": "VEH-OTHER"},
    # storage-warranty-claims removed 2026-10-14 (CMS 06218ab6, FI stage C 6.7)
    "storage-vehicle-certificates": {"vehicleId": "VEH-OTHER"},
}


@pytest.mark.parametrize("table", sorted(OUTSIDE_ROWS))
def test_baseline_refuses_legacy_rows_outside_the_cohort_in_each_table(world, tmp_path, table):
    """W-1/S6: every table the outside-cohort check covers, telemetry with the full scan on."""
    ddb, _, _ = world
    ddb.Table(f"cms-staging-{table}").put_item(Item={**OUTSIDE_ROWS[table], "vin": C2})
    assert _main(tmp_path, "--apply", "--phase", "baseline", telemetry_scan=True) == 2
    assert not (tmp_path / "revin_phase_staging_baseline.json").exists() or json.loads(
        (tmp_path / "revin_phase_staging_baseline.json").read_text())["status"] != "ok"


def test_baseline_refuses_legacy_rows_outside_cohort_skip_telemetry(world, tmp_path):
    """W3 (review cycle 1): outside-cohort check runs with --skip-global-telemetry-scan
    (_main's default) and still catches a stale row in a non-telemetry table.
    Mutant: ``if not ctx.global_telemetry_scan: continue`` skips all tables → test fails.
    """
    ddb, _, _ = world
    ddb.Table("cms-staging-storage-safety-events").put_item(
        Item={**OUTSIDE_ROWS["storage-safety-events"], "vin": C2}
    )
    # telemetry_scan=False is _main's default (passes --skip-global-telemetry-scan)
    assert _main(tmp_path, "--apply", "--phase", "baseline") == 2
    assert not (tmp_path / "revin_phase_staging_baseline.json").exists() or json.loads(
        (tmp_path / "revin_phase_staging_baseline.json").read_text())["status"] != "ok"


@pytest.mark.parametrize("table,row", [
    ("campaigns", {"campaignId": "other-x", "targetArn": f"vehicle:{CSP}0000000000099"}),
    (SUBS, {"subscription_id": "sub-9", "vehicle_scope": {f"{CSP}0000000000099"}}),
    (f"cms-staging-storage-vehicle-availability-{REGION}-{ACCOUNT}", {"vin": f"{CSP}0000000000099"}),
    # cycle 3 S1: a row that names a cohort VIN AND an unrelated legacy VIN; the phases rewrite
    # only the cohort one, so verify could never pass.
    ("campaigns", {"campaignId": f"uds-dtc-{C1}-mixed", "targetArn": f"vehicle:{CSP}0000000000099"}),
    (SUBS, {"subscription_id": "sub-9", "vehicle_scope": {C1, f"{CSP}0000000000099"}}),
    # no phase rewrites the availability table, so a cohort VIN there is refused too
    (f"cms-staging-storage-vehicle-availability-{REGION}-{ACCOUNT}", {"vin": C1}),
])
def test_baseline_refuses_legacy_vins_no_phase_rewrites(world, tmp_path, table, row):
    """S4: a legacy VIN no phase rewrites, in campaigns, subscriptions or availability."""
    ddb, _, _ = world
    ddb.Table(table if table.startswith("cms-") else f"cms-staging-{table}").put_item(Item=row)
    assert _main(tmp_path, "--apply", "--phase", "baseline") == 2


@pytest.mark.parametrize("fields,refused", [
    ({"connectionStatus": "connected"}, True),
    ({"status": "Connected"}, True),                                   # status only: fallback
    ({"connectionStatus": "disconnected", "status": "Connected"}, False),  # precedence
    ({"connectionStatus": " ", "status": "Connected"}, True),            # blank is absent
    ({"connectionStatus": " connected "}, True),                        # padded
    ({"connectionStatus": "disconnected", "status": "active"}, False),
    ({"connectionStatus": True, "status": "Connected"}, True),          # non-string is absent
    ({"connectionStatus": Decimal(1), "status": "Connected"}, True),
])
def test_baseline_connected_rule_matches_the_availability_listener(world, tmp_path, fields, refused):
    """W-1/S2: the listener's rule (connectionStatus, else status; blank absent; strip, casefold)."""
    ddb, _, _ = world
    t = ddb.Table("cms-staging-storage-vehicles")
    row = t.get_item(Key={"vehicleId": Y2})["Item"]
    for k in ("connectionStatus", "status"):
        row.pop(k, None)
    t.put_item(Item={**row, **fields})
    assert (_main(tmp_path, "--apply", "--phase", "baseline") == 2) is refused


def test_connected_matches_the_listener_function():
    import importlib.util

    path = os.path.abspath(os.path.join(_HERE, "..", "..", "..", "services", "connectors",
                                        "subscriptions", "availability_listener", "handler.py"))
    spec = importlib.util.spec_from_file_location("cs_availability_listener_under_test", path)
    listener = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(listener)  # the CS availability listener itself
    except Exception as exc:  # pragma: no cover - environment without the service deps
        pytest.skip(f"availability listener not importable: {exc}")
    shapes = [{"connectionStatus": "connected"}, {"status": "Connected"}, {"connectionStatus": " "},
              {"connectionStatus": " ", "status": "Connected"}, {"connectionStatus": " connected "},
              {"connectionStatus": "disconnected", "status": "Connected"}, {"status": "ACTIVE"}, {},
              {"connectionStatus": True, "status": "Connected"},
              {"connectionStatus": Decimal(1), "status": "Connected"}]

    def ddb_json(v):
        if isinstance(v, bool):
            return {"BOOL": v}
        if isinstance(v, Decimal):
            return {"N": str(v)}
        return {"S": v}

    for s in shapes:
        # The listener reads stream images (DynamoDB JSON); the script reads
        # resource-layer items (plain values). Same row, two encodings.
        image = {k: ddb_json(v) for k, v in s.items()}
        assert rv.connected(s) is listener._is_connected(listener._connectivity(image)), s


def test_vehicleid_rechecks_connectivity_at_move_time(world, tmp_path):
    """S2: a 5YJ vehicle that connects between baseline and vehicleid is not copied."""
    ddb, client, _ = world
    assert _main(tmp_path, "--apply", "--phase", "baseline") == 0
    _rename(client, create_only=True)
    ddb.Table("cms-staging-storage-vehicles").update_item(
        Key={"vehicleId": Y2}, UpdateExpression="SET connectionStatus = :c", ExpressionAttributeValues={":c": "connected"})
    ctx = _ctx(world, tmp_path)
    res = rv.phase_vehicleid(ctx, [rv.make_entry(Y2, Y2)])
    assert res["status"] == "failed"
    assert "Item" not in ddb.Table("cms-staging-storage-vehicles").get_item(Key={"vehicleId": N[Y2]})


def test_vehicleid_moves_an_enrollment_row_the_index_does_not_list_yet(world, tmp_path):
    """S1: rename just wrote FLEET#new/VEHICLE#src; a lagging index must not leave it behind."""
    ddb, client, _ = world
    assert _main(tmp_path, "--apply", "--phase", "baseline") == 0
    _rename(client, create_only=True)
    ctx = _ctx(world, tmp_path)
    real_query = ctx.t("storage-fleet-enrollment").query
    reads = []
    _proxy_table(ctx, "storage-fleet-enrollment", get_item=lambda **kw: reads.append(kw))
    ctx._tables["storage-fleet-enrollment"].query = lambda **kw: (
        {"Items": [], "Count": 0} if kw.get("IndexName") == "vehicleId-index" else real_query(**kw))
    res = rv.phase_vehicleid(ctx, [rv.make_entry(Y2, Y2)])
    assert res["status"] == "ok", res
    # moto has no index lag or eventual consistency, so pin the read mode itself: the by-key
    # read of the row rename just wrote must be strongly consistent.
    new_key = {"PK": f"FLEET#{NEW_FLEET}", "SK": f"VEHICLE#{Y2}"}
    assert any(r.get("Key") == new_key for r in reads), reads
    assert all(r.get("ConsistentRead") is True for r in reads if r.get("Key") == new_key), reads
    en = ddb.Table("cms-staging-storage-fleet-enrollment")
    assert "Item" in en.get_item(Key={"PK": f"FLEET#{NEW_FLEET}", "SK": f"VEHICLE#{N[Y2]}"})
    assert "Item" not in en.get_item(Key={"PK": f"FLEET#{NEW_FLEET}", "SK": f"VEHICLE#{Y2}"})


def test_sync_stub_delete_is_conditional_on_it_still_being_a_stub(world, tmp_path):
    """W-1: a stub that became a full row between the read and the delete is kept."""
    ddb, _, _ = world
    _migrate(world, tmp_path)
    stub_id = f"uds-dtc-{D11}-sim1"
    ddb.Table("cms-staging-campaigns").put_item(Item={"campaignId": stub_id, "syncStatus": "S"})
    ctx = _ctx(world, tmp_path)

    def promote(**kw):
        ddb.Table("cms-staging-campaigns").update_item(
            Key={"campaignId": stub_id}, UpdateExpression="SET targetArn = :t",
            ExpressionAttributeValues={":t": f"vehicle:{D11}"})

    _proxy_table(ctx, "campaigns", delete_item=promote)
    res = rv.phase_campaigns(ctx, [rv.make_entry(VID[D11], D11)])
    assert res["status"] == "failed"
    assert ddb.Table("cms-staging-campaigns").get_item(Key={"campaignId": stub_id}).get("Item")


def test_verify_refuses_when_no_availability_table_exists(world, tmp_path):
    """S3."""
    _, client, _ = world
    _migrate(world, tmp_path)
    client.delete_table(TableName=f"cms-staging-storage-vehicle-availability-{REGION}-{ACCOUNT}")
    with pytest.raises(rv.Refused, match="availability"):
        _verify_problems(world, tmp_path)
    assert _main(tmp_path, "--apply", "--phase", "verify") != 0


def test_verify_records_a_client_error_per_vehicle(world, tmp_path):
    """S6/N27: an AWS error inside one vehicle's checks is recorded, not a crash."""
    _, _, iot = world
    _migrate(world, tmp_path)
    iot.fail["describe_thing"] = (iot._n.get("describe_thing", 0) + 1, "ThrottlingException")
    res = _verify_problems(world, tmp_path)
    assert res["status"] == "failed"
    assert any("could not finish: ThrottlingException" in p for ps in res["problems"].values() for p in ps)


def test_a_repair_run_keeps_the_first_runs_record(world, tmp_path):
    """S5: the superseded record is kept, so the first run's totals survive a repair."""
    ddb, _, _ = world
    _migrate(world, tmp_path)
    first = json.loads((tmp_path / "revin_phase_staging_events.json").read_text())
    assert _main(tmp_path, "--apply", "--phase", "events") == 0
    kept = [n for n in os.listdir(tmp_path) if n.startswith("revin_phase_staging_events.superseded-")]
    assert len(kept) == 1
    assert json.loads((tmp_path / kept[0]).read_text()) == first
