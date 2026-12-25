# SPDX-License-Identifier: Apache-2.0
"""SiL bench car: registry row at bench campaign create, ``POST /sil/bench-car`` activate/release (issue
2026-12-16-ota-sil-bench-car-d8).

``state_template_command`` is the commands Lambda's module, imported top-level as in that Lambda's asset, so
``services/commands`` and ``services`` go on sys.path as the commands tests' conftest does.
"""
from __future__ import annotations

import copy
import os
import re
import sys

import pytest

_HERE = os.path.dirname(__file__)
for _p in (os.path.normpath(os.path.join(_HERE, "..", "..", "commands")), os.path.normpath(os.path.join(_HERE, "..", ".."))):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import services.ota.api as api  # noqa: E402
from services.ota import approvals as ap, sil, transitions  # noqa: E402
from services.ota.bench_car import BENCH_MODELS, RENEW_MARGIN_MS, DynamoBenchCar  # noqa: E402
from services.ota.tests.fakes import (  # noqa: E402
    NOW_MS,
    OPERATOR_A,
    RUNNER,
    USER_ACCESS_WITH_RUNNER_SCOPE,
    FakeTable,
    api_event,
    conditional_check_failed,
    objects_of,
    qa_released_bundle_row,
    signed_messages,
)

P = api.P
VIN = "MRBS0000000000001"
MODEL = "MERIDIAN-AZIMUTH"
CID = "sil-0123456789abcdef0123456789abcdef"
SETTINGS = {"watchMaxSeconds": 3600, "checkinStaleSeconds": 300, "commandTimeoutMs": 10000}


class FakeRegistry:
    """Vehicle registry (pk ``vehicleId``): put_item and delete_item with ``clause [AND|OR clause]`` conditions,
    clauses ``attribute_not_exists(x)``, ``attribute_exists(x)`` and ``x = :v``. Anything else fails the test."""

    def __init__(self):
        self.items: dict[str, dict] = {}
        self.writes: list[dict] = []

    @staticmethod
    def _clause(item, clause: str, values: dict) -> bool:
        m = re.fullmatch(r"attribute_(not_)?exists\((\w+)\)", clause)
        if m:
            present = item is not None and m.group(2) in item
            return present != bool(m.group(1))
        m = re.fullmatch(r"(\w+) = (:\w+)", clause)
        if m:
            return item is not None and item.get(m.group(1)) == values[m.group(2)]
        raise AssertionError(f"FakeRegistry: unsupported clause {clause!r}")

    def _eval(self, item, cond: str, values: dict) -> bool:
        assert cond, "registry writes must be conditional"
        assert not (" OR " in cond and " AND " in cond), "FakeRegistry: mixed AND/OR"
        if " OR " in cond:
            return any(self._clause(item, c.strip(), values) for c in cond.split(" OR "))
        return all(self._clause(item, c.strip(), values) for c in cond.split(" AND "))

    def get_item(self, *, Key, ConsistentRead=False):  # noqa: N803
        it = self.items.get(Key["vehicleId"])
        return {"Item": copy.deepcopy(it)} if it else {}

    def put_item(self, *, Item, ConditionExpression="", ExpressionAttributeValues=None):  # noqa: N803
        self.writes.append({"op": "put", "Item": copy.deepcopy(Item), "cond": ConditionExpression})
        if not self._eval(self.items.get(Item["vehicleId"]), ConditionExpression, ExpressionAttributeValues or {}):
            raise conditional_check_failed("PutItem")
        self.items[Item["vehicleId"]] = copy.deepcopy(Item)

    def delete_item(self, *, Key, ConditionExpression="", ExpressionAttributeValues=None):  # noqa: N803
        self.writes.append({"op": "delete", "Key": dict(Key), "cond": ConditionExpression})
        if not self._eval(self.items.get(Key["vehicleId"]), ConditionExpression, ExpressionAttributeValues or {}):
            raise conditional_check_failed("DeleteItem")
        self.items.pop(Key["vehicleId"], None)


class FakeIotData:
    def __init__(self):
        self.published: list[dict] = []
        self.fail = False

    def publish(self, *, topic, qos, payload):
        if self.fail:
            raise RuntimeError("simulated publish failure")
        self.published.append({"topic": topic, "qos": qos, "payload": payload})


