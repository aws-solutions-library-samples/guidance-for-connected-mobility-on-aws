# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The seeded critical-event rows are on VSS 6.1 IDs and units (VSS spec T3.10, review p185 c1 S5, review p243 c1 W3).

``seed_critical_events.ROWS`` must be exactly ``PRE_VSS_ROWS`` converted by ``vss_convert_critical_rules`` (the
converter that rewrote staging's stored rows at D7 step 4.7), so that:

* a fresh deploy (VSS catalog from the start, T3.7) passes the seed's unit check;
* ``--disable`` against the converted stored rows writes ``enabled=false`` at stored version + 1 (it refused at the
  unit check while ``ROWS`` were PSI/°F).

Mutants and the tests that catch them:
  (a) one ROWS input left in PSI                      -> test_rows_pass_the_unit_check_against_the_catalog_seed,
                                                         test_rows_are_pre_vss_rows_converted
  (b) one ROWS threshold edited by hand               -> test_rows_are_pre_vss_rows_converted
  (c) a retired ID (67) left in a ROWS condition      -> test_no_retired_id_in_rows, test_rows_are_pre_vss_rows_converted
  (d) ROWS = PRE_VSS_ROWS (the pre-T3.10 seed)        -> test_fresh_deploy_apply_against_the_vss_catalog,
                                                         test_disable_against_converted_stored_rows
  (e) seed-rows.json not regenerated                  -> test_committed_export_is_rows
  (f) the seed's put_item without float -> Decimal   -> test_fresh_deploy_apply_against_the_vss_catalog (the
                                                         resource API refuses the converted rows' floats)
"""
from __future__ import annotations

import copy
import json
import os
import re
import sys

import boto3
import pytest
from moto import mock_aws

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))
import seed_critical_events as sut  # noqa: E402
import vss_convert_critical_rules as conv  # noqa: E402

_REPO = os.path.abspath(os.path.join(_HERE, "..", "..", ".."))
_SEED_ROWS_JSON = os.path.join(_REPO, "modules", "flink", "src", "test", "resources", "critical-events", "rules",
                               "seed-rows.json")
STAGE, REGION = "staging", "us-west-2"
RULES_TABLE = f"cms-{STAGE}-critical-event-rules"
CATALOG_TABLE = f"cms-{STAGE}-signal-catalog"
_SIGNAL_RE = re.compile(r"signal\((\d+)\)")


def _seed_units() -> dict:
    """{signal_id: unit} from the shipped VSS catalog seed; an ID with two different units is a seed bug."""
    out = {}
    for sid, units in conv.load_seed_units().items():
        assert len(units) == 1, f"signal {sid} has several units in the catalog seed: {sorted(units)}"
        out[sid] = next(iter(units))
    return out


def _input_ids(rows) -> set:
    return {int(i["signal_id"]) for r in rows for i in sut._all_inputs(r)}


@pytest.fixture(autouse=True)
def _creds(monkeypatch):
    for k in list(os.environ):
        if k.startswith("AWS_"):
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "x")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "x")
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)


# ── content ────────────────────────────────────────────────────────────────────

def _stage2b_ids() -> set:
    return {eid for eid, stage in sut.ROW_STAGES.items() if stage == "2b"}


def _rows_without_2b_additions():
    """ROWS minus stage 2b's additions (T6.5b): the 2b rows (VSS-only, no PRE_VSS_ROWS form) dropped, and on each
    earlier row carrying car_form (the converter refuses car_form, so it is written in VSS units here) car_form
    removed and rule_version back by one. T7.5d: the four 2a rows whose car_form was added (+1) and then removed (+1)
    go back by two."""
    out = []
    for r in sut.ROWS:
        if r["event_id"] in _stage2b_ids():
            continue
        if "car_form" in r:
            # Geofencing T7.2: vehicle_moved's car trigger brought its inputs with it (VSS units, ROWS only).
            drop = ("car_form", "inputs") if r.get("family") == "geofence" else ("car_form",)
            r = {k: v for k, v in r.items() if k not in drop}
            # vehicle_moved jumped to MOVED_SEED_VERSION (above staging's stored 11), not +1: reset it to its
            # converted PRE_VSS_ROWS version, MOVED_PRE_CAR_VERSION.
            r["rule_version"] = (MOVED_PRE_CAR_VERSION if r["event_id"] == "critical_event.vehicle_moved"
                                 else r["rule_version"] - 1)
        elif r["event_id"] in CAR_FORM_REMOVED_2A:
            r = {**r, "rule_version": r["rule_version"] - 2}
        out.append(r)
    return out


# Stage 2a rows whose car_form T6.5b added and T7.5d removed (it could never confirm within the compiler's
# post-trigger limit; tests/test_car_trigger_confirmable.py keeps the evidence). Each carries two version bumps.
# vehicle_moved's version before its car trigger (T7.2) and the version the trigger shipped at; see
# test_moved_car_row_pinned.
MOVED_PRE_CAR_VERSION = 1
MOVED_SEED_VERSION = 19  # 12: car trigger (staging held 11); 19: 1 s interval (staging held 18, prompt 453)

CAR_FORM_REMOVED_2A = {"critical_event.ev_battery_heating_fast", "critical_event.drive_overheat_motor",
                       "critical_event.drive_overheat_transmission", "critical_event.charging_system_failed"}


def test_rows_are_pre_vss_rows_converted():
    """Mutant: a car_form row's rule_version not bumped (the seed would skip it at the stored version) -> fails."""
    want = [conv.convert_row(r, conv.load_retired(), conv.load_conversions(), conv.load_seed_units())
            for r in sut.PRE_VSS_ROWS]
    assert _rows_without_2b_additions() == want


def test_stage2b_rows_sit_after_2a_and_before_geofence():
    ids = [r["event_id"] for r in sut.ROWS]
    b = [i for i, e in enumerate(ids) if e in _stage2b_ids()]
    assert len(b) == 5 and b == list(range(b[0], b[0] + 5))
    assert ids[b[0] - 1] == "critical_event.dead_12v_parked"
    assert all(sut.ROWS[i].get("family") == "geofence" for i in range(b[-1] + 1, len(ids)))


def test_rows_pass_the_unit_check_against_the_catalog_seed():
    units = _seed_units()
    assert sut.check_units(sut.ROWS, units) == []
    # The check is not vacuous: the pre-VSS rows and one PSI input are refused.
    assert sut.check_units(sut.PRE_VSS_ROWS, units)
    bad = copy.deepcopy(sut.ROWS)
    bad[0]["inputs"][0]["unit"] = "PSI"
    assert any("unit mismatch" in e for e in sut.check_units(bad, units))


def test_no_retired_id_in_rows():
    retired = set(conv.load_retired())
    text = json.dumps(sut.ROWS)
    assert not ({int(x) for x in _SIGNAL_RE.findall(text)} & retired)
    assert not (_input_ids(sut.ROWS) & retired)


def test_rows_enabled_false_and_same_ids_as_pre_vss():
    assert all(r["enabled"] is False for r in sut.ROWS)
    assert [r["event_id"] for r in _rows_without_2b_additions()] == [r["event_id"] for r in sut.PRE_VSS_ROWS]
    assert set(sut.ROW_STAGES) == {r["event_id"] for r in sut.ROWS}


def test_committed_export_is_rows():
    with open(_SEED_ROWS_JSON, encoding="utf-8") as fh:
        assert json.load(fh) == json.loads(json.dumps(sut.ROWS, ensure_ascii=False))


def test_alert_codes_known():
    assert sut.check_alert_codes(sut.ROWS, sut.load_evt_codes()) == []


# ── against tables ─────────────────────────────────────────────────────────────

def _make_tables(ddb):
    for name, pk, t in [(RULES_TABLE, "event_id", "S"), (CATALOG_TABLE, "signal_id", "N")]:
        ddb.create_table(TableName=name, KeySchema=[{"AttributeName": pk, "KeyType": "HASH"}],
                         AttributeDefinitions=[{"AttributeName": pk, "AttributeType": t}],
                         BillingMode="PAY_PER_REQUEST")


def _seed_vss_catalog(ddb):
    units = _seed_units()
    for sid in sorted(_input_ids(sut.ROWS)):
        ddb.put_item(TableName=CATALOG_TABLE, Item={"signal_id": {"N": str(sid)}, "unit": {"S": units[sid]}})


def _items(ddb) -> dict:
    return {i["event_id"]["S"]: i for i in ddb.scan(TableName=RULES_TABLE)["Items"]}


@mock_aws()
def test_fresh_deploy_apply_against_the_vss_catalog():
    """T3.7's fresh deploy: an empty rules table and a VSS catalog; the seed writes all 23 rows (18 + 5 stage 2b)."""
    ddb = boto3.client("dynamodb", region_name=REGION)
    _make_tables(ddb)
    _seed_vss_catalog(ddb)
    assert sut.run(stage=STAGE, region=REGION, apply=True, base_session=boto3.Session(region_name=REGION)) == 0
    items = _items(ddb)
    assert set(items) == {r["event_id"] for r in sut.ROWS}
    assert items["critical_event.tire_fast_leak"]["inputs"]["L"][0]["M"]["unit"]["S"] == "kPa"


def _store_converted_enabled(ddb, bump=3):
    """Staging after D7 step 4.7: the converted rows stored, enabled, at versions above the seed's."""
    session = boto3.Session(region_name=REGION)
    table = session.resource("dynamodb", region_name=REGION).Table(RULES_TABLE)
    for r in sut.ROWS:
        table.put_item(Item=sut._to_ddb({**r, "enabled": True, "rule_version": r["rule_version"] + bump}))
    return session


@mock_aws()
def test_disable_against_converted_stored_rows():
    """--disable stranded writes enabled=false at stored+1 and leaves every other row as stored."""
    ddb = boto3.client("dynamodb", region_name=REGION)
    _make_tables(ddb)
    _seed_vss_catalog(ddb)
    session = _store_converted_enabled(ddb)
    before = _items(ddb)
    eid = "critical_event.stranded"
    rc = sut.run(stage=STAGE, region=REGION, apply=True, disable_ids=frozenset({eid}), base_session=session)
    assert rc == 0
    after = _items(ddb)
    assert after[eid]["enabled"]["BOOL"] is False
    assert int(after[eid]["rule_version"]["N"]) == int(before[eid]["rule_version"]["N"]) + 1
    assert {k: v for k, v in after.items() if k != eid} == {k: v for k, v in before.items() if k != eid}


@mock_aws()
def test_disable_with_pre_vss_rows_refused_before(monkeypatch, capsys):
    """The defect this file fixes: with PRE_VSS_ROWS the same --disable stops at the unit check (exit 1)."""
    ddb = boto3.client("dynamodb", region_name=REGION)
    _make_tables(ddb)
    _seed_vss_catalog(ddb)
    session = _store_converted_enabled(ddb)
    monkeypatch.setattr(sut, "ROWS", sut.PRE_VSS_ROWS)
    rc = sut.run(stage=STAGE, region=REGION, apply=True,
                 disable_ids=frozenset({"critical_event.stranded"}), base_session=session)
    assert rc == 1
    assert "unit check failed" in capsys.readouterr().err


@mock_aws()
def test_plain_apply_against_converted_stored_rows_writes_nothing(capsys):
    """A plain run against the stored converted rows plans no write and no disable."""
    ddb = boto3.client("dynamodb", region_name=REGION)
    _make_tables(ddb)
    _seed_vss_catalog(ddb)
    session = _store_converted_enabled(ddb)
    before = _items(ddb)
    assert sut.run(stage=STAGE, region=REGION, apply=True, base_session=session) == 0
    assert _items(ddb) == before
    assert "REFUSE" not in capsys.readouterr().out


def test_prd_stage_apply_needs_confirm_prod(capsys):
    """Security review p286 c1 S3: `prd` is prod for the seeder too (as for the aligner)."""
    rc = sut.run(stage="prd", region=REGION, apply=True, base_session=object())
    assert rc == 1
    assert "--confirm-prod" in capsys.readouterr().err


@mock_aws()
def test_upgrade_plain_apply_never_disables_stored_enabled_pre_vss_rows(capsys):
    """Security review p286 c1 S5: the v0.5.x -> v0.6.0 shape. Stored PRE_VSS_ROWS enabled at their versions; a plain
    --apply of the VSS ROWS (each at a higher version) must refuse and write nothing, not turn the P0 rules off."""
    ddb = boto3.client("dynamodb", region_name=REGION)
    _make_tables(ddb)
    _seed_vss_catalog(ddb)
    session = boto3.Session(region_name=REGION)
    table = session.resource("dynamodb", region_name=REGION).Table(RULES_TABLE)
    for r in sut.PRE_VSS_ROWS[:3]:
        table.put_item(Item=sut._to_ddb({**r, "enabled": True}))
    before = _items(ddb)
    assert sut.run(stage=STAGE, region=REGION, apply=True, base_session=session) == 1
    assert "would be written disabled" in capsys.readouterr().err
    assert _items(ddb) == before


# ── stage 2b rows and car forms (critical events stage 2 T6.5b) ────────────────

_CAR_TERM = re.compile(r"(?:last_window_(?:min|max|avg)\()?signal\((\d+)\)(?:, \d+\))? (>=|<=|==|<|>) (-?[\d.]+)$")
_OPS = {">=": float.__ge__, "<=": float.__le__, "==": float.__eq__, "<": float.__lt__, ">": float.__gt__}
# Normal readings of every car_form input, VSS units: a healthy car driving, and one parked with the engine off.
_HEALTHY_DRIVING = {1407: 0.0, 66: 60.0, 56: 2000.0, 60: 1.0, 1401: 0.2, 196: 240.0, 199: 240.0, 202: 240.0,
                    205: 240.0}
_HEALTHY_PARKED = {**_HEALTHY_DRIVING, 66: 0.0, 56: 0.0, 60: 0.0, 1401: 0.0}


def _eval_car(cond: str, reading: dict) -> bool:
    """car_form conditions are flat AND/OR chains of `signal(N) op number` or `last_window_min|max|avg(signal(N),
    W) op number` (AND binds tighter). *reading* is held, so a window term reads it as signal(N); the window
    semantics are tests/test_car_trigger_confirmable.py's."""
    def term(t):
        m = _CAR_TERM.match(t.strip())
        assert m, f"unparsed car term {t!r}"
        return _OPS[m.group(2)](float(reading[int(m.group(1))]), float(m.group(3)))
    return any(all(term(t) for t in g.split(" AND ")) for g in cond.split(" OR "))


def _car_rows():
    """Critical-event car rows (the geofence family's vehicle_moved car row has its own tests below)."""
    return [r for r in sut.ROWS if "car_form" in r and r.get("family") != "geofence"]


def test_car_rows_are_the_expected_ones():
    # T7.5d removed the four 2a car_forms (never confirm within the compiler's post-trigger limit).
    assert [r["event_id"] for r in _car_rows()] == [
        "critical_event.crash_stopped", "critical_event.tire_blowout", "critical_event.wheel_vibration_severe",
        "critical_event.engine_stalled_moving"]
    assert all(r["rule_type"] == "condition" for r in _car_rows())


@pytest.mark.parametrize("reading", [_HEALTHY_DRIVING, _HEALTHY_PARKED], ids=["driving", "parked"])
def test_car_condition_false_on_a_healthy_reading_of_every_input(reading):
    """A car condition must be false on a healthy reading of every input's normal value (else every healthy car
    triggers). Mutant M1: crash_stopped car_form `== 1` -> `== 0` -> true on every healthy car -> fails."""
    for r in _car_rows():
        cond = r["car_form"]["condition"]
        assert set(int(x) for x in _SIGNAL_RE.findall(cond)) <= set(reading), r["event_id"]
        assert _eval_car(cond, reading) is False, f"{r['event_id']}: {cond} true on {reading}"


def test_car_condition_true_on_the_event_it_triggers_for():
    """Not vacuous: each car condition is true on a reading of its event (levels that stay true while it lasts)."""
    d = _HEALTHY_DRIVING
    events = {
        "critical_event.crash_stopped": {**_HEALTHY_PARKED, 1407: 1.0},
        "critical_event.tire_blowout": {**d, 202: 40.0},
        "critical_event.wheel_vibration_severe": {**d, 1401: 1.4},
        "critical_event.engine_stalled_moving": {**d, 56: 0.0},
    }
    for r in _car_rows():
        assert _eval_car(r["car_form"]["condition"], events[r["event_id"]]) is True, r["event_id"]


def test_p0_car_forms_are_levels_not_spikes():
    """T6.5 Constraints (decision 64): a P0 car condition stays true while the problem lasts, so an edge FWE holds
    inside minimumIntervalMs still fires after it. A level over the last window (`last_window_min/max/avg(...) op
    x`, review g6a cycle 2 W1/W2) stays true while the level holds; a change between windows (`prev_last_window_*`,
    a difference) is a spike and is refused here."""
    for r in _car_rows():
        if r["severity_hint"] == "P0":
            cond = r["car_form"]["condition"]
            assert "prev_" not in cond and " - " not in cond, r["event_id"]
            for g in cond.split(" OR "):
                for t in g.split(" AND "):
                    assert _CAR_TERM.match(t.strip()), (r["event_id"], t)


# event_id: (rule_type, alert_code, alert_group, powertrains, input IDs, has car_form)
_STAGE2B = {
    "critical_event.crash_stopped": ("condition", "EVT_CRASH_STOPPED", "crash", None, [1407, 66], True),
    "critical_event.crash_silent": ("absence", "EVT_CRASH_STOPPED", "crash", None, [1407], False),
    "critical_event.tire_blowout": ("condition", "EVT_TIRE_BLOWOUT", "tire:{label}", None,
                                    [196, 199, 202, 205, 1401], True),  # car_form since 1401 is on frame 460 (B2)
    "critical_event.wheel_vibration_severe": ("condition", "EVT_WHEEL_VIBRATION", None, None, [1401, 66], True),
    "critical_event.engine_stalled_moving": ("condition", "EVT_ENGINE_STALLED", None, ["ICE"], [56, 66, 60], True),
}


def test_stage2b_rows_pinned():
    """Mutants: a 2b row enabled (M2, also test_rows_enabled_false_and_same_ids_as_pre_vss); tire_blowout without
    alert_group (M3); crash_silent absence_ms changed; a 2b row tagged stage 1."""
    rows = {r["event_id"]: r for r in sut.ROWS}
    assert {e for e, s in sut.ROW_STAGES.items() if s == "2b"} == set(_STAGE2B)
    assert not set(_STAGE2B) & sut.enable_all_ids(sut.ROWS)
    for eid, (rtype, code, group, pts, ids, car) in _STAGE2B.items():
        r = rows[eid]
        assert (r["rule_type"], r["alert_code"], r["severity_hint"], r["kind"], r["rule_version"]) == (
            rtype, code, "P0", "event", 1), eid
        assert r["enabled"] is False, eid
        assert r.get("alert_group") == group, eid
        assert r.get("powertrains") == pts, eid
        assert [i["signal_id"] for i in r["inputs"]] == ids, eid
        assert ("car_form" in r) is car, eid
    assert rows["critical_event.crash_silent"]["absence_ms"] == 30000
    assert [a["label"] for a in rows["critical_event.tire_blowout"]["any_of"]] == ["FL", "FR", "RL", "RR"]
    # Review g6a cycle 2 W1/W2/S1 (tests/test_car_trigger_confirmable.py proves each confirmable on its upload).
    assert rows["critical_event.tire_blowout"]["car_form"] == {
        "condition": " OR ".join(f"last_window_max(signal({p}), 3000) < 100" for p in (196, 199, 202, 205)),
        "sample_interval_ms": {"196": 500, "199": 500, "202": 500, "205": 500}}  # cycle 3 W1: below the 1000 ms frame
    # Cycle 3 W2: a full deflation reads 0 kPa, so the blowout row's pressure inputs accept it; other rows keep 6.89.
    tire_in = {i["signal_id"]: i for i in rows["critical_event.tire_blowout"]["inputs"]}
    assert [(tire_in[p]["valid_min"], tire_in[p]["valid_max"]) for p in (196, 199, 202, 205)] == [(0, 551.58)] * 4
    other_kpa = [i["valid_min"] for eid, r in rows.items() if eid != "critical_event.tire_blowout"
                 for i in r.get("inputs", []) if i["signal_id"] in (196, 199, 202, 205)]
    assert other_kpa and set(other_kpa) == {6.89}
    assert all("_window_avg(signal(" in a["condition"] and ", 2000) - last_window_avg(" in a["condition"]
               for a in rows["critical_event.tire_blowout"]["any_of"])
    assert rows["critical_event.wheel_vibration_severe"]["car_form"] == {  # T7.1d: car window W, post-trigger W
        "condition": "last_window_min(signal(1401), 10000) >= 1.0 AND last_window_min(signal(66), 10000) > 30",
        "postTriggerCollectionDuration": 10000}
    assert rows["critical_event.engine_stalled_moving"]["car_form"] == {
        "condition": "last_window_max(signal(56), 3000) < 100 AND last_window_min(signal(66), 3000) > 25 "
                     "AND signal(60) == 1", "postTriggerCollectionDuration": 3000}
    assert rows["critical_event.crash_stopped"]["car_form"] == {"condition": "signal(1407) == 1 AND signal(66) < 3.2"}
    crash = rows["critical_event.crash_stopped"]["inputs"][0]
    assert (crash["unit"], crash["valid_min"], crash["valid_max"]) == ("bool", 0, 1)


# ── geofencing T7.2: vehicle_moved's car trigger (spec 2026-12-12-geofencing D7) ───────────────────────────────

# MOVED_SEED_VERSION: staging held vehicle_moved at rule_version 11 when the car trigger shipped (live checks bump it
# on each enable/disable), so the seed row must be above that or the conditional put skips it.

def _moved_row():
    return next(r for r in sut.ROWS if r["event_id"] == "critical_event.vehicle_moved")


def test_moved_car_row_pinned():
    """Mutants: rule_version 18 or lower (the seed would skip staging's stored v18 row, decision 77 + p449 call
    P13, prompt 453); car condition on the ignition
    being on; inputs in mph; post-trigger collection back to 0 (spec D7's first draft: one upload can't hold 60 s);
    interval back to 90 s (FWE holds a trigger for the interval after it loads the car's campaigns, prompt 453)."""
    r = _moved_row()
    assert r["rule_version"] == MOVED_SEED_VERSION
    assert r["family"] == "geofence" and r["fence_rule"] is None and r["enabled"] is False
    assert [(i["signal_id"], i["unit"], i["valid_min"], i["valid_max"]) for i in r["inputs"]] == [
        (60, "bool", 0, 1), (66, "km/h", 0, 400)]
    assert r["car_form"] == {"condition": "signal(60) == 0 AND signal(66) > 8.05", "minimumIntervalMs": 1000,
                             "postTriggerCollectionDuration": 62000}
    pre = next(p for p in sut.PRE_VSS_ROWS if p["event_id"] == "critical_event.vehicle_moved")
    assert pre["rule_version"] == 1 and "car_form" not in pre and "inputs" not in pre


@pytest.mark.parametrize("reading", [_HEALTHY_DRIVING, _HEALTHY_PARKED], ids=["driving", "parked"])
def test_moved_car_condition_false_on_healthy_readings(reading):
    assert _eval_car(_moved_row()["car_form"]["condition"], reading) is False


def test_moved_car_condition_true_on_a_tow():
    assert _eval_car(_moved_row()["car_form"]["condition"], {**_HEALTHY_PARKED, 66: 13.0}) is True
    assert _eval_car(_moved_row()["car_form"]["condition"], {**_HEALTHY_PARKED, 66: 8.0}) is False  # under 5 mph
