# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for enroll_demo_fleets_stage1.py (ADP spec 2026-09-30 tasks 6.1, 7.5).

Hermetic: dummy credentials and a closed local endpoint, so nothing can reach AWS. Guard tests
use real botocore clients with no Stubber (an unqueued Stubber raises before a ``before-call``
guard and would hide a missing guard). Flow tests drive ``main`` against an in-memory DynamoDB
that evaluates the script's condition expressions. Every VIN is synthetic.
"""
from __future__ import annotations

import json
import os
import re
import sys
from decimal import Decimal
from pathlib import Path
from unittest import mock

import boto3
import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import enroll_demo_fleets_stage1 as e  # noqa: E402

ACCT = "123456789012"
STAGE = "staging"
T = e.tables(STAGE)

#: ADP ``platform-foundation/source/optional/cms_ingest/stream_transformer/projections.py``
#: (ADP branch wip/adp-cs1-g4 at 59e857d): whitelist ∪ excluded, per table. A name outside these
#: sets is dropped and counted as ``unknown_field_dropped`` by the ADP transformer.
ADP_VEHICLES_KNOWN = {
    "vin", "vehicleId", "fleetId", "make", "model", "year", "fuelType", "vehicleType", "odometer",
    "mileage", "purchaseDate", "purchasePrice", "createdAt", "updatedAt", "producer", "status",
    "enrolledAt", "enrolled_at", "enrollmentStatus", "dataSource", "color", "trim", "modelLine",
    "batteryCapacityKwh", "isDemoVehicle", "telemetryTier", "vehicleEnvironment", "vehicleStatus",
    "activityStatus", "connectionStatus", "tenantType",
    "licensePlate", "sold_to", "presenceOwner", "name", "lastLatitude", "lastLongitude",
    "lastSpeed", "lastConnected", "lastDisconnected", "lastSeenAt", "last_seen_at", "faultState",
    "totalTrips", "hasCertificate", "certificateId", "attributes", "ecuConfigId",
    "decoderManifestRef", "modelManifestName", "modelManifestVersion", "engineRPM", "engineTemp",
    "fuelLevel", "batteryVoltage", "batterySoh", "annualInsurancePremium", "enrollment_pending",
    "oem1_device_uuid", "oem1_enrollment_status", "oem1_shard_uuid", "oem1_status_refreshed_at",
    "oem_source", "default_vehicle_model_id", "adpIngestTouchedAt",
}
ADP_FLEETS_WHITELIST = {"fleetId", "fleetName", "name", "fleetType", "status", "description",
                        "operationalCity", "region", "createdAt", "updatedAt", "totalVehicles",
                        "vehicleCount", "dataSource", "data_source", "tenantType"}
ADP_ENROLLMENT_KNOWN = {"fleetId", "vehicleId", "enrolledAt", "PK", "SK", "vin", "adpIngestTouchedAt"}


_REAL_CHECK_STATE_DIR = e.check_state_dir


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(e, "check_state_dir", lambda _p: None)   # tmp_path is under /var/folders
    for k in list(os.environ):
        if k.startswith("AWS_"):
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_ENDPOINT_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("AWS_MAX_ATTEMPTS", "1")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "none"))


# ---------------------------------------------------------------------------
# Synthetic world
# ---------------------------------------------------------------------------


def _vin(i: int, block: str = "A") -> str:
    return f"MRD{block}{i:013d}"


def _manifest_rows() -> list[e.Row]:
    rows: list[e.Row] = []
    n_dense = n_cms = 0
    cms_per = {"demo-rental-carshare": 6, "demo-lastmile-delivery": 71,
               "demo-field-service": 16, "demo-city-public": 14}
    for slug, total in e.SLUG_COUNTS.items():
        for _ in range(cms_per[slug]):
            n_cms += 1
            rows.append(e.Row(_vin(n_cms, "C"), slug, e.SOURCE_CMS))
        for _ in range(total - cms_per[slug]):
            n_dense += 1
            rows.append(e.Row(_vin(n_dense, "D"), slug, e.SOURCE_ADP))
    return rows


def _write_manifest(path: Path, rows: list[e.Row]) -> Path:
    path.write_text("".join(f"{r.vin}\t{r.slug}\t{r.source}\n" for r in rows))
    return path


def _dim(vin: str, **over) -> dict:
    d = {"vin": vin, "make": "Meridian Motors", "model": "Azimuth", "model_year": "2024",
         "powertrain_type": "electric", "in_service_date": "2024-03-01"}
    d.update(over)
    return d


def _ccf(op: str) -> ClientError:
    return ClientError({"Error": {"Code": "ConditionalCheckFailedException", "Message": "x"}}, op)


class FakeDdb:
    """In-memory DynamoDB for the three tables, evaluating this script's expressions."""

    KEYS = {T["vehicles"]: ("vehicleId",), T["fleets"]: ("fleetId",), T["enrollment"]: ("PK", "SK")}

    def __init__(self):
        self.tables: dict[str, dict[tuple, dict]] = {t: {} for t in self.KEYS}
        self.calls: list[tuple[str, dict]] = []
        self.pitr = "ENABLED"
        self.backups: list[str] = []
        self.manifest = {"pk": {"S": "MODEL#MERIDIAN-AZIMUTH#1"}, "sk": {"S": "MODEL#MERIDIAN-AZIMUTH"},
                         "status": {"S": "ACTIVE"}, "vehicleType": {"S": "Pickup"},
                         "decoderManifestRef": {"S": "decoder-x"}, "modelManifestVersion": {"S": "7"}}
        self.fail_on: dict[str, int] = {}   # op -> fail at the Nth call
        self.before_write = None

    def _key(self, table, item):
        return tuple(item[k]["S"] for k in self.KEYS[table])

    # -- reads ---------------------------------------------------------------
    def scan(self, **kw):
        self.calls.append(("Scan", kw))
        return {"Items": [dict(v) for v in self.tables[kw["TableName"]].values()]}

    def get_item(self, **kw):
        self.calls.append(("GetItem", kw))
        if kw["TableName"] == T["manifest"]:
            ok = kw["Key"]["pk"] == self.manifest["pk"] and kw["Key"]["sk"] == self.manifest["sk"]
            return {"Item": self.manifest} if ok else {}
        item = self.tables[kw["TableName"]].get(self._key(kw["TableName"], kw["Key"]))
        return {"Item": dict(item)} if item else {}

    def describe_continuous_backups(self, **kw):
        return {"ContinuousBackupsDescription": {
            "PointInTimeRecoveryDescription": {"PointInTimeRecoveryStatus": self.pitr}}}

    def describe_table(self, **kw):
        return {"Table": {"LatestStreamArn": f"arn:stream/{kw['TableName']}"}}

    def describe_backup(self, **kw):
        return {"BackupDescription": {"BackupDetails": {"BackupStatus": "AVAILABLE"}}}

    # -- writes --------------------------------------------------------------
    def create_backup(self, **kw):
        self.calls.append(("CreateBackup", kw))
        self.backups.append(kw["BackupName"])
        return {"BackupDetails": {"BackupArn": f"arn:backup/{kw['BackupName']}"}}

    def _maybe_fail(self, op):
        n = sum(1 for c in self.calls if c[0] == op)
        if self.fail_on.get(op) == n:
            raise _ccf(op)

    def _cond(self, table, key, kw) -> bool:
        cur = self.tables[table].get(key)
        names = kw.get("ExpressionAttributeNames", {})
        vals = kw.get("ExpressionAttributeValues", {})
        for clause in kw.get("ConditionExpression", "").split(" AND "):
            clause = clause.strip()
            if not clause:          # absent ConditionExpression → no conditions → True
                continue
            m = re.fullmatch(r"attribute_not_exists\((#?\w+)\)", clause)
            if m:
                attr = names.get(m.group(1), m.group(1))
                if attr in self.KEYS[table]:
                    if cur is not None:
                        return False
                elif cur is not None and attr in cur:
                    return False
                continue
            lhs, rhs = [x.strip() for x in clause.split("=")]
            if cur is None or cur.get(names.get(lhs, lhs)) != vals[rhs]:
                return False
        return True

    def put_item(self, **kw):
        if self.before_write:
            self.before_write("PutItem")
        self.calls.append(("PutItem", kw))
        self._maybe_fail("PutItem")
        key = self._key(kw["TableName"], kw["Item"])
        if not self._cond(kw["TableName"], key, kw):
            raise _ccf("PutItem")
        self.tables[kw["TableName"]][key] = dict(kw["Item"])

    def update_item(self, **kw):
        self.calls.append(("UpdateItem", kw))
        self._maybe_fail("UpdateItem")
        key = self._key(kw["TableName"], kw["Key"])
        if not self._cond(kw["TableName"], key, kw):
            raise _ccf("UpdateItem")
        names, vals = kw["ExpressionAttributeNames"], kw["ExpressionAttributeValues"]
        expr = kw["UpdateExpression"]
        set_part, _, remove_part = expr.partition(" REMOVE ")
        for assign in set_part.removeprefix("SET ").split(","):
            lhs, rhs = [x.strip() for x in assign.split("=")]
            self.tables[kw["TableName"]][key][names[lhs]] = vals[rhs]
        for attr in filter(None, (x.strip() for x in remove_part.split(","))):
            self.tables[kw["TableName"]][key].pop(names[attr], None)

    def delete_item(self, **kw):
        self.calls.append(("DeleteItem", kw))
        self._maybe_fail("DeleteItem")
        key = self._key(kw["TableName"], kw["Key"])
        if not self._cond(kw["TableName"], key, kw):
            raise _ccf("DeleteItem")
        self.tables[kw["TableName"]].pop(key)

    def writes(self):
        return [c for c in self.calls if c[0] in ("PutItem", "UpdateItem", "DeleteItem", "CreateBackup")]

    # -- helpers -------------------------------------------------------------
    def add_vehicle(self, vid, vin, fleet=None, **extra):
        item = {"vehicleId": {"S": vid}, "vin": {"S": vin}, "make": {"S": "Meridian"}}
        if fleet:
            item["fleetId"] = {"S": fleet}
        item.update({k: {"S": v} for k, v in extra.items()})
        self.tables[T["vehicles"]][(vid,)] = item

    def add_enrollment(self, fleet, vid, at="2026-09-01T00:00:00Z"):
        self.tables[T["enrollment"]][(f"FLEET#{fleet}", f"VEHICLE#{vid}")] = {
            "PK": {"S": f"FLEET#{fleet}"}, "SK": {"S": f"VEHICLE#{vid}"},
            "fleetId": {"S": fleet}, "vehicleId": {"S": vid}, "enrolledAt": {"S": at}}