def _car(registry=None, *, checked_in=True, healthy=True):
    templates = FakeTable(pk="pk", sk="sk")
    templates.seed({"pk": "TEMPLATE#vehicle-status", "sk": "DEF", "name": "vehicle-status"})
    state = FakeTable(pk="vin", sk="sk")
    if checked_in:
        state.seed({"vin": VIN, "sk": "SYNC", "lastCheckinAt": NOW_MS - 10_000})
    if healthy:
        state.seed({"vin": VIN, "sk": "TEMPLATE#vehicle-status", "syncStatus": "HEALTHY", "carSyncId": "sync-vs-1"})
    return DynamoBenchCar(registry or FakeRegistry(), templates, state, FakeTable(pk="commandId"), FakeIotData(),
                          dict(SETTINGS))


def _sil_row(**over) -> dict:
    row = {"campaignId": CID, "silRun": True, "cohort": {"model": MODEL, "vins": [VIN]},
           "status": transitions.CAMPAIGN_RUNNING, "expiresAtMs": NOW_MS + 7200 * 1000}
    row.update(over)
    return row


def _session(car) -> dict | None:
    return car.vehicle_state.item(vin=VIN, sk="SESSION#vehicle-status")


def _bench_row(**over) -> dict:
    row = {"vehicleId": VIN, "vin": VIN, "silBench": True, "silCampaignId": CID}
    row.update(over)
    return row


# ── register ─────────────────────────────────────────────────────────────────


def test_register_writes_the_marked_bench_row():
    reg = FakeRegistry()
    _car(reg).register(VIN, MODEL, CID, NOW_MS + 1000)
    row = reg.items[VIN]
    assert {k: row[k] for k in BENCH_MODELS[MODEL]} == BENCH_MODELS[MODEL]
    assert row["make"] == "Meridian" and row["model"] == "Azimuth" and row["producer"] == "meridian"
    assert (row["vehicleId"], row["vin"], row["modelManifestName"], row["fleetId"]) == (VIN, VIN, MODEL, "sil-bench")
    assert (row["status"], row["enrollmentStatus"], row["silBench"], row["isDemoVehicle"]) == ("active", "ACTIVE",
                                                                                               True, True)
    assert (row["silCampaignId"], row["silExpiresAtMs"]) == (CID, NOW_MS + 1000)
    assert row["createdAt"] and row["updatedAt"]
    # D12: a bench car is a test vehicle (catalogue testVehicle, BOOL; bench registration is a writer).
    assert row["testVehicle"] is True


@pytest.mark.parametrize("vin", ["MER00000000000101", "XMRBS000000000001", "mrbs0000000000001", "", None])
def test_register_refuses_a_non_bench_vin_before_any_write(vin):
    reg = FakeRegistry()
    with pytest.raises(sil.SilRefused) as e:
        _car(reg).register(vin, MODEL, CID, NOW_MS + 1000)
    assert e.value.code == "NOT_BENCH_VIN" and reg.writes == []


def test_register_refuses_a_non_bench_model_before_any_write():
    reg = FakeRegistry()
    with pytest.raises(sil.SilRefused) as e:
        _car(reg).register(VIN, "meridian-m1", CID, NOW_MS + 1000)
    assert e.value.code == "NOT_BENCH_MODEL" and reg.writes == []


def test_register_never_overwrites_a_real_cars_row():
    reg = FakeRegistry()
    real = {"vehicleId": VIN, "vin": VIN, "fleetId": "customer-fleet", "modelManifestName": "real"}
    reg.items[VIN] = dict(real)
    with pytest.raises(sil.SilRefused) as e:
        _car(reg).register(VIN, MODEL, CID, NOW_MS + 1000)
    assert e.value.code == "BENCH_VIN_IN_USE"
    assert reg.items[VIN] == real


def test_register_rewrites_a_previous_sil_bench_row():
    reg = FakeRegistry()
    reg.items[VIN] = _bench_row(silCampaignId="sil-old")
    _car(reg).register(VIN, MODEL, CID, NOW_MS + 1000)
    assert reg.items[VIN]["silCampaignId"] == CID


# ── create_bench_campaign ────────────────────────────────────────────────────


def _create_body() -> dict:
    return {"bundleId": "meridian-m1", "bundleVersion": "5.0.0-rc", "channel": "QA", "vins": [VIN],
            "ttlSeconds": 3600}


@pytest.fixture
def bench(deps, monkeypatch):
    # The fixture bundle's model (its manifestKey embeds it) registered as a bench model for these tests.
    monkeypatch.setitem(BENCH_MODELS, qa_released_bundle_row()["model"], BENCH_MODELS[MODEL])
    deps.bundles.seed(qa_released_bundle_row())
    deps.bench_thing_members = lambda: {VIN}
    return deps


