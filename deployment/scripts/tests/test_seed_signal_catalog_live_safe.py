# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""seed_signal_catalog.py keeps what other writers put in the catalogs.

issue: issues/2026-12-09-signal-catalog-seed-strips-live-fields/

MUSTs, each pinned below:
  F  --stage and --region required (env vars never fill them); a bad value exits 2 before boto3
  D  dry run is the default, installs the read-only guard first, and writes nothing
  S  signal rows: missing -> created as the snapshot item; drifted snapshot keys -> SET only those keys;
     attributes the snapshot lacks are kept; an equal row is not written
  C  OEM1 / contract signal rows and every event row are create-only: an existing row keeps every value
  R  after --apply every written row is read back (seed keys equal, live-only keys unchanged), else exit 3
  E  a scan or write failure exits 3 with a label; nothing is removed
  M  the Makefile runs it with --stage, --region and --apply

Mutants: issues/2026-12-09-signal-catalog-seed-strips-live-fields/mutate.py (each must turn a test red).
"""
from __future__ import annotations

import os
import re
import sys
from decimal import Decimal

import boto3
import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from moto import mock_aws

_SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import readonly_guard  # noqa: E402
import seed_signal_catalog as seed  # noqa: E402

STAGE = "test"
REGION = "us-west-2"
SIGNAL_TABLE, EVENT_TABLE = seed.table_names(STAGE)
_MAKEFILE = os.path.join(_SCRIPTS, "..", "Makefile")

_SNAPSHOT = seed.snapshot_items()
_EVENTS = {i["event_id"]: i for i in seed.event_items()}
# The live staging shape of the rows the seed must not undo (read 2026-12-09, prompt 122).
_P2_TIRE_JSON_FIELDS = ["tire_pressure_fl", "tire_pressure_fr", "tiresFLPressure", "tiresFRPressure"]
_HIGH_TEMP_JSON_FIELDS = ["engineTemp", "eng_temp", "powertrainEngineCoolantTemp"]


# ── fixtures ─────────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _uninstall_guard():
    """main() installs the process read-only guard on a dry run; remove it after each test."""
    yield
    readonly_guard._uninstall_process_guard_for_tests()
    if boto3.DEFAULT_SESSION is not None:
        try:
            boto3.DEFAULT_SESSION.events.unregister("before-call.*.*", unique_id="readonly-guard")
        except Exception:
            pass


@pytest.fixture
def ddb(monkeypatch):
    """moto DynamoDB with both catalog tables, keyed as data_processing_stack.py keys them."""
    monkeypatch.delenv("AWS_ENDPOINT_URL", raising=False)
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    with mock_aws():
        res = boto3.resource("dynamodb", region_name=REGION)
        res.create_table(
            TableName=SIGNAL_TABLE,
            KeySchema=[{"AttributeName": "signal_group", "KeyType": "HASH"},
                       {"AttributeName": "signal_name", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": "signal_group", "AttributeType": "S"},
                                  {"AttributeName": "signal_name", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        res.create_table(
            TableName=EVENT_TABLE,
            KeySchema=[{"AttributeName": "event_id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "event_id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        yield res


def _fill(res, signal_overrides=None, event_overrides=None):
    """Every row the seed writes, as live (optionally changed per key), via plain moto puts."""
    st, et = res.Table(SIGNAL_TABLE), res.Table(EVENT_TABLE)
    for item, _ in seed.signal_plan():
        key = (item["signal_group"], item["signal_name"])
        st.put_item(Item={**item, **((signal_overrides or {}).get(key, {}))})
    for eid, item in _EVENTS.items():
        et.put_item(Item={**item, **((event_overrides or {}).get(eid, {}))})


def _all(table, key):
    out, kw = {}, {}
    while True:
        r = table.scan(ConsistentRead=True, **kw)
        for i in r["Items"]:
            out[tuple(i[k] for k in key)] = i
        if "LastEvaluatedKey" not in r:
            return out
        kw["ExclusiveStartKey"] = r["LastEvaluatedKey"]


class _Wrap:
    """Delegates to a moto table and records each call: (method, kwargs)."""

    def __init__(self, inner, calls):
        self._inner, self.calls = inner, calls

    def scan(self, **kw):
        self.calls.append(("scan", kw))
        return self._inner.scan(**kw)

    def get_item(self, **kw):
        self.calls.append(("get_item", kw))
        return self._inner.get_item(**kw)

    def put_item(self, **kw):
        self.calls.append(("put_item", kw))
        return self._inner.put_item(**kw)

    def update_item(self, **kw):
        self.calls.append(("update_item", kw))
        return self._inner.update_item(**kw)


class _Res:
    """A resource whose tables are _Wrap(moto) (or a given class), recording table names."""

    def __init__(self, res, wrap=_Wrap):
        self._res, self._wrap, self.calls, self.names = res, wrap, [], []

    def Table(self, name):
        self.names.append(name)
        return self._wrap(self._res.Table(name), self.calls)


def _writes(calls):
    return [c for c in calls if c[0] in ("put_item", "update_item")]


def _session_for(res_wrapper):
    class _Session:
        def resource(self, service, **_kw):
            assert service == "dynamodb"
            return res_wrapper
    return _Session()


# ── F: flags ─────────────────────────────────────────────────────────────────

def _boom(*_a, **_k):
    raise AssertionError("boto3 touched before the flags were checked")


@pytest.mark.parametrize("argv", [[], ["--region", REGION], ["--stage", STAGE]])
def test_missing_flags_exit_2_even_with_env_vars(monkeypatch, capsys, argv):
    monkeypatch.setenv("DEPLOYMENT_STAGE", "staging")
    monkeypatch.setenv("AWS_REGION", "us-west-2")
    monkeypatch.setattr(seed.boto3, "Session", _boom)
    assert seed.main(argv) == 2
    err = capsys.readouterr().err
    assert "--stage" in err and "--region" in err


@pytest.mark.parametrize("argv", [
    ["--stage", "Staging", "--region", REGION],
    ["--stage", "", "--region", REGION],
    ["--stage", "a/b", "--region", REGION],
    ["--stage", STAGE, "--region", "uswest2"],
    ["--stage", STAGE, "--region", "us-west-2; rm"],
])
def test_bad_stage_or_region_exits_2(monkeypatch, argv):
    monkeypatch.setattr(seed.boto3, "Session", _boom)
    assert seed.main(argv) == 2


def test_dry_run_and_apply_together_is_refused():
    with pytest.raises(SystemExit) as e:
        seed.main(["--stage", STAGE, "--region", REGION, "--dry-run", "--apply"])
    assert e.value.code == 2


def test_importing_the_module_creates_no_session(monkeypatch):
    """Loads a fresh copy by path (other tests pop the module from sys.modules, so no reload)."""
    import importlib.util
    monkeypatch.setattr(boto3, "Session", _boom)
    monkeypatch.setattr(sys, "argv", ["x"])
    spec = importlib.util.spec_from_file_location("seed_signal_catalog_fresh", os.path.join(_SCRIPTS, "seed_signal_catalog.py"))
    fresh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fresh)
    assert len(fresh.EVENTS) == len(seed.EVENTS)


# ── D: dry run is the default and writes nothing ──────────────────────────────

def test_main_default_is_a_guarded_dry_run(ddb, monkeypatch):
    _fill(ddb, signal_overrides={("safety", "ABSFaultStatus"): {"description": "operator text"}})
    order = []
    real_install = readonly_guard.install_process_guard

    def _install():
        order.append("guard")
        real_install()

    monkeypatch.setattr(readonly_guard, "install_process_guard", _install)  # main() imports this module
    wrapper = _Res(ddb)

    def _session(**kw):
        order.append("session")
        assert kw == {"profile_name": None, "region_name": REGION}
        return _session_for(wrapper)

    monkeypatch.setattr(seed.boto3, "Session", _session)
    assert seed.main(["--stage", STAGE, "--region", REGION]) == 0
    assert order == ["guard", "session"]
    assert wrapper.names == [SIGNAL_TABLE, EVENT_TABLE]
    assert _writes(wrapper.calls) == []
    row = ddb.Table(SIGNAL_TABLE).get_item(Key={"signal_group": "safety", "signal_name": "ABSFaultStatus"})["Item"]
    assert row["description"] == "operator text"


def test_dry_run_write_attempt_is_refused_by_the_guard(ddb, monkeypatch, capsys):
    """Even if the dry-run branch were lost, main()'s guard refuses the write (exit 3)."""
    _fill(ddb, signal_overrides={("safety", "ABSFaultStatus"): {"description": "operator text"}})
    real_seed_table = seed.seed_table
    monkeypatch.setattr(seed, "seed_table", lambda t, n, p, k, dry_run: real_seed_table(t, n, p, k, False))
    monkeypatch.setattr(seed.boto3, "Session", lambda **kw: _session_for(_Res(ddb)))
    assert seed.main(["--stage", STAGE, "--region", REGION, "--dry-run"]) == 3
    assert "write failed" in capsys.readouterr().err
    row = ddb.Table(SIGNAL_TABLE).get_item(Key={"signal_group": "safety", "signal_name": "ABSFaultStatus"})["Item"]
    assert row["description"] == "operator text"


