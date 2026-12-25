"""Providers against fake sources (spec 2026-12-11-command-center T1.3, figures.md).

The ``world_*`` builders are reused by ``test_no_sample.py``.
"""
from __future__ import annotations

import datetime
import json
from decimal import Decimal

import pytest

import connection_status
import lifecycle_cache
import maker
import recall_source
from fakes import FakeDynamoResource, FakeS3, FakeTable
from providers import Clients
from providers import connectivity, data_collection, ota, quality, recall, safety, warranty
from providers import not_connected

UTC = datetime.timezone.utc
NOW = datetime.datetime(2026, 12, 12, 12, 0, 0, tzinfo=UTC)
NOW_MS = int(NOW.timestamp() * 1000)
H = 3600
D = 86400

BUCKET = "results-bucket"
LOC = f"s3://{BUCKET}/athena/"

ENV = {
    "CRITICAL_EVENTS_TABLE_NAME": "t-critical-events",
    "VEHICLES_TABLE_NAME": "t-vehicles",
    "CAMPAIGNS_TABLE_NAME": "t-campaigns",
    "VEHICLE_CAMPAIGN_STATUS_TABLE": "t-vcs",
    "ATHENA_OUTPUT_LOC": LOC,
}


class WritableS3(FakeS3):
    """FakeS3 plus ``put_object`` so the copied ``lifecycle_cache.publish`` writes the real layout."""

    def put_object(self, *, Bucket: str, Key: str, Body: bytes, **kwargs) -> dict:
        self.objects[(Bucket, Key)] = Body
        return {}


def _iso_ms(ms: int) -> str:
    return datetime.datetime.fromtimestamp(ms / 1000, tz=UTC).isoformat()


# ── world builders ────────────────────────────────────────────────────────────

def vehicles_rows() -> list[dict]:
    rows = [
        {"vehicleId": "car-never", "fleetId": "fleet-a"},
        {"vehicleId": "car-24h", "fleetId": "fleet-a", "lastSeenAt": _iso_ms(NOW_MS - D * 1000)},
        {"vehicleId": "car-24h1", "fleetId": "fleet-a", "lastSeenAt": _iso_ms(NOW_MS - (D + 1) * 1000)},
        {"vehicleId": "car-31d", "fleetId": "fleet-b", "lastConnectedAt": Decimal(NOW_MS - 31 * D * 1000)},
        {"vehicleId": "car-live", "fleetId": "fleet-b", "connectionStatus": "connected",
         "lastSeenAt": _iso_ms(NOW_MS - 30 * 1000)},
        {"vehicleId": "car-lifecycle", "fleetId": "fleet-b", "connectionStatus": "connected",
         "connectionSource": "iot-lifecycle", "lastConnectedAt": Decimal(NOW_MS - 2 * D * 1000)},
        {"vehicleId": "car-oem1", "fleetId": "fleet-a", "oem_source": "oem1", "connectionStatus": "connected",
         "lastConnected": _iso_ms(NOW_MS - 10 * 1000)},
    ]
    # The Vehicles list (and so the Connectivity tile) only counts rows with a vin.
    return [{"vin": "VIN-" + r["vehicleId"], **r} for r in rows]


def episode(vid: str, key: str, *, status: str, detected_ms: int, notified: bool) -> dict:
    return {"vehicleId": vid, "episodeKey": key, "status": status,
            "detectedAt": Decimal(detected_ms), "notified": notified}


def episodes_rows() -> list[dict]:
    return [
        episode("car-24h", "EP#1", status="OPEN", detected_ms=NOW_MS - H * 1000, notified=True),
        episode("car-24h", "EP#2", status="CLOSED", detected_ms=NOW_MS - D * 1000, notified=False),  # boundary: in
        episode("car-31d", "EP#3", status="CLOSED", detected_ms=NOW_MS - D * 1000 - 1, notified=True),  # out
        episode("car-31d", "EP#4", status="OPEN", detected_ms=NOW_MS - 5 * D * 1000, notified=True),  # old, open
        episode("car-unknown", "EP#5", status="CLOSED", detected_ms=NOW_MS - 2 * H * 1000, notified=True),
        {"vehicleId": "car-24h", "episodeKey": "COV#engine", "status": "OPEN",
         "detectedAt": Decimal(NOW_MS), "notified": True},
        {"vehicleId": "car-24h", "episodeKey": "OPEN#x", "status": "OPEN", "detectedAt": Decimal(NOW_MS)},
    ]