def test_create_registers_the_bench_car_before_release_objects_and_campaign_put(bench):
    reg = FakeRegistry()
    car = _car(reg)
    seen = {}

    def register(vin, model, campaign_id, expires_at_ms):
        seen["objects"] = list(objects_of(bench).puts)
        seen["campaigns"] = dict(bench.campaigns.items)
        seen["signed"] = signed_messages(bench)
        DynamoBenchCar.register(car, vin, model, campaign_id, expires_at_ms)

    car.register = register
    bench.bench_car = car
    out = sil.create_bench_campaign(bench, RUNNER, _create_body())
    assert seen == {"objects": [], "campaigns": {}, "signed": []}
    assert reg.items[VIN]["silCampaignId"] == out["campaignId"]
    assert reg.items[VIN]["silExpiresAtMs"] == out["expiresAtMs"] == NOW_MS + 3600 * 1000


def test_create_refuses_no_bench_car_before_any_write(bench):
    bench.bench_car = None
    with pytest.raises(sil.SilRefused) as e:
        sil.create_bench_campaign(bench, RUNNER, _create_body())
    assert e.value.code == "NO_BENCH_CAR"
    assert bench.campaigns.items == {} and objects_of(bench).puts == [] and signed_messages(bench) == []


def test_create_refused_by_register_stores_nothing(bench):
    reg = FakeRegistry()
    reg.items[VIN] = {"vehicleId": VIN, "vin": VIN}   # a real car's row
    bench.bench_car = _car(reg)
    with pytest.raises(sil.SilRefused) as e:
        sil.create_bench_campaign(bench, RUNNER, _create_body())
    assert e.value.code == "BENCH_VIN_IN_USE"
    assert bench.campaigns.items == {} and objects_of(bench).puts == [] and signed_messages(bench) == []


# ── /sil/bench-car: scope, body, campaign checks ─────────────────────────────


@pytest.fixture
def wired(deps, monkeypatch):
    monkeypatch.setattr(api, "_deps", deps)
    deps.bench_car = _car()
    return deps


def _act(deps, op="activate", actor=RUNNER):
    return sil.bench_car_action(deps, actor, {"campaignId": CID, "operation": op})


def test_route_is_in_the_runner_route_tables():
    assert api._MUTATING[("POST", f"{P}/sil/bench-car")][0] == api.RUNNER
    assert ("POST", f"{P}/sil/bench-car", api.RUNNER) in api.MUTATING_ROUTES


@pytest.mark.parametrize("actor", [OPERATOR_A, USER_ACCESS_WITH_RUNNER_SCOPE], ids=["operator", "user-scope"])
def test_route_refuses_a_non_runner_token(wired, actor):
    wired.campaigns.seed(_sil_row())
    resp = api.handler(api_event("POST", f"{P}/sil/bench-car", actor, body={"campaignId": CID,
                                                                             "operation": "activate"}), None)
    assert resp["statusCode"] == 403
    with pytest.raises(ap.Forbidden):
        _act(wired, actor=actor)
    assert wired.bench_car.iot_data.published == [] and _session(wired.bench_car) is None


def test_route_activates_for_the_runner(wired):
    wired.campaigns.seed(_sil_row())
    resp = api.handler(api_event("POST", f"{P}/sil/bench-car", RUNNER, body={"campaignId": CID,
                                                                              "operation": "activate"}), None)
    assert resp["statusCode"] == 200
    assert '"ACTIVATED"' in resp["body"]


@pytest.mark.parametrize("body", [{"campaignId": CID}, {"campaignId": CID, "operation": "activate", "x": 1},
                                  {"campaignId": CID, "operation": "deactivate"}, []],
                         ids=["missing-op", "extra-key", "bad-op", "not-object"])
def test_body_must_be_exactly_campaign_and_operation(wired, body):
    wired.campaigns.seed(_sil_row())
    with pytest.raises(sil.SilRefused) as e:
        sil.bench_car_action(wired, RUNNER, body)
    assert e.value.code == "INVALID_BODY"


class _ExplodingCar:
    watch_max_seconds = 3600

    def __getattr__(self, name):
        raise AssertionError(f"bench car called ({name}) before the campaign check")