def test_dry_run_on_empty_tables_lists_creates_and_writes_nothing(ddb, capsys):
    wrapper = _Res(ddb)
    assert seed.seed(STAGE, REGION, dry_run=True, _resource=wrapper) == 0
    out = capsys.readouterr().out
    assert _writes(wrapper.calls) == []
    assert f"{len(seed.signal_plan())} create" in out and f"{len(_EVENTS)} create" in out
    assert ddb.Table(SIGNAL_TABLE).scan()["Count"] == 0


# ── S: signal rows ───────────────────────────────────────────────────────────

def test_apply_on_empty_tables_creates_exactly_the_seed_items(ddb):
    assert seed.seed(STAGE, REGION, dry_run=False, _resource=ddb) == 0
    live = _all(ddb.Table(SIGNAL_TABLE), seed.SIGNAL_KEY)
    plan = {(i["signal_group"], i["signal_name"]): i for i, _ in seed.signal_plan()}
    assert live == plan
    assert _all(ddb.Table(EVENT_TABLE), seed.EVENT_KEY) == {(k,): v for k, v in _EVENTS.items()}


def test_snapshot_numbers_are_written_as_numbers():
    assert any("actuator" in i for i in _SNAPSHOT), "snapshot has rows with a nested actuator map"
    for i in _SNAPSHOT:
        for k in ("signal_id", "min_value", "max_value", "cycle_ms"):
            if k in i:
                assert isinstance(i[k], Decimal), (i["signal_name"], k)

    def _no_float(v):
        if isinstance(v, dict):
            return all(_no_float(x) for x in v.values())
        if isinstance(v, list):
            return all(_no_float(x) for x in v)
        return not isinstance(v, float) and (isinstance(v, bool) or not isinstance(v, int))

    assert all(_no_float(i) for i in _SNAPSHOT)