class FakeAthena:
    def __init__(self, dims: dict[str, dict]):
        self.dims = dims
        self.sql: list[str] = []

    def start_query_execution(self, **kw):
        self.sql.append(kw["QueryString"])
        return {"QueryExecutionId": str(len(self.sql))}

    def get_query_execution(self, **kw):
        return {"QueryExecution": {"Status": {"State": "SUCCEEDED"}}}

    def get_paginator(self, _name):
        athena = self

        class _P:
            def paginate(self, QueryExecutionId):
                sql = athena.sql[int(QueryExecutionId) - 1]
                vins = re.findall(r"'(MRD[A-Z0-9]{14})'", sql)
                cols = ["vin", "make", "model", "model_year", "powertrain_type", "in_service_date",
                        "battery_pack_kwh"]
                rows = [{"Data": [{"VarCharValue": c} for c in cols]}]
                rows += [{"Data": [{"VarCharValue": athena.dims[v].get(c, "")} for c in cols]}
                         for v in vins if v in athena.dims]
                return [{"ResultSet": {"Rows": rows}}]

        return _P()


class _FakeManifestTableEnroll:
    """Fake for the model-manifest Table resource used by require_active_model in enroll_demo_fleets_stage1."""

    def __init__(self, model_versions=None, retired=None):
        # {full_name: version_str}; default: every ONBOARD model is ACTIVE version "7"
        _defaults = {f"MERIDIAN-{m.upper()}": "7" for m in e.ONBOARD_MODELS}
        self.model_versions = {**_defaults, **(model_versions or {})}
        self.retired = set(retired or [])

    def scan(self, FilterExpression=None, ExpressionAttributeValues=None, ConsistentRead=None, **_kw):
        sk_val = (ExpressionAttributeValues or {}).get(":sk", "")
        name = sk_val[len("MODEL#"):] if sk_val.startswith("MODEL#") else ""
        if name in self.model_versions:
            status = "RETIRED" if name in self.retired else "ACTIVE"
            return {"Items": [{"pk": f"MODEL#{name}#1", "sk": sk_val,
                               "status": status, "modelManifestVersion": self.model_versions[name]}]}
        return {"Items": []}


class World:
    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.rows = _manifest_rows()
        self.manifest = _write_manifest(tmp / "manifest.txt", self.rows)
        self.ddb = FakeDdb()
        old = ["FLEET-MERIDIAN-ONBOARD", "FLEET-MERIDIAN-OFFBOARD", "WPR-RENTAL"]
        for i, r in enumerate(x for x in self.rows if x.source == e.SOURCE_CMS):
            vid = f"VEH-T-{i:04d}"
            self.ddb.add_vehicle(vid, r.vin, old[i % 3])
            self.ddb.add_enrollment(old[i % 3], vid)
        self.athena = FakeAthena({r.vin: _dim(r.vin) for r in self.rows if r.source == e.SOURCE_ADP})
        self.readers = ["adp-staging-foundation-cms-ingest-transformer",
                        "cms-staging-storage-FleetMembershipPublisher1A2B-xyz"]
        self.account = ACCT
        self.state = tmp / "state"

    def session_factory(self):
        w = self

        class _S:
            def __init__(self, region_name):
                self.events = mock.MagicMock()

            def client(self, svc):
                if svc == "sts":
                    c = mock.MagicMock()
                    c.get_caller_identity.return_value = {"Account": w.account}
                    return c
                if svc == "dynamodb":
                    return w.ddb
                if svc == "athena":
                    return w.athena
                if svc == "lambda":
                    c = mock.MagicMock()
                    c.get_paginator.return_value.paginate.return_value = [{"EventSourceMappings": [
                        {"FunctionArn": f"arn:aws:lambda:us-west-2:1:function:{n}"} for n in w.readers]}]
                    return c
                raise AssertionError(svc)

        return _S

    def sha(self) -> str:
        import hashlib
        return hashlib.sha256(self.manifest.read_bytes()).hexdigest()

    def run(self, *args, now=None, model_manifest_table=None):
        if model_manifest_table is None:
            model_manifest_table = _FakeManifestTableEnroll()
        argv = ["--stage", STAGE, "--account-id", ACCT, "--manifest", str(self.manifest),
                "--state-dir", str(self.state), *args]
        if "--apply" in args and "--expected-manifest-sha256" not in args:
            argv += ["--expected-manifest-sha256", self.sha()]
        if "--apply" in args and any(p in args for p in ("adp-dense", "cms-existing")) \
                and "--rollback" not in args and "--gates-met" not in args:
            argv.append("--gates-met")
        kw = {"session_factory": self.session_factory(),
              "model_manifest_table": model_manifest_table}
        if now is not None:
            kw["now"] = now
        return e.main(argv, **kw)


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------


def test_committed_manifest_loads():
    path = e._DEFAULT_MANIFEST
    if not path.exists():
        pytest.skip("ADP checkout not next to this repo")
    rows = e.load_manifest(path)
    assert len(rows) == 4250
    assert sum(r.source == e.SOURCE_CMS for r in rows) == 107


@pytest.mark.parametrize("edit", ["drop", "slug_count", "dup", "letter_o", "wmi", "source", "cols"])
def test_manifest_refusals(tmp_path, edit):
    rows = _manifest_rows()
    lines = [f"{r.vin}\t{r.slug}\t{r.source}" for r in rows]
    if edit == "drop":
        lines = lines[1:]
    elif edit == "slug_count":
        lines[0] = lines[0].replace(rows[0].slug, "demo-city-public")
    elif edit == "dup":
        lines[1] = lines[0]
    elif edit == "letter_o":
        lines[0] = "MRDO" + lines[0][4:]
    elif edit == "wmi":
        lines[0] = "1FT" + lines[0][3:]
    elif edit == "source":
        lines[0] = lines[0].replace(rows[0].source, "partner")
    elif edit == "cols":
        lines[0] = "\t".join(lines[0].split("\t")[:2])
    p = tmp_path / "m.txt"
    p.write_text("\n".join(lines) + "\n")
    with pytest.raises(e.Refused):
        e.load_manifest(p)


# ---------------------------------------------------------------------------
# Items
# ---------------------------------------------------------------------------


def _row(vin=None, slug="demo-field-service"):
    return e.Row(vin or _vin(1, "D"), slug, e.SOURCE_ADP)


_MF = {"vehicleType": "Pickup", "decoderManifestRef": "decoder-x"}


def test_item_attribute_names_are_known_to_the_adp_transformer():
    v = e.vehicle_item(_row(), _dim(_row().vin), _MF, "t")
    assert set(v) <= ADP_VEHICLES_KNOWN
    assert set(e.fleet_item("demo-city-public", "t")) <= ADP_FLEETS_WHITELIST
    assert set(e.enrollment_item("demo-city-public", "V", "t")) <= ADP_ENROLLMENT_KNOWN


def test_vehicle_item_shape():
    r = _row()
    v = e.vehicle_item(r, _dim(r.vin), _MF, "2026-10-05T00:00:00.000Z")
    assert v["vehicleId"] == v["vin"] == {"S": r.vin}
    assert v["make"] == {"S": "Meridian"}            # ADP says "Meridian Motors" (G6-4)
    assert v["year"] == {"N": "2024"}
    assert v["fleetId"] == {"S": r.slug}
    assert v["connectionStatus"] == {"S": "disconnected"}
    assert v["dataSource"] == {"S": "vehicle-telemetry"}
    assert v["producer"] == {"S": "meridian"}
    assert v["vehicleType"] == {"S": "Pickup"}
    for absent in ("lastLatitude", "lastLongitude", "licensePlate", "sold_to", "name", "certificateId"):
        assert absent not in v
    assert e.fleet_item("demo-rental-carshare", "t")["fleetType"] == {"S": "rental"}


@pytest.mark.parametrize("over,manifest", [
    ({"make": "Other Motors"}, _MF),
    ({"model": "Mistral"}, _MF),
    ({"model_year": "twenty"}, _MF),
    ({"in_service_date": "2024/03/01"}, _MF),
    ({"powertrain_type": "electric'; DROP"}, _MF),
    ({"vin": _vin(2, "D")}, _MF),
    ({}, {**_MF, "telemetryCapability": ["cloud-to-cloud"]}),
    ({}, {"decoderManifestRef": "d"}),
    ({}, {"vehicleType": "Pickup"}),
])
def test_vehicle_item_refusals(over, manifest):
    r = _row()
    with pytest.raises(e.Refused):
        e.vehicle_item(r, {**_dim(r.vin), **over}, manifest, "t")


def test_manifest_capability_with_onboard_is_accepted():
    r = _row()
    assert e.vehicle_item(r, _dim(r.vin), {**_MF, "telemetryCapability": ["onboard-fwe"]}, "t")


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------


def _live(ddb: FakeDdb) -> e.Live:
    return e.read_live(ddb, STAGE)


def _plan_dense(ddb, rows, dims=None):
    plan = e.Plan()
    dims = dims or {r.vin: _dim(r.vin) for r in rows}
    e.plan_adp_dense(STAGE, rows, _live(ddb), dims, {"Azimuth": _MF}, "TS", plan)
    return plan


def test_adp_dense_fresh_vehicles_before_enrollments():
    rows = [_row(_vin(i, "D")) for i in range(1, 4)]
    plan = _plan_dense(FakeDdb(), rows)
    tabs = [w.params["TableName"] for w in plan.writes]
    assert tabs == [T["vehicles"]] * 3 + [T["enrollment"]] * 3
    assert all(w.params["ConditionExpression"] == "attribute_not_exists(vehicleId)" for w in plan.writes[:3])
    assert all(w.params["ConditionExpression"] == "attribute_not_exists(PK)" for w in plan.writes[3:])
    assert plan.counts["adp_new"] == 3 and plan.counts["adp_already"] == 0


def test_adp_dense_resumes_a_vehicle_without_its_enrollment():
    r = _row()
    ddb = FakeDdb()
    ddb.add_vehicle(r.vin, r.vin, r.slug)
    plan = _plan_dense(ddb, [r])
    assert [w.params["TableName"] for w in plan.writes] == [T["enrollment"]]


def test_adp_dense_complete_plans_nothing():
    r = _row()
    ddb = FakeDdb()
    ddb.add_vehicle(r.vin, r.vin, r.slug)
    ddb.add_enrollment(r.slug, r.vin)
    plan = _plan_dense(ddb, [r])
    assert plan.writes == [] and plan.counts["adp_already"] == 1


