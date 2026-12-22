"""§ D3 / § D11 refresher: generation write, last_good carry, failure isolation, EMF."""
from __future__ import annotations

import datetime
import json
import re

import pytest

import test_route as tr  # shared fixtures and helpers

import contract  # noqa: E402
import refresh  # noqa: E402
import registry  # noqa: E402
import snapshot  # noqa: E402
from fakes import FakeDynamoResource, FakeTable  # noqa: E402
from providers import Clients  # noqa: E402

NOW = tr.NOW
TABLE = tr.TABLE
F1 = tr.F1


class Prov:
    def __init__(self, result=None, exc=None):
        self.result, self.exc = result, exc
        self.calls = 0

    def read(self, env, clients, now):
        self.calls += 1
        if self.exc:
            raise self.exc
        return self.result


def default_providers():
    return {
        "safety": Prov({"all": tr.f_safety(1, 0), F1: tr.f_safety(1, 0)}),
        "ota": Prov({"all": tr.f_nc("ota")}),
        "connectivity": Prov({"all": tr.f_conn(1, 10), F1: tr.f_conn(1, 10), "": tr.f_conn()}),
        "data_collection": Prov({"all": tr.f_dc(), F1: tr.f_dc()}),
        "quality": Prov({"all": tr.f_quality()}),
        "recall": Prov({"all": tr.f_recall(), F1: tr.f_recall()}),
        "warranty": Prov({"all": tr.f_warranty(), F1: tr.f_warranty()}),
        "service": Prov({"all": tr.f_nc("service")}),
        "build": Prov({"all": tr.f_nc("build")}),
        "order": Prov({"all": tr.f_nc("order")}),
    }


@pytest.fixture
def h(monkeypatch, capsys):
    monkeypatch.setenv("DASHBOARD_METRICS_CACHE_TABLE", TABLE)
    monkeypatch.setenv("DEPLOYMENT_STAGE", "test")
    clock = {"now": NOW}
    monkeypatch.setattr(contract, "utcnow", lambda: clock["now"])
    table = FakeTable(TABLE, allow_scan=False)
    ddb = FakeDynamoResource({TABLE: table})
    monkeypatch.setattr(refresh, "_clients", lambda: Clients(ddb, None))
    provs = default_providers()
    monkeypatch.setattr(registry, "PROVIDERS", provs)

    class H:
        pass

    x = H()
    x.table, x.ddb, x.provs, x.clock, x.capsys = table, ddb, provs, clock, capsys
    return x


def current(h):
    man = h.table.items["command_center_manifest"]
    out = snapshot.read_scopes(h.ddb, TABLE, man, man["scopes"])
    return man, {s: contract.from_ddb(i["tiles"]) for s, i in out.items()}


def emf_records(h):
    recs = []
    for line in h.capsys.readouterr().out.splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if isinstance(d, dict) and "_aws" in d:
            recs.append(d)
    return recs


def test_publishes_generation_with_every_tile_for_all(h):
    refresh.handler({}, None)
    man, items = current(h)
    assert re.fullmatch(r"\d{8}T\d{6}Z-[0-9a-f]{8}", man["generationId"])
    assert man["scopes"] == ["all", F1]  # "" dropped by fleet_scope_ok
    assert set(items["all"]) == set(contract.TILE_IDS)
    assert "quality" not in items[F1]  # quality is all only
    assert items[F1]["connectivity"]["status"] == "ok"
    # not_connected tiles carry to fleet scopes (no counts, nothing to leak)
    assert items[F1]["ota"]["status"] == "not_connected"


def test_items_put_before_manifest(h):
    refresh.handler({}, None)
    assert h.table.put_order[-1] == "command_center_manifest"
    assert all(k.startswith("command_center#") for k in h.table.put_order[:-1])


def test_provider_exception_marks_only_its_tile_failed(h):
    h.provs["connectivity"].exc = RuntimeError("message-with-VIN1HGCM82633A004352")
    refresh.handler({}, None)
    _, items = current(h)
    assert items["all"]["connectivity"]["status"] == "failed"
    assert items["all"]["connectivity"]["error"] == "RuntimeError"
    assert "VIN1HGCM" not in json.dumps(items) and "VIN1HGCM" not in h.capsys.readouterr().out
    assert items["all"]["safety"]["status"] == "ok"
    assert all(p.calls == 1 for p in h.provs.values())