def test_nested_and_float_numbers_become_decimals(tmp_path):
    """boto3 refuses floats; today's snapshot nests only strings, so pin the conversion on a synthetic one."""
    p = tmp_path / "snap.json"
    p.write_text('[{"signal_group": "g", "signal_name": "n", "signal_id": "5007", "scale": 0.1, "enabled": true,'
                 ' "actuator": {"responseTimeout": 3000, "steps": [1, 0.1], "on": false}, "unit": null}]')
    [item] = seed.snapshot_items(str(p))
    assert item == {"signal_group": "g", "signal_name": "n", "signal_id": Decimal("5007"), "scale": Decimal("0.1"),
                    "enabled": True, "actuator": {"responseTimeout": Decimal("3000"),
                                                  "steps": [Decimal("1"), Decimal("0.1")], "on": False}}
    assert item["enabled"] is True and item["actuator"]["on"] is False
    for v in (item["scale"], item["actuator"]["responseTimeout"], *item["actuator"]["steps"]):
        assert type(v) is Decimal, v


def test_drifted_snapshot_key_is_set_and_live_only_attributes_are_kept(ddb):
    key = ("safety", "ABSFaultStatus")
    _fill(ddb, signal_overrides={key: {"description": "operator text", "models": ["MERIDIAN-AZIMUTH"],
                                        "applicableModelsUpdatedAt": "2026-12-09T00:00:00Z"}})
    before = _all(ddb.Table(SIGNAL_TABLE), seed.SIGNAL_KEY)
    wrapper = _Res(ddb)
    assert seed.seed(STAGE, REGION, dry_run=False, _resource=wrapper) == 0
    after = _all(ddb.Table(SIGNAL_TABLE), seed.SIGNAL_KEY)
    want = next(i for i in _SNAPSHOT if (i["signal_group"], i["signal_name"]) == key)
    assert after[key]["description"] == want["description"]
    assert after[key]["models"] == ["MERIDIAN-AZIMUTH"]
    assert after[key]["applicableModelsUpdatedAt"] == "2026-12-09T00:00:00Z"
    assert {k: v for k, v in after[key].items() if k != "description"} == \
        {k: v for k, v in before[key].items() if k != "description"}
    # every other row unchanged, and exactly one write: an UpdateItem SET of description alone
    assert {k: v for k, v in after.items() if k != key} == {k: v for k, v in before.items() if k != key}
    writes = _writes(wrapper.calls)
    assert len(writes) == 1 and writes[0][0] == "update_item"
    kw = writes[0][1]
    assert kw["UpdateExpression"] == "SET #k0 = :s0"
    assert kw["ExpressionAttributeNames"] == {"#pk": "signal_group", "#k0": "description"}
    assert kw["ConditionExpression"] == "attribute_exists(#pk)"
    assert kw["Key"] == {"signal_group": "safety", "signal_name": "ABSFaultStatus"}
    assert "REMOVE" not in kw["UpdateExpression"]