@pytest.mark.parametrize("row,code", [
    (_sil_row(silRun=False), "NOT_SIL_CAMPAIGN"),
    (_sil_row(silRun="true"), "NOT_SIL_CAMPAIGN"),
    (_sil_row(cohort={"vins": [VIN, "MRBS0000000000002"]}), "NOT_SIL_CAMPAIGN"),
    (_sil_row(cohort={"vins": []}), "NOT_SIL_CAMPAIGN"),
    (_sil_row(cohort={"vins": ["MER00000000000101"]}), "NOT_BENCH_VIN"),
], ids=["not-sil", "sil-not-bool", "two-vins", "no-vin", "non-bench-vin"])
@pytest.mark.parametrize("op", ["activate", "release"])
def test_campaign_checked_before_any_bench_car_call(wired, row, code, op):
    wired.campaigns.seed(row)
    wired.bench_car = _ExplodingCar()
    with pytest.raises(sil.SilRefused) as e:
        _act(wired, op)
    assert e.value.code == code


def test_no_bench_car_refuses(wired):
    wired.campaigns.seed(_sil_row())
    wired.bench_car = None
    with pytest.raises(sil.SilRefused) as e:
        _act(wired)
    assert e.value.code == "NO_BENCH_CAR"


# ── activate ─────────────────────────────────────────────────────────────────


def test_activate_publishes_writes_command_and_session(wired):
    wired.campaigns.seed(_sil_row())
    car = wired.bench_car
    out = _act(wired)
    assert out == {"campaignId": CID, "vin": VIN, "state": "ACTIVATED", "reason": None}
    [pub] = car.iot_data.published
    assert pub["qos"] == 1 and re.fullmatch(rf"cms/commands/things/{VIN}/executions/[^/]+/request/protobuf",
                                            pub["topic"])
    [cmd] = car.commands.items.values()
    assert cmd["operation"] == "activate" and cmd["stateTemplate"] == "vehicle-status" and cmd["vehicleId"] == VIN
    assert car.commands.writes[0]["ConditionExpression"] == "attribute_not_exists(commandId)"
    assert _session(car)["watchUntil"] == NOW_MS + 3600 * 1000   # watchMaxSeconds, the campaign has 2 h left


def test_activate_caps_deactivate_after_at_the_campaign_expiry(wired):
    wired.campaigns.seed(_sil_row(expiresAtMs=NOW_MS + 600 * 1000 + 999))
    _act(wired)
    assert _session(wired.bench_car)["watchUntil"] == NOW_MS + 600 * 1000
    assert wired.bench_car.commands.items and list(wired.bench_car.commands.items.values())[0]["deactivateAt"] == \
        NOW_MS + 600 * 1000


def test_activate_is_a_no_op_while_the_session_watches_past_the_margin(wired):
    wired.campaigns.seed(_sil_row())
    car = wired.bench_car
    w = NOW_MS + RENEW_MARGIN_MS
    car.vehicle_state.seed({"vin": VIN, "sk": "SESSION#vehicle-status", "watchUntil": w})
    out = _act(wired)
    assert out == {"campaignId": CID, "vin": VIN, "state": "ACTIVE", "reason": None, "watchUntilMs": w}
    assert car.iot_data.published == [] and car.commands.items == {}


def test_activate_no_op_near_expiry_when_the_session_reaches_the_expiry(wired):
    expires = NOW_MS + 300 * 1000
    wired.campaigns.seed(_sil_row(expiresAtMs=expires))
    car = wired.bench_car
    car.vehicle_state.seed({"vin": VIN, "sk": "SESSION#vehicle-status", "watchUntil": expires})
    assert _act(wired)["state"] == "ACTIVE" and car.iot_data.published == []


def test_activate_renews_inside_the_margin(wired):
    wired.campaigns.seed(_sil_row())
    car = wired.bench_car
    car.vehicle_state.seed({"vin": VIN, "sk": "SESSION#vehicle-status", "watchUntil": NOW_MS + RENEW_MARGIN_MS - 1})
    assert _act(wired)["state"] == "ACTIVATED" and len(car.iot_data.published) == 1


@pytest.mark.parametrize("kw,reason", [({"checked_in": False}, "not connected"), ({"healthy": False}, "HEALTHY")])
def test_activate_waits_with_prepares_reason_and_writes_nothing(wired, kw, reason):
    wired.campaigns.seed(_sil_row())
    car = _car(**kw)
    wired.bench_car = car
    out = _act(wired)
    assert out["state"] == "WAITING" and reason in out["reason"]
    assert car.iot_data.published == [] and car.commands.writes == [] and car.vehicle_state.writes == []