def test_last_good_carried_from_previous_generation(h):
    refresh.handler({}, None)
    _, first = current(h)
    h.clock["now"] = NOW + datetime.timedelta(minutes=5)
    h.provs["safety"].result = {"all": contract.figures_failed("safety", source=tr.DDB, error="X"),
                                F1: contract.figures_failed("safety", source=tr.DDB, error="X")}
    refresh.handler({}, None)
    _, second = current(h)
    assert second["all"]["safety"]["status"] == "failed"
    assert second["all"]["safety"]["last_good"] == first["all"]["safety"]
    assert second[F1]["safety"]["last_good"] == first[F1]["safety"]
    # a third failing run keeps the original last_good
    h.clock["now"] = NOW + datetime.timedelta(minutes=10)
    refresh.handler({}, None)
    _, third = current(h)
    assert third["all"]["safety"]["last_good"] == first["all"]["safety"]


def test_failed_without_previous_has_no_last_good(h):
    h.provs["safety"].exc = ValueError()
    refresh.handler({}, None)
    _, items = current(h)
    assert items["all"]["safety"]["last_good"] is None


def test_publish_failure_raises(h):
    h.table.fail = RuntimeError("down")
    with pytest.raises(RuntimeError):
        refresh.handler({}, None)


def test_emf_records(h):
    h.provs["connectivity"].exc = RuntimeError("x")
    refresh.handler({}, None)
    recs = emf_records(h)
    dims = []
    for r in recs:
        for d in r["_aws"]["CloudWatchMetrics"]:
            assert d["Namespace"] == "CMS/CommandCenter"
            for ds in d["Dimensions"]:
                if ds not in dims:
                    dims.append(ds)
            assert r["Stage"] == "test"
    assert dims == [["Stage"], ["Stage", "Tile"]]
    run = [r for r in recs if "Tile" not in r]
    assert len(run) == 1
    assert run[0]["ProviderFailed"] == 1 and run[0]["ProviderSucceeded"] == 9
    assert run[0]["SnapshotAgeSeconds"] == 0 and "RefreshSeconds" in run[0]
    tiles = {r["Tile"]: r for r in recs if "Tile" in r}
    assert set(tiles) == set(contract.TILE_IDS)
    for tid, r in tiles.items():
        assert r["TileStateCode"] in contract.STATE_CODE.values()
        assert r["ProviderFailedTile"] == (1 if tid == "connectivity" else 0)
    assert tiles["safety"]["TileStateCode"] == contract.STATE_CODE["attention"]
    assert tiles["safety"]["TileHeadline"] == 1
    assert tiles["connectivity"]["TileStateCode"] == contract.STATE_CODE["unavailable"]
    assert "TileHeadline" not in tiles["connectivity"]
    assert tiles["ota"]["TileStateCode"] == contract.STATE_CODE["not_connected"]
    blob = json.dumps(recs)
    assert F1 not in blob and "vehicleId" not in blob and "fleetId" not in blob


# ── one vehicles Scan per run (review cycle 1) ───────────────────────────────

import test_providers as world  # noqa: E402

VEHICLE_TILES = ("connectivity", "safety", "data_collection", "recall", "warranty")


@pytest.fixture
def real(monkeypatch, capsys):
    """The real registry providers over the world fakes, plus the snapshot table."""
    for k, v in world.ENV.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("DASHBOARD_METRICS_CACHE_TABLE", TABLE)
    monkeypatch.setenv("DEPLOYMENT_STAGE", "test")
    monkeypatch.setattr(contract, "utcnow", lambda: world.NOW)

    def make(vehicles: FakeTable):
        ddb = world.world_ddb(**{"t-vehicles": vehicles, TABLE: FakeTable(TABLE, allow_scan=False)})
        monkeypatch.setattr(refresh, "_clients", lambda: Clients(ddb, world.world_s3()))
        return ddb

    return make


def _items(ddb):
    man = ddb.tables[TABLE].items["command_center_manifest"]
    out = snapshot.read_scopes(ddb, TABLE, man, man["scopes"])
    return {s: contract.from_ddb(i["tiles"]) for s, i in out.items()}