def test_equal_tables_are_not_written(ddb):
    _fill(ddb)
    wrapper = _Res(ddb)
    assert seed.seed(STAGE, REGION, dry_run=False, _resource=wrapper) == 0
    assert _writes(wrapper.calls) == []


def test_missing_snapshot_row_is_created_with_a_condition(ddb):
    _fill(ddb)
    key = {"signal_group": "safety", "signal_name": "ABSFaultStatus"}
    ddb.Table(SIGNAL_TABLE).delete_item(Key=key)
    wrapper = _Res(ddb)
    assert seed.seed(STAGE, REGION, dry_run=False, _resource=wrapper) == 0
    writes = _writes(wrapper.calls)
    assert [w[0] for w in writes] == ["put_item"]
    assert writes[0][1]["ConditionExpression"] == "attribute_not_exists(#pk)"
    want = next(i for i in _SNAPSHOT if i["signal_name"] == "ABSFaultStatus" and i["signal_group"] == "safety")
    assert ddb.Table(SIGNAL_TABLE).get_item(Key=key)["Item"] == want


def test_every_scan_page_is_read_consistently(ddb, capsys):
    """A first-page-only read would call existing rows missing; Limit forces many pages."""
    _fill(ddb)

    class _Paged(_Wrap):
        def scan(self, **kw):
            assert kw.get("ConsistentRead") is True
            return super().scan(Limit=7, **kw)

    wrapper = _Res(ddb, wrap=_Paged)
    assert seed.seed(STAGE, REGION, dry_run=True, _resource=wrapper) == 0
    out = capsys.readouterr().out
    assert sum(1 for c in wrapper.calls if c[0] == "scan") > 50
    assert "  create " not in out
    assert re.search(r"DRY RUN cms-test-signal-catalog: 0 create, 0 update, 0 differs, \d+ unchanged", out)


# ── C: create-only rows keep every live value ────────────────────────────────

def _live_event_overrides():
    return {
        "maintenance.tire_pressure": {"json_fields": _P2_TIRE_JSON_FIELDS},
        "maintenance.high_engine_temp": {"json_fields": _HIGH_TEMP_JSON_FIELDS},
        # A live row tuned away from the seed (here the pre-VSS 6.1 g form; the seed's VSS row is "<" -3.9 m/s²).
        "safety.harsh_braking": {"threshold_operator": ">", "threshold_value": Decimal("0.3"),
                                 "condition_type": "simple", "json_fields": ["deceleration"]},
        "safety.lane_departure": {"threshold_operator": "=", "threshold_value": Decimal("1"),
                                  "condition_type": "simple", "json_fields": ["lane_departure"]},
        "maintenance.brake_wear": {"applicableModels": ["MERIDIAN-TRAILWIND"]},
    }