@pytest.mark.parametrize("over", [{"expiresAtMs": NOW_MS}, {"expiresAtMs": NOW_MS - 1}, {"expiresAtMs": NOW_MS + 999},
                                  {"expiresAtMs": None}, {"status": transitions.CAMPAIGN_HALTED},
                                  {"status": transitions.CAMPAIGN_CANCELLED}],
                         ids=["at-expiry", "past", "under-a-second", "no-expiry", "halted", "cancelled"])
def test_activate_refuses_an_ended_campaign(wired, over):
    wired.campaigns.seed(_sil_row(**over))
    with pytest.raises(sil.SilRefused) as e:
        _act(wired)
    assert e.value.code == "CAMPAIGN_ENDED"
    assert wired.bench_car.iot_data.published == [] and wired.bench_car.vehicle_state.writes == []


# ── release ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("status", [transitions.CAMPAIGN_RUNNING, transitions.CAMPAIGN_CANCELLED])
def test_release_deactivates_and_removes_the_registry_row(wired, status):
    wired.campaigns.seed(_sil_row(status=status, expiresAtMs=NOW_MS - 1))
    car = wired.bench_car
    car.vehicles.items[VIN] = _bench_row()
    out = _act(wired, "release")
    assert out == {"campaignId": CID, "vin": VIN, "deactivated": True, "registryRemoved": True}
    assert len(car.iot_data.published) == 1 and _session(car)["watchUntil"] == NOW_MS
    assert list(car.commands.items.values())[0]["operation"] == "deactivate"
    assert VIN not in car.vehicles.items


@pytest.mark.parametrize("kw", [{"checked_in": False}, {"healthy": False}], ids=["not-checked-in", "not-healthy"])
def test_release_refused_deactivate_still_removes_the_row(wired, kw):
    wired.campaigns.seed(_sil_row())
    car = _car(**kw)
    car.vehicles.items[VIN] = _bench_row()
    wired.bench_car = car
    out = _act(wired, "release")
    assert (out["deactivated"], out["registryRemoved"]) == (False, True)
    assert car.iot_data.published == [] and car.commands.writes == [] and car.vehicle_state.writes == []


def test_release_publish_error_writes_nothing_and_removes_the_row(wired):
    wired.campaigns.seed(_sil_row())
    car = wired.bench_car
    car.iot_data.fail = True
    car.vehicles.items[VIN] = _bench_row()
    out = _act(wired, "release")
    assert (out["deactivated"], out["registryRemoved"]) == (False, True)
    assert car.commands.writes == [] and car.vehicle_state.writes == []


@pytest.mark.parametrize("row", [_bench_row(silCampaignId="sil-other"), {"vehicleId": VIN, "vin": VIN},
                                 _bench_row(silBench=False)], ids=["other-campaign", "real-car", "unmarked"])
def test_release_never_deletes_a_row_it_does_not_own(wired, row):
    wired.campaigns.seed(_sil_row())
    car = wired.bench_car
    car.vehicles.items[VIN] = dict(row)
    assert _act(wired, "release")["registryRemoved"] is False
    assert car.vehicles.items[VIN] == row


def test_release_is_idempotent(wired):
    wired.campaigns.seed(_sil_row())
    car = wired.bench_car
    car.vehicles.items[VIN] = _bench_row()
    assert _act(wired, "release")["registryRemoved"] is True
    assert _act(wired, "release")["registryRemoved"] is False


# ── production wiring ────────────────────────────────────────────────────────


class _Ddb:
    def Table(self, name):  # noqa: N802
        return f"table:{name}"


class _Boto3:
    def client(self, name):
        return f"client:{name}"


_ENV = {"OTA_LKS_STATE_TEMPLATES_TABLE": "t", "OTA_LKS_VEHICLE_STATE_TABLE": "s", "OTA_COMMANDS_TABLE": "c",
        "OTA_LKS_SETTINGS_JSON": '{"watchMaxSeconds": 3600, "checkinStaleSeconds": 300, "commandTimeoutMs": 1}'}


def test_production_bench_car_built_from_env():
    car = api._bench_car(_Ddb(), "table:vehicles", dict(_ENV), _Boto3())
    assert isinstance(car, DynamoBenchCar)
    assert (car.vehicles, car.templates, car.vehicle_state, car.commands, car.iot_data) == (
        "table:vehicles", "table:t", "table:s", "table:c", "client:iot-data")
    assert car.watch_max_seconds == 3600