@pytest.mark.parametrize("setup", ["vin_elsewhere", "row_other_fleet", "enrolled_elsewhere", "row_other_vin"])
def test_adp_dense_conflicts_refused(setup):
    r = _row()
    ddb = FakeDdb()
    if setup == "vin_elsewhere":
        ddb.add_vehicle("VEH-OTHER", r.vin, "X")
    elif setup == "row_other_fleet":
        ddb.add_vehicle(r.vin, r.vin, "demo-city-public")
    elif setup == "enrolled_elsewhere":
        ddb.add_enrollment("FLEET-X", r.vin)
    elif setup == "row_other_vin":
        ddb.add_vehicle(r.vin, _vin(9, "D"), r.slug)
    with pytest.raises(e.Refused):
        _plan_dense(ddb, [r])


def _cms_row(i=1, slug="demo-lastmile-delivery"):
    return e.Row(_vin(i, "C"), slug, e.SOURCE_CMS)


def test_cms_existing_move_order_and_conditions():
    r = _cms_row()
    ddb = FakeDdb()
    ddb.add_vehicle("VEH-1", r.vin, "FLEET-OLD")
    ddb.add_enrollment("FLEET-OLD", "VEH-1")
    plan = e.Plan()
    e.plan_cms_existing(STAGE, [r], _live(ddb), "TS", plan)
    assert [w.op for w in plan.writes] == ["PutItem", "UpdateItem", "DeleteItem"]
    put, upd, dele = (w.params for w in plan.writes)
    assert put["Item"]["PK"] == {"S": f"FLEET#{r.slug}"} and put["Item"]["SK"] == {"S": "VEHICLE#VEH-1"}
    assert upd["ConditionExpression"] == "#f = :old AND #v = :vin"
    assert upd["ExpressionAttributeValues"][":old"] == {"S": "FLEET-OLD"}
    assert upd["ExpressionAttributeValues"][":vin"] == {"S": r.vin}
    assert dele["Key"] == {"PK": {"S": "FLEET#FLEET-OLD"}, "SK": {"S": "VEHICLE#VEH-1"}}
    assert dele["ExpressionAttributeValues"] == {":vid": {"S": "VEH-1"}, ":f": {"S": "FLEET-OLD"}}
    assert plan.restore[0]["fleetId"] == "FLEET-OLD" and len(plan.restore[0]["enrollment_raw"]) == 1


def test_cms_existing_without_fleet_and_with_two_old_rows():
    r = _cms_row()
    ddb = FakeDdb()
    ddb.add_vehicle("VEH-1", r.vin)
    ddb.add_enrollment("A", "VEH-1")
    ddb.add_enrollment("B", "VEH-1")
    plan = e.Plan()
    e.plan_cms_existing(STAGE, [r], _live(ddb), "TS", plan)
    assert plan.writes[1].params["ConditionExpression"] == "attribute_not_exists(#f) AND #v = :vin"
    assert sum(w.op == "DeleteItem" for w in plan.writes) == 2


def test_cms_existing_already_moved_plans_nothing():
    r = _cms_row()
    ddb = FakeDdb()
    ddb.add_vehicle("VEH-1", r.vin, r.slug)
    ddb.add_enrollment(r.slug, "VEH-1")
    plan = e.Plan()
    e.plan_cms_existing(STAGE, [r], _live(ddb), "TS", plan)
    assert plan.writes == [] and plan.counts["cms_new"] == 0 and plan.counts["cms_already"] == 1


def test_cms_existing_ambiguous_vin_refused():
    r = _cms_row()
    ddb = FakeDdb()
    ddb.add_vehicle("VEH-1", r.vin, "A")
    ddb.add_vehicle("VEH-2", r.vin, "B")
    with pytest.raises(e.Refused):
        e.plan_cms_existing(STAGE, [r], _live(ddb), "TS", e.Plan())


def test_fleets_plan_absent_present_conflict():
    ddb = FakeDdb()
    plan = e.Plan()
    e.plan_fleets(STAGE, _live(ddb), "TS", plan)
    assert plan.counts == {"fleets_new": 4, "fleets_already": 0}
    for w in plan.writes:
        ddb.put_item(**w.params)
    plan2 = e.Plan()
    e.plan_fleets(STAGE, _live(ddb), "TS2", plan2)
    assert plan2.writes == [] and plan2.counts["fleets_already"] == 4
    ddb.tables[T["fleets"]][("demo-city-public",)]["fleetType"] = {"S": "rental"}
    with pytest.raises(e.Refused):
        e.plan_fleets(STAGE, _live(ddb), "TS3", e.Plan())


# ---------------------------------------------------------------------------
# Guard (real botocore clients, no Stubber)
# ---------------------------------------------------------------------------


def _guarded(service, gs, region="us-west-2"):
    sess = boto3.Session(region_name=region)
    e.install_guard(sess, gs)
    return sess.client(service)


_PUT = {"TableName": T["vehicles"], "Item": {"vehicleId": {"S": "V"}, "vin": {"S": "V"}},
        "ConditionExpression": "attribute_not_exists(vehicleId)"}


@pytest.mark.parametrize("call", [
    lambda c: c.put_item(**_PUT),
    lambda c: c.update_item(TableName="t", Key={"k": {"S": "v"}}, UpdateExpression="SET a = :a",
                            ExpressionAttributeValues={":a": {"S": "x"}}),
    lambda c: c.delete_item(TableName="t", Key={"k": {"S": "v"}}),
    lambda c: c.create_backup(TableName="t", BackupName="b"),
    lambda c: c.batch_write_item(RequestItems={"t": [{"PutRequest": {"Item": {"k": {"S": "v"}}}}]}),
])
def test_dry_run_guard_refuses_every_write(call):
    gs = e.GuardState(apply=False, workgroup="wg")
    gs.armed["PutItem"].add(e.canon(_PUT))           # even an armed write is refused in dry run
    with pytest.raises(RuntimeError, match="ReadOnlyViolation"):
        call(_guarded("dynamodb", gs))


def test_apply_guard_admits_only_the_exact_planned_params():
    gs = e.GuardState(apply=True, workgroup="wg")
    gs.armed["PutItem"].add(e.canon(_PUT))
    c = _guarded("dynamodb", gs)
    with pytest.raises(EndpointConnectionError):          # passed the guard
        c.put_item(**_PUT)
    extra = {**_PUT, "Item": {**_PUT["Item"], "fleetId": {"S": "x"}}}
    with pytest.raises(RuntimeError, match="not in this run's plan"):
        c.put_item(**extra)
    with pytest.raises(RuntimeError, match="not in this run's plan"):
        c.put_item(**{**_PUT, "ConditionExpression": "attribute_exists(vehicleId)"})
    with pytest.raises(RuntimeError, match="not in this run's plan"):
        c.put_item(TableName=_PUT["TableName"], Item=_PUT["Item"])   # condition dropped


@pytest.mark.parametrize("call", [
    lambda c: c.batch_write_item(RequestItems={"t": [{"PutRequest": {"Item": {"k": {"S": "v"}}}}]}),
    lambda c: c.transact_write_items(TransactItems=[{"Put": {"TableName": "t", "Item": {"k": {"S": "v"}}}}]),
    lambda c: c.delete_table(TableName="t"),
    lambda c: c.update_continuous_backups(TableName="t", PointInTimeRecoverySpecification={
        "PointInTimeRecoveryEnabled": False}),
])
def test_apply_guard_refuses_other_write_operations(call):
    with pytest.raises(RuntimeError, match="ReadOnlyViolation"):
        call(_guarded("dynamodb", e.GuardState(apply=True, workgroup="wg")))


def test_athena_guard_allowlist_and_workgroup():
    gs = e.GuardState(apply=False, workgroup="wg", allowed_sql={"SELECT 1"})
    c = _guarded("athena", gs, region="us-east-1")
    with pytest.raises(RuntimeError, match="not allowlisted"):
        c.start_query_execution(QueryString="SELECT 2", WorkGroup="wg")
    with pytest.raises(RuntimeError, match="workgroup"):
        c.start_query_execution(QueryString="SELECT 1", WorkGroup="primary")
    with pytest.raises(RuntimeError, match="parameters"):
        c.start_query_execution(QueryString="SELECT 1", WorkGroup="wg",
                                ResultConfiguration={"OutputLocation": "s3://x/"})
    with pytest.raises(EndpointConnectionError):
        c.start_query_execution(QueryString="SELECT 1", WorkGroup="wg")


def test_dimension_sql_refuses_non_vins():
    with pytest.raises(e.Refused):
        e.dimension_sql(STAGE, [_vin(1, "D"), "MRD' OR '1'='1"])


@pytest.mark.parametrize("apply", [False, True])
def test_mains_own_clients_are_guarded(tmp_path, apply):
    """main builds every client from a guarded session; each refuses an unplanned write."""
    made = []

    class _Recording(boto3.Session):
        def client(self, *a, **kw):
            c = super().client(*a, **kw)
            made.append(c)
            return c

    w = World(tmp_path)
    argv = ["--stage", STAGE, "--account-id", ACCT, "--manifest", str(w.manifest),
            "--state-dir", str(w.state)] + (["--apply", "--phase", "fleets",
                                             "--expected-manifest-sha256", w.sha()] if apply else [])
    assert e.main(argv, session_factory=_Recording) == 2   # STS unreachable: refused
    assert {c.meta.service_model.service_name for c in made} == {"sts", "dynamodb", "lambda", "athena"}
    for c in made:
        svc = c.meta.service_model.service_name
        with pytest.raises(RuntimeError, match="ReadOnlyViolation"):
            if svc == "dynamodb":
                c.put_item(**_PUT)
            elif svc == "lambda":
                c.delete_function(FunctionName="f")
            elif svc == "athena":
                c.start_query_execution(QueryString="DROP TABLE x", WorkGroup=e.DEFAULT_WORKGROUP)
            else:
                c.decode_authorization_message(EncodedMessage="x")
    assert not w.state.exists()


# ---------------------------------------------------------------------------
# main against the in-memory world
# ---------------------------------------------------------------------------


def test_dry_run_plans_everything_and_writes_nothing(tmp_path, capsys):
    w = World(tmp_path)
    assert w.run() == 0
    out = capsys.readouterr().out
    assert "planned writes: 8611 (PutItem 8397, UpdateItem 107, DeleteItem 107)" in out
    assert "4250 new, 0 already enrolled" in out
    assert w.ddb.writes() == []
    assert not w.state.exists()
    for r in w.rows:
        assert r.vin not in out


