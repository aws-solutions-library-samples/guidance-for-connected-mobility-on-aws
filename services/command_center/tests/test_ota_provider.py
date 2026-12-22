"""OTA provider and OTA tile states (spec 2026-12-11-command-center T5.1, figures.md § ota).

Fakes follow the OTA table shapes on ``main`` (``deployment/stacks/ota_stack.py``): campaigns
(pk ``campaignId``, GSI ``status-index`` KEYS_ONLY) and vehicle status (pk ``vin``, sk
``campaignId``, GSI ``campaignId-index``). All identifiers are synthetic.
"""
from __future__ import annotations

import datetime
import re
from decimal import Decimal

import pytest

import contract
import registry
import thresholds
from fakes import FakeDynamoResource, FakeTable
from providers import Clients, ota

UTC = datetime.timezone.utc
NOW = datetime.datetime(2026, 12, 13, 12, 0, 0, tzinfo=UTC)
NOW_MS = int(NOW.timestamp() * 1000)
STALL_MS = 1_800_000
MIN = 60_000

ENV = {
    "VEHICLES_TABLE_NAME": "t-vehicles",
    "OTA_CAMPAIGNS_TABLE": "t-ota-campaigns",
    "OTA_VEHICLE_STATUS_TABLE": "t-ota-status",
    "OTA_STALL_MS": "1800000",
    "OTA_DEFAULT_MAX_FAILURE_RATE": "0.2",
    "OTA_DEFAULT_MIN_TERMINAL": "1",
}


class IndexTable(FakeTable):
    """``query`` over ``rows``: one equality key condition ``#n = :v``, ``page_size`` rows a page."""

    def __init__(self, name: str, rows: list[dict], *, key: str, page_size: int = 1000,
                 index_projection: tuple[str, ...] | None = None, fail: Exception | None = None):
        super().__init__(name, key=key, allow_scan=False, fail=fail)
        self.rows = rows
        self.page_size = page_size
        self.index_projection = index_projection
        for r in rows:
            if key in r:
                self.items[r[key]] = r

    def query(self, **kwargs):
        self.calls.append(("query", kwargs))
        if self.fail:
            raise self.fail
        m = re.fullmatch(r"(#\w+) = (:\w+)", kwargs["KeyConditionExpression"])
        attr = kwargs["ExpressionAttributeNames"][m.group(1)]
        value = kwargs["ExpressionAttributeValues"][m.group(2)]
        hits = [r for r in self.rows if r.get(attr) == value]
        if self.index_projection:
            hits = [{k: r[k] for k in self.index_projection if k in r} for r in hits]
        start = int((kwargs.get("ExclusiveStartKey") or {}).get("offset", 0))
        page = hits[start:start + self.page_size]
        resp = {"Items": [dict(r) for r in page]}
        if start + self.page_size < len(hits):
            resp["LastEvaluatedKey"] = {"offset": start + self.page_size}
        return resp


def campaign(cid: str, status: str = "RUNNING", *, halts: list[dict] | None = None,
             max_rate=Decimal("0.2"), min_terminal=Decimal("1"), sil: bool | None = None) -> dict:
    row = {"campaignId": cid, "status": status, "haltHistory": halts or [],
           "thresholds": {"maxFailureRate": max_rate, "minTerminal": min_terminal,
                          "maxCriticalEvents": Decimal("0")},
           "signLog": ["secret-ish"], "startApproval": {"sub": "x"}}
    if sil is not None:
        row["silRun"] = sil
    return row


def car(vin: str, cid: str, state: str, wave: int = 1, *, age_ms: int = MIN) -> dict:
    return {"vin": vin, "campaignId": cid, "state": state, "wave": Decimal(wave),
            "updatedAtMs": Decimal(NOW_MS - age_ms), "offerId": "o", "seq": Decimal(3)}


def vehicles(*pairs: tuple[str, str]) -> list[dict]:
    # vehicleId differs from vin on purpose: OTA status rows key on vin (review t51 cycle 1, W1).
    return [{"vehicleId": f"id-{vin}", "vin": vin, "fleetId": fleet} for vin, fleet in pairs]