def _templ(name: str, *, owner: str = "oem", status: str = "ACTIVE") -> dict:
    return {"campaignId": name, "campaignName": name, "targetArn": "template", "status": status, "owner": owner}


def _assign(name: str, car: str, *, status: str = "RUNNING", owner: str = "oem") -> dict:
    return {"campaignId": f"{name}-{car}", "campaignName": name, "targetArn": f"vehicle:{car}",
            "status": status, "owner": owner}


def campaigns_rows() -> list[dict]:
    """The staging shape (issue 2026-12-12-command-center-data-collection-campaign-count): an
    ACTIVE template per campaign, one RUNNING assignment row per car, keyed `{name}-{car}`."""
    run_cars = ["car-24h", "car-24h1", "car-31d", "car-live", "car-never"]
    return [
        _templ("camp-run"),
        # Assignment attribution varies (oem / platform); the template decides visibility.
        *[_assign("camp-run", car, owner="platform" if i % 2 else "oem") for i, car in enumerate(run_cars)],
        _templ("camp-off"),
        _assign("camp-off", "car-oem1", status="SUSPENDED"),
        # A platform-owned per-car capture: hidden from the CS screen, so not counted.
        _assign("camp-platform", "car-24h", owner="platform"),
    ]


def vcs_rows() -> list[dict]:
    return [
        {"vehicleId": "car-24h", "campaignId": "camp-run-car-24h", "syncStatus": "HEALTHY"},
        {"vehicleId": "car-24h1", "campaignId": "camp-run-car-24h1", "syncStatus": "OUTDATED"},
        {"vehicleId": "car-31d", "campaignId": "camp-run-car-31d", "syncStatus": "PENDING",
         "syncIdSince": Decimal(NOW_MS - 59 * 60 * 1000)},
        {"vehicleId": "car-live", "campaignId": "camp-run-car-live", "syncStatus": "PENDING",
         "syncIdSince": Decimal(NOW_MS - 61 * 60 * 1000)},
        {"vehicleId": "car-never", "campaignId": "camp-run-car-never", "syncStatus": "MISSING"},
        {"vehicleId": "car-oem1", "campaignId": "camp-off-car-oem1", "syncStatus": "OUTDATED"},
        {"vehicleId": "car-24h", "campaignId": "camp-platform-car-24h", "syncStatus": "OUTDATED"},
    ]


def world_ddb(**over) -> FakeDynamoResource:
    tables = {
        "t-critical-events": FakeTable("t-critical-events", pages=[episodes_rows()]),
        "t-vehicles": FakeTable("t-vehicles", pages=[vehicles_rows()[:3], vehicles_rows()[3:]]),
        "t-campaigns": FakeTable("t-campaigns", pages=[campaigns_rows()]),
        "t-vcs": FakeTable("t-vcs", pages=[vcs_rows()]),
    }
    tables.update(over)
    return FakeDynamoResource(tables)


def recall_cache(computed_at: datetime.datetime) -> dict:
    ts = computed_at.isoformat()
    cohort = [{"vin": "VIN-A1", "fleet_id": "fleet-a"}, {"vin": "VIN-B1", "fleet_id": "fleet-b"}]
    return {
        "computed_at": ts, "managed_as_of": "2026-12-01", "cohort": cohort,
        "campaigns": [
            {"campaign_id": "26V-001", "do_not_drive": True, "park_outside": False,
             "remedy_available_from": "2026-09-01", "recall_class": "safety"},
            {"campaign_id": "26V-002", "do_not_drive": False, "park_outside": True,
             "remedy_available_from": None, "recall_class": "safety"},
            {"campaign_id": "26V-003", "do_not_drive": False, "park_outside": False,
             "remedy_available_from": "2026-01-01", "recall_class": "compliance"},
        ],
        "fleet_summary": [
            {"fleet_id": "fleet-a", "campaign_id": "26V-001", "confirmed": 2, "population": 3, "remedied": 5},
            {"fleet_id": "fleet-b", "campaign_id": "26V-001", "confirmed": 1, "population": 0, "remedied": 0},
            {"fleet_id": "fleet-a", "campaign_id": "26V-002", "confirmed": 0, "population": 4, "remedied": 1},
            {"fleet_id": "fleet-b", "campaign_id": "26V-003", "confirmed": 0, "population": 0, "remedied": 7},
        ],
        "vehicle_status": [{"vin": "VIN-A1", "campaign_id": "26V-001", "remedied": False}],
        "coverage": [
            {"vin": "VIN-A1", "fleet_id": "fleet-a", "expires_within_30d": True},
            {"vin": "VIN-B1", "fleet_id": "fleet-b", "expires_within_30d": False},
        ],
        "claims": [
            {"vin": "VIN-A1", "status": "Paid", "paid_at": f"{NOW.year}-03-10", "paid_amount_usd": 1200.5},
            {"vin": "VIN-B1", "status": "Paid", "paid_at": f"{NOW.year - 1}-12-30", "paid_amount_usd": 900},
            {"vin": "VIN-B1", "status": "Paid", "paid_at": f"{NOW.year}-01-02", "paid_amount_usd": 300},
            {"vin": "VIN-A1", "status": "Submitted", "paid_at": None, "paid_amount_usd": None},
        ],
        "candidates": [
            {"vin": "VIN-A1", "claimed": False, "verdict": "approved"},
            {"vin": "VIN-B1", "claimed": False, "verdict": "requires_review"},
            {"vin": "VIN-B1", "claimed": True, "verdict": "approved"},
        ],
    }