def test_account_mismatch_refused_before_any_read(tmp_path, capsys):
    w = World(tmp_path)
    w.account = "987654321098"
    assert w.run() == 2
    assert w.ddb.calls == [] and w.athena.sql == []
    assert "not --account-id" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [["--apply"], ["--verify", "--apply", "--phase", "fleets"],
                                  ["--rollback", "fleets", "--phase", "fleets"],
                                  ["--rollback", "nonsense"]])
def test_argument_refusals(tmp_path, argv):
    w = World(tmp_path)
    with pytest.raises(SystemExit):
        w.run(*argv)


def test_apply_takes_backups_and_writes_the_run_record_before_the_first_write(tmp_path):
    w = World(tmp_path)
    seen = {}

    def before(_op):
        if "first" not in seen:
            seen["first"] = (list(w.ddb.backups), sorted(p.name for p in w.state.glob("*.json")))

    w.ddb.before_write = before
    assert w.run("--apply", "--phase", "fleets") == 0
    backups, records = seen["first"]
    assert len(backups) == 3 and all(b.startswith("g6-enroll-") for b in backups)
    assert len(records) == 1 and records[0].endswith("-apply-fleets.json")
    assert len(w.ddb.tables[T["fleets"]]) == 4
    rec = json.loads((w.state / records[0]).read_text())
    assert rec["applied"] is True and len(rec["backups"]) == 3
    assert oct(w.state.stat().st_mode)[-3:] == "700"


def test_rerun_with_nothing_to_do_writes_nothing(tmp_path, capsys):
    w = World(tmp_path)
    assert w.run("--apply", "--phase", "fleets") == 0
    n = len(w.ddb.writes())
    assert w.run("--apply", "--phase", "fleets") == 0
    assert len(w.ddb.writes()) == n
    assert "nothing to do: 0 writes" in capsys.readouterr().out


def test_adp_dense_needs_the_fleet_rows(tmp_path, capsys):
    w = World(tmp_path)
    assert w.run("--apply", "--phase", "adp-dense") == 2
    assert "run --phase fleets first" in capsys.readouterr().err
    assert w.ddb.writes() == []


def test_pitr_disabled_refused(tmp_path):
    w = World(tmp_path)
    w.ddb.pitr = "DISABLED"
    assert w.run("--apply", "--phase", "fleets") == 2
    assert w.ddb.writes() == []


def test_unknown_stream_reader_refused(tmp_path, capsys):
    w = World(tmp_path)
    w.readers.append("someone-elses-consumer")
    assert w.run("--apply", "--phase", "fleets") == 2
    assert "unknown stream reader" in capsys.readouterr().err
    assert w.ddb.writes() == []


def test_conditional_failure_stops_and_a_rerun_resumes(tmp_path, capsys):
    w = World(tmp_path)
    assert w.run("--apply", "--phase", "fleets") == 0
    w.ddb.fail_on = {"PutItem": 4 + 100}            # fail the 100th put of the next run
    assert w.run("--apply", "--phase", "adp-dense") == 1
    assert "STOPPED" in capsys.readouterr().err
    assert len(w.ddb.tables[T["vehicles"]]) == 107 + 99
    w.ddb.fail_on = {}
    assert w.run("--apply", "--phase", "adp-dense") == 0
    assert len(w.ddb.tables[T["vehicles"]]) == 107 + 4143
    assert len(w.ddb.tables[T["enrollment"]]) == 107 + 4143


def test_full_apply_then_verify_and_idempotent_rerun(tmp_path, capsys):
    """Tasks 6.1 Accept 2 and 7.5: a re-run reports 0 new and writes nothing."""
    w = World(tmp_path)
    for phase in e.PHASES:
        assert w.run("--apply", "--phase", phase) == 0, phase
    assert w.run("--verify") == 0
    out = capsys.readouterr().out
    assert "0 new, 4250 already enrolled" in out
    n = len(w.ddb.writes())
    for phase in e.PHASES:
        assert w.run("--apply", "--phase", phase) == 0
    assert len(w.ddb.writes()) == n
    # CMS invariant: one enrollment row per vehicle, at its vehicles.fleetId
    by_vid = {}
    for item in w.ddb.tables[T["enrollment"]].values():
        by_vid.setdefault(item["vehicleId"]["S"], []).append(item["fleetId"]["S"])
    for (vid,), v in w.ddb.tables[T["vehicles"]].items():
        assert by_vid[vid] == [v["fleetId"]["S"]]


def test_verify_fails_before_enrollment(tmp_path, capsys):
    w = World(tmp_path)
    assert w.run("--verify") == 1
    assert "4250 new, 0 already enrolled" in capsys.readouterr().out



def test_cms_existing_resume_keeps_the_new_enrollment_row():
    """A move stopped after its new enrollment put: the re-plan updates the vehicle and deletes
    only the old row, never the target fleet's row."""
    r = _cms_row()
    ddb = FakeDdb()
    ddb.add_vehicle("VEH-1", r.vin, "FLEET-OLD")
    ddb.add_enrollment("FLEET-OLD", "VEH-1")
    ddb.add_enrollment(r.slug, "VEH-1")
    plan = e.Plan()
    e.plan_cms_existing(STAGE, [r], _live(ddb), "TS", plan)
    assert [w.op for w in plan.writes] == ["UpdateItem", "DeleteItem"]
    assert plan.writes[1].params["Key"]["PK"] == {"S": "FLEET#FLEET-OLD"}


def test_cms_existing_resume_after_the_update_deletes_the_old_row():
    """Stopped between the Update and the Delete: fleetId is already the slug but two rows
    remain. That is not 'already moved'."""
    r = _cms_row()
    ddb = FakeDdb()
    ddb.add_vehicle("VEH-1", r.vin, r.slug)
    ddb.add_enrollment("FLEET-OLD", "VEH-1")
    ddb.add_enrollment(r.slug, "VEH-1")
    plan = e.Plan()
    e.plan_cms_existing(STAGE, [r], _live(ddb), "TS", plan)
    assert [w.op for w in plan.writes] == ["DeleteItem"]
    assert plan.writes[0].params["Key"]["PK"] == {"S": "FLEET#FLEET-OLD"}
    assert plan.counts["cms_new"] == 1 and plan.counts["cms_already"] == 0


# ---------------------------------------------------------------------------
# Pinning the vehicle item and the dimension contract
# ---------------------------------------------------------------------------


def test_vehicle_item_is_exactly_the_contract():
    r = _row()
    ts = "2026-10-05T00:00:00.000Z"
    s = lambda v: {"S": v}  # noqa: E731
    assert e.vehicle_item(r, _dim(r.vin), _MF, ts) == {
        "vehicleId": s(r.vin), "vin": s(r.vin), "make": s("Meridian"), "model": s("Azimuth"),
        "year": {"N": "2024"}, "fuelType": s("electric"), "purchaseDate": s("2024-03-01"),
        "modelManifestName": s("MERIDIAN-AZIMUTH"), "modelManifestVersion": s("1"),
        "fleetId": s(r.slug), "dataSource": s("vehicle-telemetry"), "producer": s("meridian"),
        "status": s("active"), "connectionStatus": s("disconnected"), "enrollmentStatus": s("ACTIVE"),
        "isDemoVehicle": {"BOOL": True}, "vehicleEnvironment": s("demo"), "tenantType": s("external"),
        "telemetryTier": s("standard"), "createdAt": s(ts), "updatedAt": s(ts), "vehicleType": s("Pickup"),
    }


@pytest.mark.parametrize("dup", [True, False])
def test_dimension_rows_must_be_exactly_one_per_vin(dup, capsys):
    vins = [_vin(1, "D"), _vin(2, "D")]
    athena = FakeAthena({vins[0]: _dim(vins[0])} if not dup else {v: _dim(v) for v in vins})
    if dup:
        orig = athena.get_paginator

        def doubled(_n):
            p = orig(_n)
            pages = p.paginate
            p.paginate = lambda QueryExecutionId: [
                {"ResultSet": {"Rows": pg["ResultSet"]["Rows"] + pg["ResultSet"]["Rows"][1:2]}}
                for pg in pages(QueryExecutionId)]
            return p

        athena.get_paginator = doubled
    gs = e.GuardState(apply=False, workgroup="wg")
    with pytest.raises(e.Refused) as exc:
        e.fetch_dimensions(athena, STAGE, vins, gs)
    for v in vins:
        assert v not in str(exc.value)


# ---------------------------------------------------------------------------
# Enrollment rows are identified by their key
# ---------------------------------------------------------------------------


def test_a_row_whose_attributes_disagree_with_its_key_is_refused_not_looped_on():
    r = _cms_row()
    ddb = FakeDdb()
    ddb.add_vehicle("VEH-1", r.vin, "FLEET-OLD")
    ddb.add_enrollment("FLEET-OLD", "VEH-1")
    del ddb.tables[T["enrollment"]][("FLEET#FLEET-OLD", "VEHICLE#VEH-1")]["fleetId"]   # legacy row
    with pytest.raises(e.Refused, match="don't match its key"):
        e.plan_cms_existing(STAGE, [r], _live(ddb), "TS", e.Plan())


def test_verify_sees_a_second_row_that_has_only_a_key(tmp_path, capsys):
    w = World(tmp_path)
    for phase in e.PHASES:
        assert w.run("--apply", "--phase", phase) == 0
    vid = next(iter(w.ddb.tables[T["vehicles"]]))[0]
    w.ddb.tables[T["enrollment"]][("FLEET#OTHER", f"VEHICLE#{vid}")] = {
        "PK": {"S": "FLEET#OTHER"}, "SK": {"S": f"VEHICLE#{vid}"}}
    assert w.run("--verify") == 1
    assert "enrollment rows, expected one" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# --verify failure paths (the 7.5 gate)
# ---------------------------------------------------------------------------


def _enrolled(tmp_path) -> World:
    w = World(tmp_path)
    for phase in e.PHASES:
        assert w.run("--apply", "--phase", phase) == 0
    return w


def test_verify_fails_on_two_rows_for_one_vehicle(tmp_path, capsys):
    w = _enrolled(tmp_path)
    vid = next(iter(w.ddb.tables[T["vehicles"]]))[0]
    w.ddb.add_enrollment("FLEET-OLD", vid)
    assert w.run("--verify") == 1
    assert "2 enrollment rows" in capsys.readouterr().out


def test_verify_fails_on_an_extra_vehicle_in_a_demo_fleet(tmp_path, capsys):
    w = _enrolled(tmp_path)
    w.ddb.add_vehicle("VEH-STRAY", _vin(9, "S"), "demo-city-public")
    assert w.run("--verify") == 1
    assert "demo-city-public: vehicles 151" in capsys.readouterr().out