def world(campaigns: list[dict], cars: list[dict], *, page_size: int = 1000):
    tables = {
        "t-ota-campaigns": IndexTable("t-ota-campaigns", campaigns, key="campaignId", page_size=page_size,
                                      index_projection=("campaignId", "status")),
        "t-ota-status": IndexTable("t-ota-status", cars, key="vin", page_size=page_size),
    }
    return FakeDynamoResource(tables)


def run(campaigns, cars, fleet_pairs=(), env=None, **kw):
    ddb = world(campaigns, cars, **kw)
    out = ota.read(env or ENV, Clients(ddb=ddb, s3=None), NOW, vehicles=vehicles(*fleet_pairs))
    return out, ddb


@pytest.fixture
def rules(thresholds_doc):
    return thresholds.load(thresholds_doc)["tiles"]["ota"]


def render(figs, rule):
    return thresholds.render("ota", figs, rule, registry.LINKS["ota"], NOW, contract.iso(NOW))


# ── not connected ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("value", [None, "", "  "])
def test_unset_or_blank_is_not_connected_and_touches_nothing(value):
    env = dict(ENV)
    if value is None:
        env.pop("OTA_CAMPAIGNS_TABLE")
    else:
        env["OTA_CAMPAIGNS_TABLE"] = value
    ddb = world([campaign("c1")], [car("V1", "c1", "INSTALLED")])
    out = ota.read(env, Clients(ddb=ddb, s3=None), NOW)
    assert set(out) == {"all"} and out["all"]["status"] == "not_connected"
    assert all(t.calls == [] for t in ddb.tables.values()) and ddb.batch_calls == []
    assert ota.needs_vehicles(env) is False


def test_status_table_or_settings_unset_fails_not_configured():
    for missing in ("OTA_VEHICLE_STATUS_TABLE", "OTA_STALL_MS", "OTA_DEFAULT_MAX_FAILURE_RATE",
                    "OTA_DEFAULT_MIN_TERMINAL"):
        env = {k: v for k, v in ENV.items() if k != missing}
        out, _ = run([campaign("c1")], [], env=env)
        assert out["all"]["status"] == "failed" and out["all"]["error"] == "not_configured", missing


@pytest.mark.parametrize("bad", [("OTA_STALL_MS", "0"), ("OTA_STALL_MS", "x"),
                                 ("OTA_DEFAULT_MAX_FAILURE_RATE", "1.5"), ("OTA_DEFAULT_MIN_TERMINAL", "-1")])
def test_bad_settings_fail_closed(bad):
    out, _ = run([campaign("c1")], [], env={**ENV, bad[0]: bad[1]})
    assert out["all"]["status"] == "failed"


# ── reads ─────────────────────────────────────────────────────────────────────

def test_reads_are_index_queries_and_a_projected_batch_get_never_a_scan():
    out, ddb = run([campaign("c1"), campaign("c2", "HALTED", halts=[{"wave": Decimal(2)}]),
                    campaign("c3", "CANCELLED"), campaign("c4", "CREATED")],
                   [car("V1", "c1", "INSTALLED")])
    assert out["all"]["status"] == "ok"
    camp = ddb.tables["t-ota-campaigns"].calls
    assert [n for n, _ in camp] == ["query", "query"]
    assert {k["ExpressionAttributeValues"][":st"] for _, k in camp} == {"RUNNING", "HALTED"}
    assert all(k["IndexName"] == "status-index" for _, k in camp)
    (req,) = ddb.batch_calls
    spec = req["t-ota-campaigns"]
    assert sorted(k["campaignId"] for k in spec["Keys"]) == ["c1", "c2"]
    names = {spec["ExpressionAttributeNames"].get(p.strip(), p.strip())
             for p in spec["ProjectionExpression"].split(",")}
    assert names == set(ota.CAMPAIGN_ROW_ATTRIBUTES)
    assert spec["ConsistentRead"] is True
    st = ddb.tables["t-ota-status"].calls
    assert [n for n, _ in st] == ["query", "query"]
    for _, k in st:
        assert k["IndexName"] == "campaignId-index"
        fields = {k["ExpressionAttributeNames"].get(p.strip(), p.strip())
                  for p in k["ProjectionExpression"].split(",")}
        assert fields == set(ota.STATUS_ROW_ATTRIBUTES)