def test_one_vehicles_scan_per_run(real):
    ddb = real(FakeTable("t-vehicles", pages=[world.vehicles_rows()]))
    refresh.handler({}, None)
    calls = ddb.tables["t-vehicles"].calls
    assert [name for name, _ in calls] == ["scan"]
    fields = {f.strip() for f in calls[0][1]["ProjectionExpression"].split(",")}
    assert fields == {"vin", "vehicleId", "fleetId", "connectionStatus", "lastSeenAt", "lastConnectedAt",
                      "lastConnected", "connectionSource", "oem_source"}
    items = _items(ddb)
    for tile in VEHICLE_TILES:
        assert items["all"][tile]["status"] == "ok", tile
    assert items["fleet-a"]["connectivity"]["status"] == "ok"


@pytest.mark.parametrize("table,error", [
    (FakeTable("t-vehicles", fail=RuntimeError("VIN1HGCM82633A004352")), "RuntimeError"),
    (FakeTable("t-vehicles", pages=[[{"vin": "V", "vehicleId": "x", "fleetId": "fleet-a"}]] * 51), "truncated"),
])
def test_failed_vehicles_scan_fails_every_vehicle_tile_in_every_scope(real, table, error):
    ddb = real(FakeTable("t-vehicles", pages=[world.vehicles_rows()]))
    refresh.handler({}, None)  # a good generation: fleet-a and fleet-b scopes exist
    ddb.tables["t-vehicles"] = table
    refresh.handler({}, None)
    items = _items(ddb)
    assert {"fleet-a", "fleet-b"} <= set(items)
    for scope in ("all", "fleet-a", "fleet-b"):
        for tile in VEHICLE_TILES:
            f = items[scope][tile]
            assert f["status"] == "failed" and f["error"] == error, (scope, tile)
            assert f["last_good"] and f["last_good"]["status"] == "ok", (scope, tile)
    assert items["all"]["quality"]["status"] == "ok"
    assert len(table.calls) == (1 if error != "truncated" else 50)


# ── OTA tile in a full run (T5.1) ────────────────────────────────────────────

def test_unset_ota_stays_not_connected_when_the_vehicles_scan_fails(real):
    ddb = real(FakeTable("t-vehicles", fail=RuntimeError("boom")))
    refresh.handler({}, None)
    items = _items(ddb)
    assert items["all"]["ota"]["status"] == "not_connected"
    assert items["all"]["connectivity"]["status"] == "failed"


def test_configured_ota_reads_its_tables_and_shares_the_one_vehicles_scan(real, monkeypatch):
    from test_ota_provider import ENV as OTA_ENV, campaign, car, world as ota_world
    for k, v in OTA_ENV.items():
        if k.startswith("OTA_"):
            monkeypatch.setenv(k, v)
    ddb = real(FakeTable("t-vehicles", pages=[world.vehicles_rows()]))
    rows = world.vehicles_rows()
    fleet_a = next(r for r in rows if r.get("fleetId") == "fleet-a")
    vin_a = fleet_a.get("vin") or fleet_a["vehicleId"]
    ota_ddb = ota_world([campaign("c1", "HALTED")], [car("V-x", "c1", "INSTALLED"), car(vin_a, "c1", "INSTALLED")])
    ddb.tables.update(ota_ddb.tables)
    refresh.handler({}, None)
    items = _items(ddb)
    assert items["all"]["ota"]["status"] == "ok"
    assert set(items["all"]["ota"]["groups"]) >= {"c:c1"}
    assert {"fleet-a", "fleet-b"} <= set(items) and items["fleet-a"]["ota"]["status"] == "ok"
    assert items["all"]["ota"]["counts"]["admitted"] == 2
    assert items["fleet-a"]["ota"]["counts"]["admitted"] == 1
    assert "c:c1" in items["fleet-a"]["ota"]["groups"] and "c:c1" not in items["fleet-b"]["ota"]["groups"]
    assert [n for n, _ in ddb.tables["t-vehicles"].calls] == ["scan"]


def test_configured_ota_fails_with_the_vehicles_scan(real, monkeypatch):
    from test_ota_provider import ENV as OTA_ENV
    for k, v in OTA_ENV.items():
        if k.startswith("OTA_"):
            monkeypatch.setenv(k, v)
    ddb = real(FakeTable("t-vehicles", fail=RuntimeError("boom")))
    refresh.handler({}, None)
    assert _items(ddb)["all"]["ota"]["status"] == "failed"