def test_verify_fails_on_a_missing_fleet_row(tmp_path, capsys):
    w = _enrolled(tmp_path)
    del w.ddb.tables[T["fleets"]][("demo-field-service",)]
    assert w.run("--verify") == 1
    assert "fleet row demo-field-service missing" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# Arguments, gates, state dir
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("argv", [
    ["--apply", "--phase", "adp-dense", "--expected-manifest-sha256", "x"],       # no --gates-met
    ["--apply", "--phase", "cms-existing", "--expected-manifest-sha256", "x"],    # no --gates-met
    ["--apply", "--phase", "fleets"],                                             # no sha (World adds it)
])
def test_apply_needs_the_sha_and_the_gates(tmp_path, argv):
    w = World(tmp_path)
    full = ["--stage", STAGE, "--account-id", ACCT, "--manifest", str(w.manifest),
            "--state-dir", str(w.state), *argv]
    with pytest.raises(SystemExit):
        e.parse_args(full)


def test_wrong_manifest_sha_refused(tmp_path):
    w = World(tmp_path)
    assert w.run("--apply", "--phase", "fleets", "--expected-manifest-sha256", "0" * 64) == 2
    assert w.ddb.writes() == []


@pytest.mark.parametrize("where", ["tmp", "home", "git"])
def test_state_dir_locations_refused(tmp_path, monkeypatch, where):
    if where == "tmp":
        d = Path("/tmp/enroll-state-test")
    elif where == "home":
        d = Path.home()
    else:
        (tmp_path / "repo" / ".git").mkdir(parents=True)
        d = tmp_path / "repo" / "state"
    with pytest.raises(e.Refused):
        _REAL_CHECK_STATE_DIR(d)


def test_state_dir_outside_tmp_and_repos_is_accepted(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "h")
    d = Path("/Users/nobody-test/.cms-demo-fleets/staging")
    _REAL_CHECK_STATE_DIR(d)


def test_dry_run_reports_what_apply_would_refuse(tmp_path, capsys):
    w = World(tmp_path)
    w.ddb.pitr = "DISABLED"
    w.readers.append("someone-elses-consumer")
    assert w.run() == 0
    out = capsys.readouterr().out
    assert "WOULD REFUSE --apply" in out and "point-in-time recovery is DISABLED" in out
    assert "unknown stream reader" in out and "stream readers:" in out


def test_cms_existing_counts_moves_with_another_or_no_data_source(tmp_path, capsys):
    w = World(tmp_path)
    keys = list(w.ddb.tables[T["vehicles"]])
    for k in keys[1:]:
        w.ddb.tables[T["vehicles"]][k]["dataSource"] = {"S": "vehicle-telemetry"}
    w.ddb.tables[T["vehicles"]][keys[0]]["dataSource"] = {"S": "cloud-telemetry"}
    del w.ddb.tables[T["vehicles"]][keys[1]]["dataSource"]
    assert w.run("--phase", "cms-existing") == 0
    out = capsys.readouterr().out
    assert "cms_moving_with_another_dataSource: 1" in out
    assert "cms_moving_without_dataSource: 1" in out


# ---------------------------------------------------------------------------
# Real botocore: armed Update/Delete/CreateBackup pass the guard; others don't
# ---------------------------------------------------------------------------


def test_armed_writes_pass_the_real_guard_and_unarmed_ones_dont():
    r = _cms_row()
    ddb_fake = FakeDdb()
    ddb_fake.add_vehicle("VEH-1", r.vin, "FLEET-OLD")
    ddb_fake.add_enrollment("FLEET-OLD", "VEH-1")
    plan = e.Plan()
    e.plan_cms_existing(STAGE, [r], _live(ddb_fake), "TS", plan)
    gs = e.GuardState(apply=True, workgroup="wg")
    backup = {"TableName": T["vehicles"], "BackupName": "g6-enroll-x-vehicles"}
    gs.armed["CreateBackup"].add(e.canon(backup))
    for op in ("PutItem", "UpdateItem", "DeleteItem"):
        gs.armed[op] = {e.canon(w.params) for w in plan.writes if w.op == op}
    sess = boto3.Session(region_name="us-west-2")
    e.install_guard(sess, gs)
    c = sess.client("dynamodb")
    for w in plan.writes:            # admitted: each reaches the (closed) endpoint
        with pytest.raises(EndpointConnectionError):
            getattr(c, {"PutItem": "put_item", "UpdateItem": "update_item",
                        "DeleteItem": "delete_item"}[w.op])(**w.params)
    with pytest.raises(EndpointConnectionError):
        c.create_backup(**backup)
    upd = next(w.params for w in plan.writes if w.op == "UpdateItem")
    with pytest.raises(RuntimeError, match="not in this run's plan"):
        c.update_item(**{**upd, "ConditionExpression": "#v = :vin"})
    with pytest.raises(RuntimeError, match="not in this run's plan"):
        c.create_backup(TableName=T["vehicles"], BackupName="other")


def test_a_guard_refusal_during_apply_is_reported_as_stopped(tmp_path, capsys):
    """execute turns a guard refusal (a RuntimeError from the write call) into STOPPED, exit 1."""
    w = World(tmp_path)
    w.ddb.put_item = mock.Mock(side_effect=RuntimeError("ReadOnlyViolation: PutItem not in this run's plan"))
    assert w.run("--apply", "--phase", "fleets") == 1
    assert "STOPPED" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Rollback (by phase, every record)
# ---------------------------------------------------------------------------


def _later(minutes):
    from datetime import datetime, timedelta, timezone
    return lambda: datetime.now(timezone.utc) + timedelta(minutes=minutes)


def test_rollback_adp_dense_two_steps_keeps_rows_the_script_did_not_create(tmp_path, capsys):
    w = World(tmp_path)
    assert w.run("--apply", "--phase", "fleets") == 0
    # One adp-dense VIN already in CMS exactly as planned, from outside this script.
    keep = next(r for r in w.rows if r.source == e.SOURCE_ADP)
    w.ddb.add_vehicle(keep.vin, keep.vin, keep.slug, createdAt="2026-01-01T00:00:00.000Z")
    w.ddb.add_enrollment(keep.slug, keep.vin)
    # Run 1 stops at the 100th put; run 2 finishes: two records.
    w.ddb.fail_on = {"PutItem": 4 + 100}
    assert w.run("--apply", "--phase", "adp-dense") == 1
    # Between the runs, someone else creates a VIN run 1 had planned but never put.
    late = [r for r in w.rows if r.source == e.SOURCE_ADP][-1]
    w.ddb.add_vehicle(late.vin, late.vin, late.slug, createdAt="2026-02-02T00:00:00.000Z")
    w.ddb.add_enrollment(late.slug, late.vin)
    w.ddb.fail_on = {}
    assert w.run("--apply", "--phase", "adp-dense") == 0
    assert len(list(w.state.glob("run-*-apply-adp-dense.json"))) == 2
    assert w.run("--rollback", "adp-dense") == 0                          # dry run
    assert len(w.ddb.tables[T["vehicles"]]) == 107 + 4143
    assert w.run("--rollback", "adp-dense", "--apply") == 0               # step 1: enrollments
    assert len(w.ddb.tables[T["enrollment"]]) == 107 + 2
    assert len(w.ddb.tables[T["vehicles"]]) == 107 + 4143
    assert w.run("--rollback", "adp-dense", "--apply") == 2               # too soon
    assert "wait" in capsys.readouterr().err
    assert w.run("--rollback", "adp-dense", "--apply", now=_later(11)) == 0   # step 2: vehicles
    assert len(w.ddb.tables[T["vehicles"]]) == 107 + 2
    for r in (keep, late):
        assert (r.vin,) in w.ddb.tables[T["vehicles"]]
        assert (f"FLEET#{r.slug}", f"VEHICLE#{r.vin}") in w.ddb.tables[T["enrollment"]]


def test_rollback_cms_existing_restores_from_the_earliest_backup(tmp_path):
    w = World(tmp_path)
    # an old enrollment row carrying extra attributes must come back unchanged
    k = next(iter(w.ddb.tables[T["enrollment"]]))
    w.ddb.tables[T["enrollment"]][k]["enrollmentStatus"] = {"S": "ACTIVE"}
    before_v = {kk: dict(v) for kk, v in w.ddb.tables[T["vehicles"]].items()}
    before_e = {kk: dict(v) for kk, v in w.ddb.tables[T["enrollment"]].items()}
    assert w.run("--apply", "--phase", "fleets") == 0
    w.ddb.fail_on = {"DeleteItem": 10}            # stop between an Update and its Delete
    assert w.run("--apply", "--phase", "cms-existing") == 1
    w.ddb.fail_on = {}
    assert w.run("--apply", "--phase", "cms-existing") == 0
    assert w.run("--rollback", "cms-existing", "--apply") == 0
    for kk, v in before_v.items():
        assert w.ddb.tables[T["vehicles"]][kk]["fleetId"] == v["fleetId"]
    assert w.ddb.tables[T["enrollment"]] == before_e


def test_rollback_fleets(tmp_path, capsys):
    w = World(tmp_path)
    assert w.run("--apply", "--phase", "fleets") == 0
    assert w.run("--apply", "--phase", "adp-dense") == 0
    assert w.run("--rollback", "fleets", "--apply") == 2                  # still in use
    assert "still has vehicles" in capsys.readouterr().err
    (tmp_path / "w2").mkdir()
    w2 = World(tmp_path / "w2")
    assert w2.run("--apply", "--phase", "fleets") == 0
    assert w2.run("--rollback", "fleets", "--apply") == 0
    assert w2.ddb.tables[T["fleets"]] == {}


def test_rollback_without_records_refused(tmp_path, capsys):
    w = World(tmp_path)
    assert w.run("--rollback", "adp-dense") == 2
    assert "no applied adp-dense run records" in capsys.readouterr().err



# ---------------------------------------------------------------------------
# Cycle 2: rollback ownership, verify counts, state dir, records
# ---------------------------------------------------------------------------


def _operator_move(w: World, vid: str, fleet: str, *, keep_demo_row=False):
    """What main_api does when an operator moves a vehicle: fleetId and enrollment row."""
    w.ddb.tables[T["vehicles"]][(vid,)]["fleetId"] = {"S": fleet}
    if not keep_demo_row:
        for k in [k for k in w.ddb.tables[T["enrollment"]] if k[1] == f"VEHICLE#{vid}"]:
            del w.ddb.tables[T["enrollment"]][k]
    w.ddb.add_enrollment(fleet, vid)