def test_projections_are_pinned_and_never_name_signing_or_approval_attributes():
    """A literal pin: widening the constant, the projection and the grant together still fails here."""
    assert ota.CAMPAIGN_INDEX_ATTRIBUTES == ("campaignId", "status")
    assert ota.CAMPAIGN_ROW_ATTRIBUTES == ("campaignId", "status", "haltHistory", "thresholds", "silRun")
    assert ota.STATUS_ROW_ATTRIBUTES == ("vin", "campaignId", "state", "wave", "updatedAtMs")
    sensitive = {"signLog", "startApproval", "extensionApprovals", "resumeApprovals", "authorizations",
                 "signedReleases", "cohort", "waves"}
    for attrs in (ota.CAMPAIGN_INDEX_ATTRIBUTES, ota.CAMPAIGN_ROW_ATTRIBUTES, ota.STATUS_ROW_ATTRIBUTES):
        assert not sensitive & set(attrs)
        assert not any(a.startswith("WAVE_READY#") for a in attrs)


def test_vin_not_vehicle_id_maps_a_status_row_to_its_fleet():
    rows = [{"vehicleId": "car-1", "vin": "VIN1", "fleetId": "fleet-a"},
            {"vehicleId": "VIN2", "fleetId": "fleet-b"}]            # no vin: vehicleId is the VIN
    assert ota.vin_fleets(rows) == {"VIN1": "fleet-a", "VIN2": "fleet-b"}
    ddb = world([campaign("c1")], [car("VIN1", "c1", "INSTALLED"), car("VIN2", "c1", "INSTALLED")])
    out = ota.read(ENV, Clients(ddb=ddb, s3=None), NOW, vehicles=rows)
    assert out["fleet-a"]["counts"]["admitted"] == 1 and out["fleet-b"]["counts"]["admitted"] == 1


def test_a_vin_in_two_fleets_counts_in_all_only():
    rows = [{"vehicleId": "car-1", "vin": "VIN1", "fleetId": "fleet-a"},
            {"vehicleId": "car-2", "vin": "VIN1", "fleetId": "fleet-b"},
            {"vehicleId": "VIN1", "fleetId": "fleet-b"},
            {"vehicleId": "car-3", "vin": "VIN3", "fleetId": "fleet-a"},
            {"vehicleId": "car-3b", "vin": "VIN3", "fleetId": "fleet-a"}]   # same fleet twice: kept
    assert ota.vin_fleets(rows) == {"VIN3": "fleet-a"}
    ddb = world([campaign("c1", "HALTED")], [car("VIN1", "c1", "INSTALLED")])
    out = ota.read(ENV, Clients(ddb=ddb, s3=None), NOW, vehicles=rows)
    assert out["all"]["counts"]["admitted"] == 1
    for fleet in ("fleet-a", "fleet-b"):
        assert out[fleet]["counts"]["admitted"] == 0 and out[fleet]["groups"] == {}, fleet


def test_index_projection_names_only_the_granted_attributes():
    _, ddb = run([campaign("c1")], [])
    for _, k in ddb.tables["t-ota-campaigns"].calls:
        fields = {k["ExpressionAttributeNames"].get(p.strip(), p.strip())
                  for p in k["ProjectionExpression"].split(",")}
        assert fields == set(ota.CAMPAIGN_INDEX_ATTRIBUTES)


def test_index_lag_row_status_decides_and_sil_runs_are_hidden():
    # The index still says RUNNING; the row (strongly read) says CANCELLED.
    rows = [campaign("c1"), campaign("bench", sil=True), dict(campaign("c-old"), status="CANCELLED")]
    ddb = world(rows, [])
    ddb.tables["t-ota-campaigns"].rows = [dict(r, status="RUNNING") for r in rows]
    out = ota.read(ENV, Clients(ddb=ddb, s3=None), NOW, vehicles=[])
    assert set(out["all"]["groups"]) == {"c:c1"}


def test_every_status_page_is_read():
    cars = [car(f"V{i}", "c1", "INSTALLED") for i in range(7)]
    out, ddb = run([campaign("c1")], cars, page_size=2)
    assert out["all"]["counts"]["admitted"] == 7
    assert len(ddb.tables["t-ota-status"].calls) == 4