def test_event_rows_keep_every_live_value(ddb, capsys):
    _fill(ddb, event_overrides=_live_event_overrides())
    before = _all(ddb.Table(EVENT_TABLE), seed.EVENT_KEY)
    wrapper = _Res(ddb)
    assert seed.seed(STAGE, REGION, dry_run=False, _resource=wrapper) == 0
    assert _all(ddb.Table(EVENT_TABLE), seed.EVENT_KEY) == before
    assert _writes(wrapper.calls) == []
    out = capsys.readouterr().out
    assert "differs safety.harsh_braking keys=['threshold_operator', 'threshold_value'] (live kept)" in out
    assert "unchanged maintenance.tire_pressure  (keeping live-only: json_fields)" in out
    assert "unchanged maintenance.high_engine_temp  (keeping live-only: json_fields)" in out


def test_event_row_missing_a_seed_key_is_not_filled_in(ddb):
    """A removed dtc_code (dedup_dtc_catalog.py) must not come back on an existing row."""
    _fill(ddb)
    et = ddb.Table(EVENT_TABLE)
    et.update_item(Key={"event_id": "maintenance.brake_wear"}, UpdateExpression="REMOVE dtc_code")
    assert seed.seed(STAGE, REGION, dry_run=False, _resource=ddb) == 0
    assert "dtc_code" not in et.get_item(Key={"event_id": "maintenance.brake_wear"})["Item"]


def test_missing_event_row_is_created_with_the_engine_tag(ddb):
    _fill(ddb)
    et = ddb.Table(EVENT_TABLE)
    et.delete_item(Key={"event_id": "maintenance.low_fuel"})
    assert seed.seed(STAGE, REGION, dry_run=False, _resource=ddb) == 0
    row = et.get_item(Key={"event_id": "maintenance.low_fuel"})["Item"]
    assert row == _EVENTS["maintenance.low_fuel"] and row["requires_engine"] is True


def test_oem1_and_contract_rows_are_create_only(ddb):
    oem1 = ("core_telemetry", "EngineOilTemp")
    assert oem1 not in {(i["signal_group"], i["signal_name"]) for i in _SNAPSHOT}
    _fill(ddb, signal_overrides={oem1: {"description": "edited live", "unit": "celsius"}})
    assert seed.seed(STAGE, REGION, dry_run=False, _resource=ddb) == 0
    row = ddb.Table(SIGNAL_TABLE).get_item(Key=dict(zip(seed.SIGNAL_KEY, oem1)))["Item"]
    assert row["description"] == "edited live" and row["unit"] == "celsius"
    flags = {(i["signal_group"], i["signal_name"]): u for i, u in seed.signal_plan()}
    assert flags[oem1] is False
    assert all(flags[(i["signal_group"], i["signal_name"])] is True for i in _SNAPSHOT)
    assert len(flags) == len(seed.signal_plan()), "a composite key appears once"


def test_create_race_on_an_event_row_keeps_the_winner(ddb):
    """The row appears between the scan and the put: the put is refused and the row is kept."""
    winner = {**_EVENTS["maintenance.low_fuel"], "json_fields": ["fuel_level"]}

    class _Racing(_Wrap):
        def put_item(self, **kw):
            if kw["Item"].get("event_id") == "maintenance.low_fuel":
                self._inner.put_item(Item=winner)
            return super().put_item(**kw)

    assert seed.seed(STAGE, REGION, dry_run=False, _resource=_Res(ddb, wrap=_Racing)) == 0
    assert ddb.Table(EVENT_TABLE).get_item(Key={"event_id": "maintenance.low_fuel"})["Item"] == winner