def publish_recall_views(s3: WritableS3, cache: dict, kind: str) -> None:
    root = (lifecycle_cache.recall_views_root() if kind == lifecycle_cache.KIND_RECALL
            else lifecycle_cache.warranty_views_root())
    views = []
    for name, scope_or_fid, body in recall_source.slice_cache(cache):
        if name == "all":
            scope = {"fleetId": None}
        elif name.startswith("vin-shard-"):
            scope = {"shard": int(name[len("vin-shard-"):])}
        else:
            scope = {"fleetId": scope_or_fid}
        views.append((kind, name, scope, body))
    fleets = sorted({r["fleet_id"] for r in cache["cohort"]})
    lifecycle_cache.publish(0, views, computed_at=datetime.datetime.fromisoformat(cache["computed_at"]),
                            kinds=[kind], fleets=fleets, root=root, s3_client=s3)


def signals_payload(computed_at: datetime.datetime, n: int = 3) -> dict:
    data = [{"codeFamily": f"P0{i:03d}", "riseRatio": float(i % 7) + 0.5, "vehiclesAffected30d": i,
             "cohortDimension": "model", "cohortValue": "M"} for i in range(n)]
    return {"computedAt": computed_at.isoformat(), "data": data}


def world_s3(*, signals_n: int = 3) -> WritableS3:
    """Caches computed an hour before the real clock (the copied readers check age with it)."""
    computed = datetime.datetime.now(UTC).replace(microsecond=0) - datetime.timedelta(hours=1)
    s3 = WritableS3()
    cache = recall_cache(computed)
    publish_recall_views(s3, cache, lifecycle_cache.KIND_RECALL)
    publish_recall_views(s3, cache, lifecycle_cache.KIND_WARRANTY)
    s3.objects[(BUCKET, "athena/" + maker.CACHE_KEYS["signals"])] = signals_payload(computed, signals_n)
    return s3


@pytest.fixture
def env(monkeypatch):
    # The copied FI readers resolve ATHENA_OUTPUT_LOC from the process env, as in the Lambda.
    monkeypatch.setenv("ATHENA_OUTPUT_LOC", LOC)
    return dict(ENV)


# ── safety ────────────────────────────────────────────────────────────────────

def test_safety_counts_ep_items_only_with_24h_boundary(env):
    ddb = world_ddb()
    out = safety.read(env, Clients(ddb=ddb, s3=None), NOW)
    f = out["all"]
    assert f["status"] == "ok"
    # EP#1 (1 h, open), EP#2 (exactly 24 h), EP#5 (2 h): opened. COV# and OPEN# ignored.
    assert f["counts"] == {"opened_24h": 3, "open_now": 2, "notified_24h": 2, "not_notified_24h": 1,
                           "geofence_open_now": 0, "geofence_high_open_now": 0}  # geofencing D12
    assert f["source"] == {"kind": "ddb", "ref": "t-critical-events", "owner": "CMS"}
    assert out["fleet-a"]["counts"] == {"opened_24h": 2, "open_now": 1, "notified_24h": 1, "not_notified_24h": 1, "geofence_open_now": 0,
        "geofence_high_open_now": 0}
    assert out["fleet-b"]["counts"] == {"opened_24h": 0, "open_now": 1, "notified_24h": 0, "not_notified_24h": 0, "geofence_open_now": 0,
        "geofence_high_open_now": 0}