def _rows_of(w: World, vid: str) -> set:
    return {k for k in w.ddb.tables[T["enrollment"]] if k[1] == f"VEHICLE#{vid}"}


def test_rollback_leaves_a_vehicle_an_operator_moved_on(tmp_path, capsys):
    w = World(tmp_path)
    before = {k: dict(v) for k, v in w.ddb.tables[T["vehicles"]].items()}
    assert w.run("--apply", "--phase", "fleets") == 0
    assert w.run("--apply", "--phase", "cms-existing") == 0
    _operator_move(w, "VEH-T-0005", "FLEET-Q")
    assert w.run("--rollback", "cms-existing", "--apply") == 0
    out = capsys.readouterr().out
    assert "rollback_skipped_moved_by_others: 1" in out and "skipped " in out
    assert w.ddb.tables[T["vehicles"]][("VEH-T-0005",)]["fleetId"] == {"S": "FLEET-Q"}
    assert _rows_of(w, "VEH-T-0005") == {("FLEET#FLEET-Q", "VEHICLE#VEH-T-0005")}
    for k, v in before.items():                       # every other vehicle is restored
        if k != ("VEH-T-0005",):
            assert w.ddb.tables[T["vehicles"]][k]["fleetId"] == v["fleetId"]
            assert len(_rows_of(w, k[0])) == 1


def test_rollback_refuses_a_vehicle_moved_on_that_still_has_a_demo_row(tmp_path, capsys):
    w = World(tmp_path)
    assert w.run("--apply", "--phase", "fleets") == 0
    assert w.run("--apply", "--phase", "cms-existing") == 0
    _operator_move(w, "VEH-T-0005", "FLEET-Q", keep_demo_row=True)
    n = len(w.ddb.writes())
    assert w.run("--rollback", "cms-existing", "--apply") == 2
    assert "but it has 2 enrollment row(s)" in capsys.readouterr().err
    assert len(w.ddb.writes()) == n


def test_rollback_keeps_an_operator_change_to_a_vehicle_the_first_run_never_reached(tmp_path):
    w = World(tmp_path)
    original = w.ddb.tables[T["vehicles"]][("VEH-T-0050",)]["fleetId"]
    assert w.run("--apply", "--phase", "fleets") == 0
    w.ddb.fail_on = {"UpdateItem": 10}                # run 1 stops at the 10th vehicle
    assert w.run("--apply", "--phase", "cms-existing") == 1
    w.ddb.fail_on = {}
    _operator_move(w, "VEH-T-0050", "FLEET-Q")        # between the runs
    assert w.run("--apply", "--phase", "cms-existing") == 0
    assert w.run("--rollback", "cms-existing", "--apply") == 0
    assert original != {"S": "FLEET-Q"}
    assert w.ddb.tables[T["vehicles"]][("VEH-T-0050",)]["fleetId"] == {"S": "FLEET-Q"}
    assert _rows_of(w, "VEH-T-0050") == {("FLEET#FLEET-Q", "VEHICLE#VEH-T-0050")}
    # vehicles run 1 touched come back from run 1's backup
    for i in range(1, 11):
        vid = f"VEH-T-{i - 1:04d}"
        assert w.ddb.tables[T["vehicles"]][(vid,)]["fleetId"]["S"] not in e.SLUG_COUNTS
        assert len(_rows_of(w, vid)) == 1


def test_rollback_counts_restores_into_fleets_without_a_row(tmp_path, capsys):
    w = World(tmp_path)
    assert w.run("--apply", "--phase", "fleets") == 0
    assert w.run("--apply", "--phase", "cms-existing") == 0
    capsys.readouterr()
    assert w.run("--rollback", "cms-existing") == 0
    assert "rollback_restored_into_a_fleet_without_a_fleets_row: 107" in capsys.readouterr().out


def test_verify_fails_on_a_stray_enrollment_row_in_a_demo_fleet(tmp_path, capsys):
    w = _enrolled(tmp_path)
    w.ddb.add_enrollment("demo-city-public", "VEH-STRAY")
    assert w.run("--verify") == 1
    assert "demo-city-public: vehicles 150 / enrollment 151" in capsys.readouterr().out


@pytest.mark.parametrize("args", [(), ("--apply", "--phase", "fleets")])
def test_main_checks_the_state_dir_before_any_read_or_write(tmp_path, monkeypatch, capsys, args):
    monkeypatch.setattr(e, "check_state_dir", _REAL_CHECK_STATE_DIR)
    w = World(tmp_path)
    (tmp_path / ".git").mkdir()                       # tmp_path is also under a temp dir
    assert w.run(*args) == 2
    assert "--state-dir" in capsys.readouterr().err
    assert w.ddb.calls == []


def test_state_dir_mode_and_temp_roots(tmp_path, monkeypatch):
    import tempfile
    monkeypatch.setattr(e, "_tmp_roots", lambda: set())
    d = tmp_path / "state"
    d.mkdir(mode=0o755)
    os.chmod(d, 0o755)
    with pytest.raises(e.Refused, match="mode"):
        _REAL_CHECK_STATE_DIR(d)
    os.chmod(d, 0o700)
    _REAL_CHECK_STATE_DIR(d)
    monkeypatch.undo()
    for root in ("/var/tmp", tempfile.gettempdir()):
        with pytest.raises(e.Refused, match="temp"):
            _REAL_CHECK_STATE_DIR(Path(root) / "enroll-state")


def test_write_once_refuses_an_existing_file_and_writes_nothing_on_bad_data(tmp_path):
    path = tmp_path / "s" / "r.json"
    e.write_once(path, {"a": 1})
    with pytest.raises(FileExistsError):
        e.write_once(path, {"a": 2})
    assert json.loads(path.read_text()) == {"a": 1}
    bad = tmp_path / "s" / "b.json"
    with pytest.raises(TypeError):
        e.write_once(bad, {"raw": b"\x00"})
    assert not bad.exists()


def test_settle_wait_runs_from_the_enrollment_step_completion(tmp_path, capsys):
    from datetime import datetime, timedelta, timezone
    w = World(tmp_path)
    assert w.run("--apply", "--phase", "fleets") == 0
    assert w.run("--apply", "--phase", "adp-dense") == 0
    t = datetime.now(timezone.utc)
    clock = iter([t, t + timedelta(minutes=8)])        # the step starts at t and ends at t+8
    assert w.run("--rollback", "adp-dense", "--apply", now=lambda: next(clock)) == 0
    assert w.run("--rollback", "adp-dense", "--apply", now=lambda: t + timedelta(minutes=12)) == 2
    assert "wait" in capsys.readouterr().err
    assert w.run("--rollback", "adp-dense", "--apply", now=lambda: t + timedelta(minutes=19)) == 0


def test_rollback_refuses_a_stopped_move_that_an_operator_then_moved(tmp_path, capsys):
    """Run stops between vehicle k's update and delete (old row + demo row); an operator then moves
    it the way main_api does (deletes only the current fleet's row). Two rows remain: refuse."""
    w = World(tmp_path)
    assert w.run("--apply", "--phase", "fleets") == 0
    w.ddb.fail_on = {"DeleteItem": 3}            # vehicle 3: put + update done, delete fails
    assert w.run("--apply", "--phase", "cms-existing") == 1
    w.ddb.fail_on = {}
    vid = "VEH-T-0002"
    slug = w.ddb.tables[T["vehicles"]][(vid,)]["fleetId"]["S"]
    assert slug in e.SLUG_COUNTS and len(_rows_of(w, vid)) == 2
    del w.ddb.tables[T["enrollment"]][(f"FLEET#{slug}", f"VEHICLE#{vid}")]
    w.ddb.tables[T["vehicles"]][(vid,)]["fleetId"] = {"S": "FLEET-Q"}
    w.ddb.add_enrollment("FLEET-Q", vid)
    n = len(w.ddb.writes())
    assert w.run("--rollback", "cms-existing", "--apply") == 2
    assert "but it has 2 enrollment row(s)" in capsys.readouterr().err
    assert len(w.ddb.writes()) == n


def _moved_then(w: World, change):
    assert w.run("--apply", "--phase", "fleets") == 0
    assert w.run("--apply", "--phase", "cms-existing") == 0
    change()
    return len(w.ddb.writes())


@pytest.mark.parametrize("case", ["unenrolled", "empty_fleet_id", "vehicle_and_rows_deleted"])
def test_rollback_skips_a_vehicle_left_with_no_fleet_and_no_rows(tmp_path, capsys, case):
    """main_api unenroll (fleetId removed, row deleted), a PUT that set fleetId to "", or a
    vehicle deleted with its rows: nothing of the script's is left, so it is skipped."""
    w = World(tmp_path)
    vid = "VEH-T-0007"

    def change():
        for k in [k for k in w.ddb.tables[T["enrollment"]] if k[1] == f"VEHICLE#{vid}"]:
            del w.ddb.tables[T["enrollment"]][k]
        if case == "unenrolled":
            del w.ddb.tables[T["vehicles"]][(vid,)]["fleetId"]
        elif case == "empty_fleet_id":
            w.ddb.tables[T["vehicles"]][(vid,)]["fleetId"] = {"S": ""}
        else:
            del w.ddb.tables[T["vehicles"]][(vid,)]
    _moved_then(w, change)
    assert w.run("--rollback", "cms-existing", "--apply") == 0
    assert "rollback_skipped_moved_by_others: 1" in capsys.readouterr().out
    assert _rows_of(w, vid) == set()
    if case == "unenrolled":
        assert "fleetId" not in w.ddb.tables[T["vehicles"]][(vid,)]
    elif case == "empty_fleet_id":
        assert w.ddb.tables[T["vehicles"]][(vid,)]["fleetId"] == {"S": ""}
    else:
        assert (vid,) not in w.ddb.tables[T["vehicles"]]


@pytest.mark.parametrize("case", ["fleet_changed_kept_demo_row", "deleted_in_ui_kept_demo_row"])
def test_rollback_refuses_one_row_that_is_not_under_the_current_fleet(tmp_path, capsys, case):
    """One enrollment row, but not the current fleet's: a fleetId edit that left the demo row, or
    main_api DELETE /vehicles/{id} (deletes the vehicle row, leaves its enrollment row)."""
    w = World(tmp_path)
    vid = "VEH-T-0007"

    def change():
        if case == "fleet_changed_kept_demo_row":
            w.ddb.tables[T["vehicles"]][(vid,)]["fleetId"] = {"S": "FLEET-Q"}
        else:
            del w.ddb.tables[T["vehicles"]][(vid,)]
    n = _moved_then(w, change)
    assert len(_rows_of(w, vid)) == 1
    assert w.run("--rollback", "cms-existing", "--apply") == 2
    err = capsys.readouterr().err
    assert "but it has 1 enrollment row(s)" in err
    assert ("it is now in FLEET-Q" if case == "fleet_changed_kept_demo_row" else "its vehicle row is gone") in err
    assert len(w.ddb.writes()) == n