def test_status_query_past_the_page_cap_fails_rather_than_counting_part(monkeypatch):
    monkeypatch.setattr(ota, "MAX_PAGES", 2)
    cars = [car(f"V{i}", "c1", "INSTALLED") for i in range(5)]
    out, _ = run([campaign("c1")], cars, page_size=2)
    assert out["all"]["status"] == "failed" and out["all"]["error"] == "truncated"


def test_unprocessed_keys_are_retried():
    ddb = world([campaign(f"c{i}") for i in range(3)], [])
    ddb.unprocessed_once = True
    out = ota.read(ENV, Clients(ddb=ddb, s3=None), NOW, vehicles=[])
    assert {k for k in out["all"]["groups"]} == {"c:c0", "c:c1", "c:c2"}
    assert len(ddb.batch_calls) == 2


def test_read_failure_fails_all_and_every_fleet_without_message():
    ddb = world([campaign("c1")], [])
    ddb.tables["t-ota-status"].fail = RuntimeError("VIN1HGCM82633A004352")
    out = ota.read(ENV, Clients(ddb=ddb, s3=None), NOW, vehicles=vehicles(("V1", "fleet-a")))
    assert set(out) == {"all", "fleet-a"}
    for f in out.values():
        assert f["status"] == "failed" and f["error"] == "RuntimeError"
        assert "VIN" not in str(f)


# ── figures ───────────────────────────────────────────────────────────────────

def test_counts_waves_and_stall_rule():
    cars = [
        car("V1", "c1", "INSTALLED"),
        car("V2", "c1", "FAILED"),
        car("V3", "c1", "ROLLED_BACK", wave=2),
        car("V4", "c1", "DOWNLOADING", age_ms=STALL_MS),        # stalled: exactly the window
        car("V5", "c1", "DOWNLOADING", age_ms=STALL_MS - 1),    # not yet
        car("V6", "c1", "AWAITING_SAFE_POINT", age_ms=10 * STALL_MS),  # waiting states never stall
        dict(car("V7", "c1", "VERIFIED"), updatedAtMs=None),     # no write time: can't show it's fresh
    ]
    out, _ = run([campaign("c1")], cars)
    f = out["all"]
    assert f["counts"] == {"admitted": 7, "installed": 1, "stalled": 2}
    assert f["groups"]["c:c1"]["counts"] == {"admitted": 7, "installed": 1, "stalled": 2}
    assert f["groups"]["c:c1"]["attrs"] == {"campaign_id": "c1", "halted": False, "halted_wave": None}
    assert f["groups"]["w:c1#1"]["counts"] == {"admitted": 6, "stalled": 2, "terminal": 2, "failed": 1}
    assert f["groups"]["w:c1#2"]["counts"] == {"admitted": 1, "stalled": 0, "terminal": 1, "failed": 1}
    assert f["groups"]["w:c1#1"]["attrs"] == {"campaign_id": "c1", "wave": 1, "max_failure_rate": 0.2,
                                              "min_terminal": 1}


def test_campaign_thresholds_win_else_the_job_defaults():
    rows = [campaign("own", max_rate=Decimal("0.05"), min_terminal=Decimal("10")),
            dict(campaign("none"), thresholds={}),
            campaign("bad", max_rate="lots", min_terminal=Decimal("-3"))]
    cars = [car("V1", "own", "INSTALLED"), car("V2", "none", "INSTALLED"), car("V3", "bad", "INSTALLED")]
    out, _ = run(rows, cars, env={**ENV, "OTA_DEFAULT_MAX_FAILURE_RATE": "0.3", "OTA_DEFAULT_MIN_TERMINAL": "4"})
    g = out["all"]["groups"]
    assert (g["w:own#1"]["attrs"]["max_failure_rate"], g["w:own#1"]["attrs"]["min_terminal"]) == (0.05, 10)
    assert (g["w:none#1"]["attrs"]["max_failure_rate"], g["w:none#1"]["attrs"]["min_terminal"]) == (0.3, 4)
    assert (g["w:bad#1"]["attrs"]["max_failure_rate"], g["w:bad#1"]["attrs"]["min_terminal"]) == (0.3, 4)