def test_safety_scan_is_filtered_and_projected(env):
    ddb = world_ddb()
    safety.read(env, Clients(ddb=ddb, s3=None), NOW)
    (_, kw), = ddb.tables["t-critical-events"].calls
    assert "FilterExpression" in kw
    assert kw["ExpressionAttributeNames"] == {"#st": "status", "#fam": "family", "#sev": "severity"}  # geofencing D12
    assert "#st" in kw["ProjectionExpression"]


def test_safety_truncated_scan_fails_every_scope(env):
    pages = [[episode("car-24h", f"EP#{i}", status="OPEN", detected_ms=NOW_MS, notified=True)]
             for i in range(11)]
    ddb = world_ddb(**{"t-critical-events": FakeTable("t-critical-events", pages=pages)})
    out = safety.read(env, Clients(ddb=ddb, s3=None), NOW)
    assert set(out) >= {"all", "fleet-a", "fleet-b"}
    for f in out.values():
        assert f["status"] == "failed" and f["error"] == "truncated" and f["counts"] == {}
    assert len(ddb.tables["t-critical-events"].calls) == 10


def test_safety_read_exception_is_failed_not_raised(env):
    ddb = world_ddb(**{"t-critical-events": FakeTable("t-critical-events", fail=RuntimeError("boom"))})
    out = safety.read(env, Clients(ddb=ddb, s3=None), NOW)
    assert out["all"]["status"] == "failed" and out["all"]["error"] == "RuntimeError"
    assert all(f["status"] == "failed" for f in out.values())


# ── connectivity ──────────────────────────────────────────────────────────────

def test_connectivity_windows_and_states(env):
    out = connectivity.read(env, Clients(ddb=world_ddb(), s3=None), NOW)
    f = out["all"]
    assert f["status"] == "ok"
    assert f["source"]["ref"] == "t-vehicles"
    # connected: car-live only (lifecycle car is 2 days stale, oem1 never connected).
    # never: car-never. silent: car-24h1, car-lifecycle (2 d). Not silent: car-24h (exactly 24 h),
    # car-31d (past active), car-oem1 (10 s). active: everyone seen within 30 days (5).
    assert f["counts"] == {"total": 7, "connected": 1, "never": 1, "silent_24h": 2, "active": 5}


def test_connectivity_fleets_sum_to_all(env):
    out = connectivity.read(env, Clients(ddb=world_ddb(), s3=None), NOW)
    assert set(out) == {"all", "fleet-a", "fleet-b"}
    for k in out["all"]["counts"]:
        assert out["fleet-a"]["counts"][k] + out["fleet-b"]["counts"][k] == out["all"]["counts"][k]


def test_connectivity_never_seen_is_not_silent(env):
    ddb = world_ddb(**{"t-vehicles": FakeTable("t-vehicles", pages=[[{"vin": "VIN-x", "vehicleId": "x", "fleetId": "f"}]])})
    f = connectivity.read(env, Clients(ddb=ddb, s3=None), NOW)["all"]
    assert f["counts"] == {"total": 1, "connected": 0, "never": 1, "silent_24h": 0, "active": 0}


def test_connectivity_windows_match_thresholds_doc(thresholds_doc):
    tile = thresholds_doc["tiles"]["connectivity"]
    assert connectivity.SILENT_AFTER_S == tile["silent_after_s"]
    assert connectivity.ACTIVE_WITHIN_S == tile["active_within_s"]


def test_connectivity_uses_the_copied_resolver():
    assert connectivity.connection_status is connection_status


def test_connectivity_counts_only_rows_the_vehicles_list_shows(env):
    """Same eligibility as ``vehicle_record.list_page``: a vin, a fleetId, first row per vin."""
    silent = {"connectionStatus": "disconnected", "lastSeenAt": _iso_ms(NOW_MS - 2 * D * 1000)}
    live = {"connectionStatus": "connected", "lastSeenAt": _iso_ms(NOW_MS - 30 * 1000)}
    rows = [
        {"vin": "V1", "vehicleId": "c1", "fleetId": "fleet-a", **silent},
        {"vin": "V2", "vehicleId": "c2", **silent},                        # no fleet: not listed
        {"vin": "", "vehicleId": "c3", "fleetId": "fleet-a", **silent},    # no vin: not listed
        {"vehicleId": "c4", "fleetId": "fleet-a", **silent},               # no vin: not listed
        {"vin": "V5", "vehicleId": "c5", "fleetId": "fleet-a", **live},
        {"vin": "V5", "vehicleId": "c5b", "fleetId": "fleet-a", **silent},  # duplicate: first row wins
        {"vin": "V6", "vehicleId": "c6", **silent},                        # first V6 row has no fleet
        {"vin": "V6", "vehicleId": "c6b", "fleetId": "fleet-a", **silent},
    ]
    ddb = world_ddb(**{"t-vehicles": FakeTable("t-vehicles", pages=[rows])})
    out = connectivity.read(env, Clients(ddb=ddb, s3=None), NOW)
    assert out["all"]["counts"] == {"total": 2, "connected": 1, "never": 0, "silent_24h": 1, "active": 2}
    assert out["fleet-a"]["counts"] == out["all"]["counts"]