def test_rollback_refuses_a_vehicle_in_another_fleet_with_no_rows(tmp_path, capsys):
    """fleetId names a fleet but no enrollment row exists: CMS's one-row invariant is broken, so a
    person should look before the rollback decides anything about this vehicle."""
    w = World(tmp_path)
    vid = "VEH-T-0007"

    def change():
        for k in [k for k in w.ddb.tables[T["enrollment"]] if k[1] == f"VEHICLE#{vid}"]:
            del w.ddb.tables[T["enrollment"]][k]
        w.ddb.tables[T["vehicles"]][(vid,)]["fleetId"] = {"S": "FLEET-Q"}
    n = _moved_then(w, change)
    assert w.run("--rollback", "cms-existing", "--apply") == 2
    assert "it is now in FLEET-Q" in capsys.readouterr().err
    assert len(w.ddb.writes()) == n


# ---------------------------------------------------------------------------
# 2.1c: enrollment writes startingFacts on create (spec § D1)
# ---------------------------------------------------------------------------


def _first_adp_vin(w: "World") -> str:
    """Return the vehicleId of the first adp-dense row in the world."""
    return next(r.vin for r in w.rows if r.source == e.SOURCE_ADP)


def test_2_1c_new_car_gets_starting_facts_map(tmp_path):
    """Task 2.1c, case 1: a new adp-dense car gets the startingFacts map after enrollment.

    After running the adp-dense phase, the vehicle record must have a startingFacts
    attribute whose value is a non-empty DynamoDB MAP (M type).
    Mutation: drop the starting_facts_writes loop from execute() → startingFacts absent →
    'startingFacts' not in raw_item → assertion fails.
    """
    w = World(tmp_path)
    assert w.run("--apply", "--phase", "fleets") == 0
    assert w.run("--apply", "--phase", "adp-dense") == 0

    vin = _first_adp_vin(w)
    raw = w.ddb.tables[T["vehicles"]][(vin,)]
    assert "startingFacts" in raw, (
        "A new adp-dense car must carry startingFacts after enrollment (spec § D1). "
        "Mutation: remove starting_facts_writes processing from execute() → missing."
    )
    assert isinstance(raw["startingFacts"].get("M"), dict) and raw["startingFacts"]["M"], (
        "startingFacts must be a non-empty DynamoDB MAP."
    )


def test_2_1c_rerun_leaves_starting_facts_byte_identical(tmp_path):
    """Task 2.1c, case 2: a re-run of enrollment on an existing car leaves startingFacts unchanged.

    The write-once guard (attribute_not_exists(startingFacts)) must prevent any mutation
    of startingFacts on subsequent runs.
    Mutation: write unconditionally (remove ConditionExpression from _sf_client_update_params)
    → the map could change on re-run → equality assertion fails (or an exception is not
    raised when the condition is violated).
    """
    import copy
    w = World(tmp_path)
    for phase in e.PHASES:
        assert w.run("--apply", "--phase", phase) == 0

    vin = _first_adp_vin(w)
    sf_after_first = copy.deepcopy(w.ddb.tables[T["vehicles"]][(vin,)].get("startingFacts"))
    assert sf_after_first is not None, "startingFacts must be set after the first run"

    # Re-run all phases.
    for phase in e.PHASES:
        assert w.run("--apply", "--phase", phase) == 0

    sf_after_second = w.ddb.tables[T["vehicles"]][(vin,)].get("startingFacts")
    assert sf_after_first == sf_after_second, (
        "Re-run must not change startingFacts (write-once: attribute_not_exists guard). "
        "Mutation: write unconditionally → map may change → fails."
    )


def test_2_1c_top_level_mirror_fields_equal_starting_facts_map(tmp_path):
    """Task 2.1c, case 3: top-level vehicleType/fuelType/make/model equal the startingFacts map.

    write_starting_facts (vehicle_starting_facts.py) sets both startingFacts and the mirror
    top-level fields in one UpdateItem. The enrollment script follows the same contract via
    _sf_client_update_params (CLIENT-format equivalent). After enrollment, the top-level
    fields must agree with the startingFacts map.
    Mutation: drop the mirror fields from _sf_client_update_params → top-level fields stale
    (still "Pickup" from vehicle_item) → vehicleType != bodyType assertion fails.
    """
    w = World(tmp_path)
    assert w.run("--apply", "--phase", "fleets") == 0
    assert w.run("--apply", "--phase", "adp-dense") == 0

    vin = _first_adp_vin(w)
    raw = w.ddb.tables[T["vehicles"]][(vin,)]
    sf_m = raw.get("startingFacts", {}).get("M", {})

    # Each top-level mirror must equal its startingFacts counterpart (DDB format throughout).
    # vehicleType is the explicit mapped form of bodyType (N-W1 fix: "suv" → "SUV" not "Suv").
    body_type_ddb = sf_m.get("bodyType", {})
    body_type_s = body_type_ddb.get("S", "")
    from vehicle_starting_facts import body_type_to_vehicle_type
    expected_vt = body_type_to_vehicle_type(body_type_s)
    assert raw.get("vehicleType") == {"S": expected_vt}, (
        f"vehicleType {raw.get('vehicleType')} must be body_type_to_vehicle_type("
        f"{body_type_s!r}) = {expected_vt!r}, not bodyType.title() = {body_type_s.title()!r}. "
        "Mutation: omit mirror fields from UpdateItem → vehicleType stays 'Pickup'; "
        "startingFacts.bodyType is 'sedan', expected 'Sedan', so they diverge."
    )
    assert raw.get("fuelType") == sf_m.get("powertrain"), (
        f"fuelType {raw.get('fuelType')} must equal startingFacts.powertrain {sf_m.get('powertrain')}."
    )
    assert raw.get("make") == sf_m.get("make"), (
        f"make {raw.get('make')} must equal startingFacts.make {sf_m.get('make')}."
    )
    assert raw.get("model") == sf_m.get("model"), (
        f"model {raw.get('model')} must equal startingFacts.model {sf_m.get('model')}."
    )


def test_2_1c_missing_or_empty_model_year_gives_no_year_fields():
    """Missing or empty model_year → no modelYear in startingFacts, no year mirror. Never Decimal('0').

    Calls plan_adp_dense directly (not a code copy) so the mutant
        "year": Decimal(_raw_yr or "0")
    in enroll_demo_fleets_stage1.py is caught on its own assertion.  vehicle_item is
    patched to bypass its model_year int-parse; plan_adp_dense's own _raw_yr / row_plain
    construction is still exercised.

    Mutation: change year=None to year=Decimal('0') in row_plain inside plan_adp_dense →
    facts['modelYear']=Decimal('0') → ':yr' = {'N': '0'} in ExpressionAttributeValues →
    "year" appears in ExpressionAttributeNames.values() → assertion fails.
    """
    for label, model_year in [("empty-string", ""), ("missing-key", None)]:
        r = _row(_vin(1, "D"))
        ddb = FakeDdb()
        # Build a dim without model_year (missing-key) or with it as "" (empty-string).
        base = {k: v for k, v in _dim(r.vin).items() if k != "model_year"}
        dim = base if model_year is None else {**base, "model_year": model_year}

        # vehicle_item validates model_year via int(); patch it to return a stub item so
        # plan_adp_dense can reach the startingFacts construction with _raw_yr == None.
        stub_item = {"vehicleId": {"S": r.vin}, "vin": {"S": r.vin},
                     "make": {"S": e.CMS_MAKE}, "model": {"S": "Azimuth"},
                     "year": {"N": "2024"}}
        plan = e.Plan()
        with mock.patch.object(e, "vehicle_item", return_value=stub_item):
            e.plan_adp_dense(STAGE, [r], _live(ddb), {r.vin: dim}, {"Azimuth": _MF}, "TS", plan)

        assert plan.starting_facts_writes, f"[{label}] new car must get a startingFacts write"
        params = plan.starting_facts_writes[0].params
        vals = params["ExpressionAttributeValues"]
        names = params["ExpressionAttributeNames"]
        sf_m = vals[":sf"]["M"]

        assert "year" not in names.values(), (
            f"[{label}] year mirror must be absent when modelYear is None. "
            "Mutation: Decimal('0') → year mirror written as {'N': '0'} → fails."
        )
        assert "modelYear" not in sf_m, (
            f"[{label}] modelYear must be absent from startingFacts.M."
        )
        assert {"N": "0"} not in vals.values(), (
            f"[{label}] Decimal('0') must never appear in year fields. "
            "Mutation: year_val = Decimal('0') → {'N': '0'} in vals → fails."
        )


def test_2_1c_write_once_guard_blocks_overwrite_of_existing_starting_facts():
    """The attribute_not_exists(startingFacts) guard preserves a pre-existing map.

    Build UpdateItem params via _sf_client_update_params and put them in a plan whose
    target vehicle already has a sentinel startingFacts.  Execute: the UpdateItem fires
    the ConditionExpression, execute() treats the CCF as idempotent, and the sentinel map
    is left unchanged.

    FakeDdb._cond evaluates attribute_not_exists correctly: if startingFacts is present,
    _cond returns False → ClientError CCF raised → execute() catches it, increments sf_done.

    Mutation: drop ConditionExpression from _sf_client_update_params → _cond receives no
    condition → returns True → update runs unconditionally → sentinel overwritten → the
    assertion on sentinel fails (NOT a ValueError from a malformed empty clause).
    """
    import copy

    vin = _vin(1, "D")
    ddb = FakeDdb()

    # Pre-populate the vehicle row with a sentinel startingFacts (simulates another writer).
    sentinel = {"M": {"source": {"S": "sentinel"}, "note": {"S": "do-not-overwrite"}}}
    ddb.tables[T["vehicles"]][(vin,)] = {
        "vehicleId": {"S": vin}, "vin": {"S": vin},
        "startingFacts": copy.deepcopy(sentinel),
    }

    # Build UpdateItem params as plan_adp_dense would via _sf_client_update_params.
    facts = e._derive_starting_facts(
        {"vehicleId": vin, "vin": vin, "make": e.CMS_MAKE, "model": "Azimuth",
         "year": Decimal("2024"), "purchaseDate": "2024-03-01"},
        vehicle_identity={},
    )
    params = e._sf_client_update_params(STAGE, vin, facts)
    plan = e.Plan()
    plan.starting_facts_writes.append(e.Write("UpdateItem", params, f"startingFacts {vin}"))

    # Execute: the planned UpdateItem hits attribute_not_exists(startingFacts) → CCF →
    # execute() treats CCF as idempotent → sentinel map is preserved.
    gs = e.GuardState(apply=True, workgroup=e.DEFAULT_WORKGROUP)
    e.execute(ddb, plan, gs)

    # The sentinel map must be byte-identical — the write-once guard held.
    assert ddb.tables[T["vehicles"]][(vin,)]["startingFacts"] == sentinel, (
        "The write-once guard (attribute_not_exists(startingFacts)) must prevent "
        "overwriting an existing map. "
        "Mutation: drop ConditionExpression → _cond skips conditions → update runs "
        "unconditionally → sentinel overwritten → this assertion fails."
    )