def test_create_race_on_a_snapshot_row_updates_only_drifted_keys(ddb):
    key = {"signal_group": "safety", "signal_name": "ABSFaultStatus"}
    want = next(i for i in _SNAPSHOT if i["signal_name"] == "ABSFaultStatus" and i["signal_group"] == "safety")
    winner = {**want, "description": "racer", "models": ["MERIDIAN-AZIMUTH"]}

    class _Racing(_Wrap):
        def put_item(self, **kw):
            if kw["Item"].get("signal_name") == "ABSFaultStatus":
                self._inner.put_item(Item=winner)
            return super().put_item(**kw)

    assert seed.seed(STAGE, REGION, dry_run=False, _resource=_Res(ddb, wrap=_Racing)) == 0
    assert ddb.Table(SIGNAL_TABLE).get_item(Key=key)["Item"] == {**want, "models": ["MERIDIAN-AZIMUTH"]}


# ── R: read-back ─────────────────────────────────────────────────────────────

def test_a_write_that_did_not_land_exits_3(ddb, capsys):
    _fill(ddb, signal_overrides={("safety", "ABSFaultStatus"): {"description": "operator text"}})

    class _Drops(_Wrap):
        def update_item(self, **kw):
            self.calls.append(("update_item", kw))
            return {}

    assert seed.seed(STAGE, REGION, dry_run=False, _resource=_Res(ddb, wrap=_Drops)) == 3
    assert "read-back expected" in capsys.readouterr().err


def test_a_write_that_changed_a_live_only_attribute_exits_3(ddb, capsys):
    key = ("safety", "ABSFaultStatus")
    _fill(ddb, signal_overrides={key: {"description": "operator text", "models": ["MERIDIAN-AZIMUTH"]}})

    class _Clobbers(_Wrap):
        def update_item(self, **kw):
            out = super().update_item(**kw)
            self._inner.update_item(Key=kw["Key"], UpdateExpression="REMOVE models")
            return out

    assert seed.seed(STAGE, REGION, dry_run=False, _resource=_Res(ddb, wrap=_Clobbers)) == 3
    assert "live-only field changed" in capsys.readouterr().err


# ── E: failures ──────────────────────────────────────────────────────────────

def test_scan_failure_exits_3_labelled_and_writes_nothing(ddb, capsys):
    class _NoScan(_Wrap):
        def scan(self, **kw):
            raise EndpointConnectionError(endpoint_url="http://127.0.0.1:1")

    wrapper = _Res(ddb, wrap=_NoScan)
    assert seed.seed(STAGE, REGION, dry_run=False, _resource=wrapper) == 3
    assert "read failed" in capsys.readouterr().err
    assert _writes(wrapper.calls) == []


def test_a_failed_write_exits_3_and_the_other_rows_still_run(ddb, capsys):
    _fill(ddb, signal_overrides={("safety", "ABSFaultStatus"): {"description": "a"},
                                 ("chassis", "TrailerBrakeStatus"): {"description": "b"}})

    class _OneFails(_Wrap):
        def update_item(self, **kw):
            if kw["Key"]["signal_name"] == "ABSFaultStatus":
                raise ClientError({"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "x"}},
                                  "UpdateItem")
            return super().update_item(**kw)

    assert seed.seed(STAGE, REGION, dry_run=False, _resource=_Res(ddb, wrap=_OneFails)) == 3
    assert "safety/ABSFaultStatus: write failed" in capsys.readouterr().err
    row = ddb.Table(SIGNAL_TABLE).get_item(Key={"signal_group": "chassis", "signal_name": "TrailerBrakeStatus"})["Item"]
    assert row["description"] != "b"


def test_no_write_ever_removes_an_attribute():
    src = open(os.path.join(_SCRIPTS, "seed_signal_catalog.py")).read()
    assert "REMOVE" not in src and "delete_item" not in src and "batch_writer" not in src


# ── M: the Makefile calls ────────────────────────────────────────────────────

def test_makefile_runs_the_seed_stage_and_region_explicit_with_apply():
    lines = [ln for ln in open(_MAKEFILE).read().splitlines() if "seed_signal_catalog.py" in ln and "python" in ln]
    assert len(lines) == 2, lines
    for ln in lines:
        assert "--stage $(DEPLOYMENT_STAGE)" in ln and "--region $(AWS_REGION)" in ln and "--apply" in ln, ln