def test_connectivity_projects_vin(env):
    ddb = world_ddb()
    connectivity.read(env, Clients(ddb=ddb, s3=None), NOW)
    kw = ddb.tables["t-vehicles"].calls[0][1]
    assert "vin" in {f.strip() for f in kw["ProjectionExpression"].split(",")}


def test_vehicles_page_cap_matches_the_vehicles_list():
    # vehicle_record.scan_vehicles stops at 50 pages (503); the tile must not count past it.
    from providers import _common
    assert _common.VEHICLES_MAX_PAGES == 50


@pytest.mark.parametrize("mod", [connectivity, safety, data_collection, recall, warranty])
def test_given_vehicles_are_used_without_a_scan(env, mod):
    ddb = world_ddb(**{"t-vehicles": FakeTable("t-vehicles", allow_scan=False)})
    given = mod.read(env, Clients(ddb=ddb, s3=world_s3()), NOW, vehicles=vehicles_rows())
    scanned = mod.read(env, Clients(ddb=world_ddb(), s3=world_s3()), NOW)
    assert ddb.tables["t-vehicles"].calls == []
    assert given.keys() == scanned.keys()
    for s in given:
        assert given[s]["status"] == "ok", (mod.__name__, s)
        assert given[s]["counts"] == scanned[s]["counts"], (mod.__name__, s)


def test_connectivity_read_exception(env):
    ddb = world_ddb(**{"t-vehicles": FakeTable("t-vehicles", fail=ValueError("x"))})
    out = connectivity.read(env, Clients(ddb=ddb, s3=None), NOW)
    assert all(f["status"] == "failed" and f["error"] == "ValueError" for f in out.values())


# ── data collection ───────────────────────────────────────────────────────────

def test_data_collection_active_campaigns_and_pending_grace(env):
    out = data_collection.read(env, Clients(ddb=world_ddb(), s3=None), NOW)
    f = out["all"]
    assert f["status"] == "ok"
    assert f["source"]["ref"] == "t-vcs"
    # camp-off (no RUNNING car) and camp-platform (not OEM-visible) ignored. HEALTHY 1; behind: OUTDATED, MISSING, PENDING 61 min = 3; PENDING 59 min neither.
    assert f["counts"] == {"active_campaigns": 1, "assigned": 5, "healthy": 1, "behind": 3}
    assert f["groups"] == {"camp-run": {"counts": {"assigned": 5, "healthy": 1, "behind": 3}, "attrs": {}}}
    assert out["fleet-a"]["counts"]["assigned"] == 3
    assert out["fleet-b"]["counts"] == {"active_campaigns": 1, "assigned": 2, "healthy": 0, "behind": 1}


def test_data_collection_running_campaign_without_status_rows_is_counted(env, thresholds_doc):
    """The tile's "Active campaigns" counts every active campaign in `all`, even one with no
    status rows yet, as the campaigns screen lists it (review cycle 2)."""
    import thresholds
    rows = campaigns_rows() + [_templ("camp-new"), _assign("camp-new", "car-new")]
    ddb = world_ddb(**{"t-campaigns": FakeTable("t-campaigns", pages=[rows])})
    out = data_collection.read(env, Clients(ddb=ddb, s3=None), NOW)
    assert out["all"]["counts"]["active_campaigns"] == 2
    assert out["all"]["groups"]["camp-new"]["counts"] == {"assigned": 0, "healthy": 0, "behind": 0}
    assert "camp-new" not in out["fleet-a"]["groups"]
    rule = thresholds.load(thresholds_doc)["tiles"]["data_collection"]
    tile = thresholds.render("data_collection", out["all"], rule, None, NOW, None)
    sup = {x["label"]: x["value"] for x in tile["supporting"]}
    assert sup["Active campaigns"] == 2