def test_2_1c_existing_car_without_starting_facts_gets_no_sf_write():
    """W1: enrollment writes startingFacts only for cars this run creates (have is None).

    An existing car that lacks startingFacts must NOT get a starting_facts_writes entry.
    Existing cars receive startingFacts from the correction script (7.1), not from enrollment.

    Mutation: change 'if have is None:' to 'if "startingFacts" not in (have or {}):' →
    an existing car without startingFacts would get a startingFacts write planned →
    plan.starting_facts_writes is non-empty → assertion fails.
    """
    r = _row(_vin(1, "D"))
    ddb = FakeDdb()
    # Pre-create the vehicle row (no startingFacts) and its enrollment.
    ts = "2026-10-05T00:00:00.000Z"
    vehicle_row = e.vehicle_item(r, _dim(r.vin), _MF, ts)
    ddb.tables[T["vehicles"]][(r.vin,)] = dict(vehicle_row)
    ddb.add_enrollment(r.slug, r.vin)

    plan = e.Plan()
    e.plan_adp_dense(STAGE, [r], _live(ddb), {r.vin: _dim(r.vin)}, {"Azimuth": _MF}, ts, plan)

    assert not plan.starting_facts_writes, (
        "An existing car without startingFacts must NOT get a startingFacts write from enrollment. "
        "Mutation: have-is-None → have-lacks-startingFacts → plan is non-empty → fails."
    )


def test_2_1c_missing_model_in_dim_gives_no_model_key_not_empty_string():
    """W1: a dim with no model gives no 'model' key in startingFacts, never empty string.

    Patches vehicle_item to bypass model validation so plan_adp_dense reaches the
    row_plain construction with model=None.

    Mutation: change 'd.get("model") or None' to 'd.get("model", "")' →
    row_plain["model"] = "" → facts["model"] = "" → model mirror written as {"S": ""} →
    "model" in ExpressionAttributeNames.values() → assertion fails.
    """
    r = _row(_vin(1, "D"))
    ddb = FakeDdb()
    # Dim with model absent.
    dim = {k: v for k, v in _dim(r.vin).items() if k != "model"}
    stub_item = {"vehicleId": {"S": r.vin}, "vin": {"S": r.vin},
                 "make": {"S": e.CMS_MAKE}}
    plan = e.Plan()
    with mock.patch.object(e, "vehicle_item", return_value=stub_item):
        e.plan_adp_dense(STAGE, [r], _live(ddb), {r.vin: dim}, {}, "TS", plan)

    assert plan.starting_facts_writes, "new car must get a startingFacts write"
    params = plan.starting_facts_writes[0].params
    names = params["ExpressionAttributeNames"]
    vals = params["ExpressionAttributeValues"]

    assert "model" not in names.values(), (
        "A dim with no model must give no 'model' key in startingFacts mirror. "
        "Mutation: d.get('model', '') → model='' → '' is not None → mirror written → fails."
    )
    assert {"S": ""} not in vals.values(), (
        "An empty-string model must never appear in params. "
        "Mutation: d.get('model', '') → {\"S\": \"\"} in vals → fails."
    )


def test_s11_sf_client_update_params_and_write_starting_facts_mirror_same_fields():
    """S11: _sf_client_update_params and write_starting_facts mirror identical top-level fields.

    Both functions encode the spec § D1 mirror rule.  Adding a field to one but not the
    other must make this test fail.

    Mutation: remove one entry from _sf_client_update_params's _mirrors list (e.g. 'model') →
    client_attrs loses that attribute → client_attrs != wsf_attrs → assertion fails.
    """
    from vehicle_starting_facts import write_starting_facts

    vin = _vin(1, "D")
    # Use an Azimuth so bodyType/powertrain are non-None → all 6 mirror fields are present.
    facts = e._derive_starting_facts(
        {"vehicleId": vin, "vin": vin, "make": e.CMS_MAKE, "model": "Azimuth",
         "year": Decimal("2024"), "purchaseDate": "2024-03-01"},
        vehicle_identity={"battery_pack_kwh": Decimal("100"), "in_service_date": "2024-03-01"},
    )

    # Attributes SET by _sf_client_update_params (CLIENT format), excluding startingFacts itself.
    params = e._sf_client_update_params(STAGE, vin, facts)
    client_attrs = set(params["ExpressionAttributeNames"].values()) - {"startingFacts"}

    # Attributes SET by write_starting_facts (resource format); capture via a fake table.
    captured: dict = {}

    class _FakeTable:
        def update_item(self, **kw):
            captured.update(kw)

    write_starting_facts(_FakeTable(), vin, facts)
    wsf_attrs = set((captured.get("ExpressionAttributeNames") or {}).values())

    assert client_attrs == wsf_attrs, (
        "enrollment's _sf_client_update_params and vehicle_starting_facts.write_starting_facts "
        "must mirror identical top-level fields (spec § D1 / S11). "
        f"client sets {sorted(client_attrs)!r}, write_starting_facts sets {sorted(wsf_attrs)!r}. "
        "Mutation: remove a mirror entry from _sf_client_update_params → client_attrs shrinks → fails."
    )


# ---------------------------------------------------------------------------
# N-W1: explicit vehicleType mapping in _sf_client_update_params, every lineup entry
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("model,expected_vt", [
    # sedan models
    ("Crestwind", "Sedan"),
    ("Azimuth",   "Sedan"),
    ("Mistral",   "Sedan"),
    # SUV models — "suv" → "SUV" not "Suv"
    ("Windrose",  "SUV"),
    ("Trailwind", "SUV"),
    # van model
    ("Zephyr",    "Van"),
    # pickup model
    ("Sirocco",   "Pickup"),
])
def test_sf_client_update_params_vehicle_type_every_lineup_entry(model: str, expected_vt: str) -> None:
    """_sf_client_update_params writes the correct vehicleType for every lineup model.

    N-W1: explicit mapping replaces _body.title() so "suv" → "SUV" not "Suv".
    Mutation: use body_type.title() → "Suv" for SUV models → fails.
    """
    import vehicle_starting_facts as vsf
    vin = _vin(1, "D")
    body_type = vsf._MODEL_BODY_TYPE[model]
    facts = e._derive_starting_facts(
        {"vehicleId": vin, "vin": vin, "make": e.CMS_MAKE, "model": model,
         "year": Decimal("2024"), "purchaseDate": "2024-03-01"},
        vehicle_identity={"battery_pack_kwh": Decimal("100"), "in_service_date": "2024-03-01"},
    )
    params = e._sf_client_update_params(STAGE, vin, facts)

    # _sf_client_update_params uses ":vt" for the vehicleType value.
    vt_entry = params.get("ExpressionAttributeValues", {}).get(":vt", {})
    actual_vt = vt_entry.get("S")

    assert actual_vt == expected_vt, (
        f"{model}: _sf_client_update_params must write vehicleType={expected_vt!r} "
        f"(bodyType={body_type!r}), got {actual_vt!r}. "
        f"Mutation: _body.title() → {body_type.title()!r} → fails."
    )


# ---------------------------------------------------------------------------
# ACTIVE-model check (spec 2026-12-07-retire-cms-fleet-model D2)
# M17-enroll: comment out require_active_model → must fail
# M-ver     : hardcode modelManifestVersion="99" → must fail
# ---------------------------------------------------------------------------


def test_retired_model_refuses_all_writes(tmp_path):
    """M17-enroll: RETIRED model → Refused (exit 2), zero DDB writes.

    _FakeManifestTableEnroll returns RETIRED for Azimuth.  FakeDdb.manifest says
    ACTIVE (for fetch_manifests' get_item), so only require_active_model can catch this.
    When require_active_model is commented out (M17-enroll mutant), fetch_manifests
    sees ACTIVE, planning proceeds, --apply triggers writes → len(writes) > 0 → FAIL.
    """
    w = World(tmp_path)
    # Fleets must be present so adp-dense can run
    assert w.run("--apply", "--phase", "fleets") == 0
    # Now try adp-dense with RETIRED Azimuth
    retired_table = _FakeManifestTableEnroll(retired={"MERIDIAN-AZIMUTH"})
    assert w.run("--apply", "--phase", "adp-dense",
                 model_manifest_table=retired_table) == 2
    # Only the fleet writes happened (before the manifest check runs for adp-dense).
    adp_writes = [c for c in w.ddb.calls if c[0] == "PutItem"
                  and c[1].get("TableName") in (T["vehicles"], T["enrollment"])]
    assert len(adp_writes) == 0, (
        "vehicle/enrollment writes must not happen when model is RETIRED")


def test_manifest_version_written_from_active_row(tmp_path):
    """M-ver: modelManifestVersion must come from the ACTIVE row's value, not '1'.

    FakeManifestTableEnroll returns version '7'.  FakeDdb.manifest (for fetch_manifests)
    also carries modelManifestVersion='7'.  Every written vehicle row must carry '7'.
    """
    w = World(tmp_path)
    assert w.run("--apply", "--phase", "fleets") == 0
    # FakeManifestTableEnroll default returns "7" for all ONBOARD models.
    # FakeDdb.manifest already has modelManifestVersion: {"S": "7"}.
    assert w.run("--apply", "--phase", "adp-dense") == 0
    for (_vid,), item in w.ddb.tables[T["vehicles"]].items():
        if "modelManifestName" in item:
            ver = item["modelManifestVersion"]["S"]
            assert ver == "7", (
                f"Expected modelManifestVersion='7' (from ACTIVE row), got {ver!r}; "
                "modelManifestVersion must not be hardcoded (spec 2026-12-07-retire-cms-fleet-model D2)")
            break  # one vehicle is enough to catch the mutant