@pytest.mark.parametrize("missing", sorted(_ENV))
def test_production_bench_car_none_when_any_env_missing(missing):
    env = dict(_ENV)
    env[missing] = ""
    assert api._bench_car(_Ddb(), "table:vehicles", env, _Boto3()) is None
    del env[missing]
    assert api._bench_car(_Ddb(), "table:vehicles", env, _Boto3()) is None


# ── review cycle 1 (issue 2026-12-16-ota-sil-bench-car-d8/review-cycle1.md) ──


def test_renew_margin_is_fifteen_minutes():
    # W3: a value pin, so a margin of 0 (renew only after the watch lapsed: D8 refuses in the gap) can't pass.
    assert RENEW_MARGIN_MS == 900_000


@pytest.mark.parametrize("ahead_s,state", [(14 * 60, "ACTIVATED"), (16 * 60, "ACTIVE")], ids=["14-min", "16-min"])
def test_activate_renews_at_fixed_offsets(wired, ahead_s, state):
    # W3: behaviour at fixed offsets, not derived from the constant under test.
    wired.campaigns.seed(_sil_row())
    wired.bench_car.vehicle_state.seed({"vin": VIN, "sk": "SESSION#vehicle-status",
                                        "watchUntil": NOW_MS + ahead_s * 1000})
    assert _act(wired)["state"] == state


def test_activate_sends_once_near_an_expiry_that_is_not_whole_seconds_away(wired):
    # W1: das floors to whole seconds, so the session watches up to 999 ms short of the expiry; later polls must
    # not re-send. Ten polls 30 s apart inside the last 15 minutes.
    wired.campaigns.seed(_sil_row(expiresAtMs=NOW_MS + 600_999))
    car = wired.bench_car
    states = []
    for i in range(10):
        wired.now_ms = lambda t=NOW_MS + i * 30_000: t
        states.append(_act(wired)["state"])
    assert states == ["ACTIVATED"] + ["ACTIVE"] * 9
    assert len(car.iot_data.published) == 1


class _Raising:
    def __init__(self, inner, method):
        self._inner, self._method = inner, method

    def __getattr__(self, name):
        if name == self._method:
            def boom(*a, **k):
                raise RuntimeError(f"simulated {name} failure")
            return boom
        return getattr(self._inner, name)


@pytest.mark.parametrize("table,method", [("templates", "get_item"), ("commands", "put_item"),
                                          ("vehicle_state", "update_item")],
                         ids=["prepare-read", "command-row", "session-write"])
def test_release_any_deactivate_failure_still_removes_the_row(wired, table, method):
    # W2: best effort end to end; the registry delete is never skipped by a deactivate failure.
    wired.campaigns.seed(_sil_row())
    car = wired.bench_car
    car.vehicles.items[VIN] = _bench_row()
    setattr(car, table, _Raising(getattr(car, table), method))
    out = _act(wired, "release")
    assert (out["deactivated"], out["registryRemoved"]) == (False, True)
    assert VIN not in car.vehicles.items


def test_release_of_another_campaigns_row_sends_no_deactivate(wired):
    # S2: the VIN was re-registered to a newer campaign; this (older) release must not cut that run's watch.
    wired.campaigns.seed(_sil_row())
    car = wired.bench_car
    car.vehicles.items[VIN] = _bench_row(silCampaignId="sil-newer")
    out = _act(wired, "release")
    assert (out["deactivated"], out["registryRemoved"]) == (False, False)
    assert car.iot_data.published == [] and car.commands.writes == []


@pytest.mark.parametrize("step", ["publish_release_objects", "campaign_put"])
def test_create_failing_after_register_removes_the_registry_row(bench, monkeypatch, step):
    # S1: no campaign row to release later, so the create removes its own registry row and re-raises.
    reg = FakeRegistry()
    bench.bench_car = _car(reg)
    if step == "publish_release_objects":
        monkeypatch.setattr(sil.release_objects, "publish_release_objects",
                            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("simulated")))
    else:
        bench.campaigns = _Raising(bench.campaigns, "put_item")
    with pytest.raises(RuntimeError):
        sil.create_bench_campaign(bench, RUNNER, _create_body())
    assert VIN not in reg.items
    assert [w["op"] for w in reg.writes] == ["put", "delete"]