def test_data_collection_counts_campaigns_not_assignment_rows(env):
    """37 RUNNING assignment rows over 4 campaigns is 4 campaigns (issue
    2026-12-12-command-center-data-collection-campaign-count). The live shape: templates are
    ACTIVE, never RUNNING; per-car rows are RUNNING."""
    rows = []
    for n, cars in (("c1", 15), ("c2", 18), ("c3", 1)):
        rows += [_templ(n)] + [_assign(n, f"v{n}-{i}") for i in range(cars)]
    rows += [_templ("c4")] + [_assign("c4", f"v4-{i}", owner="platform") for i in range(3)]
    rows += [_templ("c-idle")]  # ACTIVE template, no RUNNING car: not active
    rows += [_templ("c-stopped"), _assign("c-stopped", "v-s", status="STOPPED"),
             _assign("c-stopped", "v-t", status="SUSPENDED")]  # no RUNNING car: not active
    rows += [_templ("c-fleet"), {**_assign("c-fleet", "x"), "campaignId": "c-fleet-F1", "targetArn": "fleet:F1"},
             _templ("c-tmpl-running", status="RUNNING")]  # no RUNNING vehicle: row: not active
    ddb = world_ddb(**{"t-campaigns": FakeTable("t-campaigns", pages=[rows])})
    out = data_collection.read(env, Clients(ddb=ddb, s3=None), NOW)
    assert out["all"]["counts"]["active_campaigns"] == 4
    assert set(out["all"]["groups"]) == {"c1", "c2", "c3", "c4"}


def test_data_collection_visibility_follows_the_campaigns_screen(env):
    """Only campaigns the CS screen shows count (`filterOemOwnedGroups`): template owner oem, or
    with no template any row oem. A platform-only campaign and a fleet-owned template are out."""
    rows = [_assign("p-only", "car-24h", owner="platform"),
            _templ("fleet-owned", owner="fleet"), _assign("fleet-owned", "car-24h1"),
            _assign("no-templ-oem", "car-never", owner="oem")]
    vcs = [{"vehicleId": "car-24h", "campaignId": "p-only-car-24h", "syncStatus": "OUTDATED"},
           {"vehicleId": "car-24h1", "campaignId": "fleet-owned-car-24h1", "syncStatus": "OUTDATED"},
           {"vehicleId": "car-never", "campaignId": "no-templ-oem-car-never", "syncStatus": "MISSING"}]
    ddb = world_ddb(**{"t-campaigns": FakeTable("t-campaigns", pages=[rows]),
                       "t-vcs": FakeTable("t-vcs", pages=[vcs])})
    out = data_collection.read(env, Clients(ddb=ddb, s3=None), NOW)
    assert out["all"]["counts"]["active_campaigns"] == 1
    assert out["all"]["counts"]["behind"] == 1
    assert set(out["all"]["groups"]) == {"no-templ-oem"}


def test_data_collection_expired_car_is_not_behind(env):
    """Spec 2026-12-23-campaign-schedule Fix Group 4: the campaign-sync processor writes EXPIRED for a car that
    dropped a campaign whose schedule ended. That is not behind. Mutant caught: EXPIRED added to ``_BEHIND``."""
    rows = [_templ("sched"), _assign("sched", "car-a"), _assign("sched", "car-b")]
    vcs = [{"vehicleId": "car-a", "campaignId": "sched-car-a", "syncStatus": "EXPIRED"},
           {"vehicleId": "car-b", "campaignId": "sched-car-b", "syncStatus": "MISSING"}]
    ddb = world_ddb(**{"t-campaigns": FakeTable("t-campaigns", pages=[rows]),
                       "t-vcs": FakeTable("t-vcs", pages=[vcs])})
    out = data_collection.read(env, Clients(ddb=ddb, s3=None), NOW)
    assert out["all"]["groups"]["sched"]["counts"] == {"assigned": 2, "healthy": 0, "behind": 1}


def test_data_collection_counts_every_assignment_of_an_active_campaign(env):
    """An active campaign's cars are the status rows of all its rows, as the screen's
    `GET /campaigns?name=` read counts them; so a SUSPENDED car's OUTDATED row counts."""
    rows = campaigns_rows() + [_assign("camp-run", "car-oem1", status="SUSPENDED")]
    vcs = vcs_rows() + [{"vehicleId": "car-oem1", "campaignId": "camp-run-car-oem1", "syncStatus": "OUTDATED"}]
    ddb = world_ddb(**{"t-campaigns": FakeTable("t-campaigns", pages=[rows]),
                       "t-vcs": FakeTable("t-vcs", pages=[vcs])})
    out = data_collection.read(env, Clients(ddb=ddb, s3=None), NOW)
    assert out["all"]["groups"]["camp-run"]["counts"] == {"assigned": 6, "healthy": 1, "behind": 4}