def test_halted_wave_is_the_latest_halt_entry():
    halts = [{"wave": Decimal(1), "kind": "SYSTEM"}, {"wave": Decimal(3), "kind": "OPERATOR"}]
    out, _ = run([campaign("c1", "HALTED", halts=halts)], [])
    assert out["all"]["groups"]["c:c1"]["attrs"] == {"campaign_id": "c1", "halted": True, "halted_wave": 3}


def test_all_holds_every_in_flight_campaign_even_without_cars():
    out, _ = run([campaign("c1"), campaign("c2", "HALTED")], [])
    assert set(out["all"]["groups"]) == {"c:c1", "c:c2"}
    assert out["all"]["counts"] == {"admitted": 0, "installed": 0, "stalled": 0}


def test_figures_are_ddb_safe():
    out, _ = run([campaign("c1")], [car("V1", "c1", "INSTALLED")], (("V1", "fleet-a"),))
    for f in out.values():
        contract.to_ddb(f)  # floats → Decimal
        assert contract.from_ddb(contract.to_ddb(f)) == f


# ── fleet scoping (§ D4) ──────────────────────────────────────────────────────

def _scoped_world():
    rows = [campaign("c-a"), campaign("c-b", "HALTED", halts=[{"wave": Decimal(1)}]),
            campaign("c-ab")]
    cars = [car("A1", "c-a", "INSTALLED"), car("A2", "c-a", "DOWNLOADING", age_ms=STALL_MS),
            car("B1", "c-b", "FAILED"),
            car("A3", "c-ab", "INSTALLED"), car("B2", "c-ab", "FAILED")]
    fleets = (("A1", "fleet-a"), ("A2", "fleet-a"), ("A3", "fleet-a"), ("B1", "fleet-b"), ("B2", "fleet-b"),
              ("C1", "fleet-c"))
    return run(rows, cars, fleets)[0]


def test_fleet_items_carry_only_their_own_cars():
    out = _scoped_world()
    assert set(out) == {"all", "fleet-a", "fleet-b", "fleet-c"}
    a, b = out["fleet-a"], out["fleet-b"]
    assert a["counts"] == {"admitted": 3, "installed": 2, "stalled": 1}
    assert b["counts"] == {"admitted": 2, "installed": 0, "stalled": 0}
    assert a["groups"]["c:c-ab"]["counts"] == {"admitted": 1, "installed": 1, "stalled": 0}
    assert a["groups"]["w:c-ab#1"]["counts"] == {"admitted": 1, "stalled": 0, "terminal": 1, "failed": 0}
    assert out["all"]["counts"] == {"admitted": 5, "installed": 2, "stalled": 1}


def test_halted_wave_shown_to_a_fleet_only_when_the_campaign_has_its_cars(rules):
    """Mutation target (tasks.md T5.1): a fleet caller must not see a halted wave of a campaign
    without its cars."""
    out = _scoped_world()
    assert set(out["fleet-a"]["groups"]) == {"c:c-a", "w:c-a#1", "c:c-ab", "w:c-ab#1"}
    assert "c:c-b" not in out["fleet-a"]["groups"]
    a = render(out["fleet-a"], rules)
    assert a["state"] != "action"
    assert a["supporting"][0] == {"label": "Halted waves", "value": 0, "unit": "waves"}
    b = render(out["fleet-b"], rules)
    assert b["state"] == "action" and b["supporting"][0]["value"] == 1
    c = render(out["fleet-c"], rules)
    assert c["state"] == "ok" and c["headline"]["value"] == 0


def test_a_fleet_with_no_cars_in_any_campaign_gets_an_empty_ok_item():
    out = _scoped_world()
    assert out["fleet-c"]["status"] == "ok"
    assert out["fleet-c"]["groups"] == {} and out["fleet-c"]["counts"] == {"admitted": 0, "installed": 0,
                                                                          "stalled": 0}


def test_two_fleets_combined_count_a_shared_campaign_once(rules):
    out = _scoped_world()
    both = contract.combine([out["fleet-a"], out["fleet-b"]])
    t = render(both, rules)
    assert t["headline"]["value"] == 3  # c-a, c-b, c-ab: c-ab once
    assert t["supporting"][0]["value"] == 1
    assert t["supporting"][2] == {"label": "Cars completed", "value": 40.0, "unit": "%"}


# ── states (§ D5) ─────────────────────────────────────────────────────────────

def _wave(admitted=100, stalled=0, terminal=0, failed=0, rate=0.2, min_terminal=1):
    return {"counts": {"admitted": admitted, "stalled": stalled, "terminal": terminal, "failed": failed},
            "attrs": {"campaign_id": "c1", "wave": 1, "max_failure_rate": rate, "min_terminal": min_terminal}}


def _figs(*waves, halted=False, counts=None):
    groups = {"c:c1": {"counts": {"admitted": 100, "installed": 10, "stalled": 0},
                       "attrs": {"campaign_id": "c1", "halted": halted, "halted_wave": 1 if halted else None}}}
    for i, w in enumerate(waves):
        groups[f"w:c1#{i + 1}"] = w
    return contract.figures_ok("ota", source={"kind": "ddb", "ref": "t", "owner": "CMS"},
                               computed_at=contract.iso(NOW),
                               counts=counts or {"admitted": 100, "installed": 10, "stalled": 0},
                               groups=groups)


def test_stalled_share_boundary_is_strictly_above_2pct(rules):
    assert render(_figs(_wave(stalled=2)), rules)["state"] == "ok"
    assert render(_figs(_wave(stalled=3)), rules)["state"] == "attention"
    assert render(_figs(_wave(admitted=0, stalled=0)), rules)["state"] == "ok"


def test_failure_rate_at_half_the_campaign_threshold(rules):
    # threshold 0.2 → attention at 0.1
    assert render(_figs(_wave(terminal=100, failed=9)), rules)["state"] == "ok"
    assert render(_figs(_wave(terminal=100, failed=10)), rules)["state"] == "attention"
    # the campaign's own threshold, not a global one
    assert render(_figs(_wave(terminal=100, failed=10, rate=0.5)), rules)["state"] == "ok"
    assert render(_figs(_wave(terminal=100, failed=25, rate=0.5)), rules)["state"] == "attention"


def test_failure_rate_waits_for_min_terminal(rules):
    assert render(_figs(_wave(terminal=4, failed=4, min_terminal=5)), rules)["state"] == "ok"
    assert render(_figs(_wave(terminal=5, failed=4, min_terminal=5)), rules)["state"] == "attention"
    assert render(_figs(_wave(terminal=0, failed=0, min_terminal=0)), rules)["state"] == "ok"


def test_halted_wave_is_action_and_wins(rules):
    t = render(_figs(_wave(stalled=50), halted=True), rules)
    assert t["state"] == "action"
    assert t["headline"] == {"value": 1, "unit": "campaigns", "text": "1 active OTA campaign"}
    assert [s["label"] for s in t["supporting"]] == ["Halted waves", "Stalled cars", "Cars completed"]
    assert t["supporting"][2]["value"] == 10.0


def test_missing_count_renders_unavailable_not_zero(rules):
    f = _figs(_wave())
    del f["counts"]["stalled"]
    assert render(f, rules)["state"] == "unavailable"


def test_completed_pct_is_null_with_no_admitted_cars(rules):
    t = render(_figs(counts={"admitted": 0, "installed": 0, "stalled": 0}), rules)
    assert t["supporting"][2]["value"] is None


# ── link (§ D7) ───────────────────────────────────────────────────────────────

def test_link_is_the_rollout_monitor_with_the_campaign_when_one_is_at_issue(rules):
    assert registry.LINKS["ota"] == {"path": "/software/rollout", "app": "cs"}
    assert render(_figs(_wave()), rules)["link"] == {"path": "/software/rollout", "app": "cs"}
    f = _figs(_wave(), halted=True)
    f["groups"]["c:c1"]["attrs"]["campaign_id"] = "camp/1 &x"
    assert render(f, rules)["link"]["path"] == "/software/rollout?campaign=camp%2F1%20%26x"
    two = _figs(_wave(stalled=50))
    two["groups"]["w:c2#1"] = dict(_wave(stalled=50), attrs=dict(_wave()["attrs"], campaign_id="c2"))
    assert render(two, rules)["link"]["path"] == "/software/rollout"