def test_data_collection_campaigns_scan_projects_the_rule_fields(env):
    """The fake ignores ProjectionExpression, so pin it: dropping owner/targetArn/campaignName
    would make every campaign invisible or idle in production (review p213 cycle 1)."""
    ddb = world_ddb()
    data_collection.read(env, Clients(ddb=ddb, s3=None), NOW)
    kw = ddb.tables["t-campaigns"].calls[0][1]
    names = kw.get("ExpressionAttributeNames", {})
    fields = {names.get(f.strip(), f.strip()) for f in kw["ProjectionExpression"].split(",")}
    assert {"campaignId", "campaignName", "targetArn", "status", "owner"} <= fields


def test_data_collection_grace_matches_thresholds_doc(thresholds_doc):
    assert data_collection.PENDING_GRACE_S == thresholds_doc["tiles"]["data_collection"]["pending_grace_s"]


def test_data_collection_read_exception(env):
    ddb = world_ddb(**{"t-campaigns": FakeTable("t-campaigns", fail=KeyError("x"))})
    out = data_collection.read(env, Clients(ddb=ddb, s3=None), NOW)
    assert all(f["status"] == "failed" and f["error"] == "KeyError" for f in out.values())


# ── quality ───────────────────────────────────────────────────────────────────

def test_quality_rows_from_cache_capped_and_sorted(env):
    s3 = world_s3(signals_n=600)
    out = quality.read(env, Clients(ddb=None, s3=s3), NOW)
    assert set(out) == {"all"}
    f = out["all"]
    assert f["status"] == "ok"
    payload = s3.objects[(BUCKET, "athena/" + maker.CACHE_KEYS["signals"])]
    assert f["computed_at"] == payload["computedAt"].replace("+00:00", "Z")
    assert len(f["rows"]) == 500
    rises = [r["rise"] for r in f["rows"]]
    assert rises == sorted(rises, reverse=True)
    assert set(f["rows"][0]) == {"rise", "affected", "family"}
    assert f["source"] == {"kind": "s3_cache", "ref": "athena/" + maker.CACHE_KEYS["signals"],
                           "owner": "Fleet Intelligence"}


def test_quality_no_payload_is_failed_with_reason(env):
    out = quality.read(env, Clients(ddb=None, s3=FakeS3()), NOW)
    assert out["all"]["status"] == "failed" and out["all"]["error"] == "not_computed"


def test_quality_stale_payload_is_ok(env, monkeypatch):
    payload = signals_payload(NOW, 2)
    monkeypatch.setattr(quality.maker, "load_cache",
                        lambda name, s3_client=None: (payload, payload["computedAt"], "stale"))
    f = quality.read(env, Clients(ddb=None, s3=None), NOW)["all"]
    assert f["status"] == "ok" and len(f["rows"]) == 2


def test_quality_stale_without_payload_is_failed(env, monkeypatch):
    monkeypatch.setattr(quality.maker, "load_cache", lambda name, s3_client=None: (None, "x", "stale"))
    f = quality.read(env, Clients(ddb=None, s3=None), NOW)["all"]
    assert f["status"] == "failed" and f["error"] == "stale"


# ── recall / warranty ─────────────────────────────────────────────────────────

def test_recall_all_and_fleet_scopes(env):
    s3 = world_s3()
    out = recall.read(env, Clients(ddb=world_ddb(), s3=s3), NOW)
    f = out["all"]
    assert f["status"] == "ok", f
    assert f["source"]["kind"] == "s3_cache" and f["source"]["ref"] == "athena/_cache/fi-recall-views-v1/"
    # 26V-001: 3+3+5 = 11 total, 5 remedied (open, dnd). 26V-002: 5 total, 1 remedied (open, po).
    # 26V-003: 7/7 remedied (closed).
    assert f["counts"] == {"campaigns_open": 2, "unremedied": 10, "dnd_campaigns": 1, "po_campaigns": 1}
    assert f["groups"]["26V-001"] == {"counts": {"total": 11, "remedied": 5},
                                     "attrs": {"remedy_available_from": "2026-09-01",
                                               "do_not_drive": True, "park_outside": False}}
    assert f["computed_at"] is not None and f["computed_at"].endswith("Z")
    assert out["fleet-b"]["counts"] == {"campaigns_open": 1, "unremedied": 1, "dnd_campaigns": 1,
                                        "po_campaigns": 0}
    assert out["fleet-a"]["counts"]["unremedied"] == 9


def test_recall_fleet_without_cars_gets_zeros(env):
    rows = vehicles_rows() + [{"vehicleId": "car-z", "fleetId": "fleet-empty"}]
    ddb = world_ddb(**{"t-vehicles": FakeTable("t-vehicles", pages=[rows])})
    out = recall.read(env, Clients(ddb=ddb, s3=world_s3()), NOW)
    assert out["fleet-empty"]["status"] == "ok"
    assert out["fleet-empty"]["counts"] == {"campaigns_open": 0, "unremedied": 0, "dnd_campaigns": 0,
                                            "po_campaigns": 0}


def test_recall_fleet_view_missing_is_failed(env):
    s3 = world_s3()
    gone = [k for k in s3.objects if "/recall/fleet-" in k[1]][0]
    del s3.objects[gone]
    out = recall.read(env, Clients(ddb=world_ddb(), s3=s3), NOW)
    failed = [s for s, f in out.items() if f["status"] == "failed"]
    # FakeS3 raises KeyError for a missing key; the copied reader reports that as read_failed.
    assert len(failed) == 1 and out[failed[0]]["error"] == "read_failed"


def test_recall_no_manifest_fails_every_scope(env):
    out = recall.read(env, Clients(ddb=world_ddb(), s3=WritableS3()), NOW)
    assert set(out) == {"all", "fleet-a", "fleet-b"}
    assert all(f["status"] == "failed" and f["error"] == "read_failed" for f in out.values())


def test_warranty_all_and_fleet(env):
    out = warranty.read(env, Clients(ddb=world_ddb(), s3=world_s3()), NOW)
    f = out["all"]
    assert f["status"] == "ok", f
    assert f["source"]["ref"] == "athena/_cache/fi-warranty-views-v1/"
    assert f["counts"] == {"recovered_ytd_usd": 1500.5, "candidates_unfiled": 2, "candidates_expiring_30d": 1,
                           "coverage_expiring_30d_vehicles": 1, "paid_claims_ytd": 2}
    assert out["fleet-b"]["counts"] == {"recovered_ytd_usd": 300, "candidates_unfiled": 1,
                                        "candidates_expiring_30d": 0, "coverage_expiring_30d_vehicles": 0,
                                        "paid_claims_ytd": 1}


def test_warranty_read_exception(env):
    out = warranty.read(env, Clients(ddb=world_ddb(), s3=FakeS3(fail=RuntimeError("x"))), NOW)
    assert all(f["status"] == "failed" for f in out.values())


# ── not connected ─────────────────────────────────────────────────────────────

def test_ota_unset_is_not_connected(env):
    out = ota.read(env, Clients(ddb=FakeDynamoResource({}), s3=None), NOW)
    assert out["all"]["status"] == "not_connected"
    assert out["all"]["integration_point"] == "OTA campaigns (SDV OTA v1a tables) are not deployed on this stage"


# Set: the reader (test_ota_provider.py, T5.1).


@pytest.mark.parametrize("tile,text", [
    ("service", "Repair orders opened from platform recommendations (a DMS-published count)"),
    ("build", "Factory build record (vehicle registration at end of line, stop-ship holds)"),
    ("order", "Order book (OEM order management or dealer sales system)"),
])
def test_not_connected_tiles(env, tile, text):
    out = getattr(not_connected, tile).read(env, Clients(ddb=None, s3=None), NOW)
    assert out == {"all": out["all"]}
    assert out["all"]["id"] == tile and out["all"]["integration_point"] == text


def test_payloads_carry_no_vehicle_or_fleet_values(env):
    """No vehicleId, VIN or fleetId value inside any figures (fleet ids are only scope keys)."""
    clients = Clients(ddb=world_ddb(), s3=world_s3())
    for mod in (safety, connectivity, data_collection, quality, recall, warranty):
        for scope, figures in mod.read(env, clients, NOW).items():
            blob = json.dumps(figures, default=str)
            for token in ("car-", "VIN-", "fleet-a", "fleet-b"):
                assert token not in blob, (mod.__name__, scope, token)
