"""Tests for population_refresh (spec D, G8-D6, task 8.1 part B).

Fake Athena: patch health_refresh._rows to return per-SQL string rows.
Fake DDB for findings; fake S3 records puts. No AWS calls.
"""
from __future__ import annotations

import datetime
import io
import json
import os
from unittest.mock import MagicMock, patch

import pytest

# Set per test and restored after (not at module level): a module-level
# os.environ.setdefault ran at collection and leaked ATHENA_OUTPUT_LOC into every
# later test in the session, so routes in other files tried real S3 cache reads
# (11 teardown errors from the FI no-real-AWS guard; FI CMS release prep 2026-10-19).
_MODULE_ENV = {
    "ADP_STAGE": "staging",
    "ATHENA_WORKGROUP": "test-wg",
    "ATHENA_OUTPUT_LOC": "s3://test-bucket/fi/",
}


@pytest.fixture(autouse=True)
def _module_env(monkeypatch):
    for k, v in _MODULE_ENV.items():
        if k not in os.environ:
            monkeypatch.setenv(k, v)


from services.fleet_intelligence import adp_rollup as _ar, maker, population_refresh

_NOW = datetime.datetime(2026, 10, 10, 12, 0, 0, tzinfo=datetime.timezone.utc)

# Saved before the autouse fixture patches the module attribute.
_real_issued_campaigns_table = population_refresh._issued_campaigns_table

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

class _FakeS3:
    def __init__(self):
        self.puts: dict[tuple[str, str], bytes] = {}
    def put_object(self, *, Bucket, Key, Body, **_kw):
        self.puts[(Bucket, Key)] = Body if isinstance(Body, bytes) else Body
        return {}
    def get_object(self, *, Bucket, Key):
        body = self.puts.get((Bucket, Key))
        if body is None:
            raise KeyError("NoSuchKey")
        return {"Body": io.BytesIO(body)}


@pytest.fixture(autouse=True)
def _patch_issued_table(monkeypatch):
    """Default: _issued_campaigns_table returns an empty-Scan table.

    Individual tests may override by patching population_refresh._issued_campaigns_table
    directly after this fixture has run.
    """
    empty_tbl = MagicMock()
    empty_tbl.scan.return_value = {"Items": []}
    monkeypatch.setattr(population_refresh, "_issued_campaigns_table", lambda: empty_tbl)


def _fake_ddb(findings=None):
    ddb = MagicMock()
    items = []
    for f in (findings or []):
        items.append({
            "finding_id": {"S": f["finding_id"]},
            "fleet_id": {"S": f["fleet_id"]},
            "agent_id": {"S": "agent-2-vehicle-health"},
            "finding_kind": {"S": "health." + f["kind"]},
            "severity": {"S": f["severity"]},
            "expires_at": {"S": "2099-01-01T00:00:00+00:00"},
            "vin": {"S": f["vin"]},
        })
    ddb.query.return_value = {"Items": items}
    return ddb


def _sql_key(sql: str) -> str:
    """Identify SQL by its FROM clause content."""
    sql_lower = sql.lower()
    if "fault_patterns p" in sql_lower and "vehicle_build_components" in sql_lower:
        return "build"
    if "fault_patterns p" in sql_lower and "vehicle_identity" in sql_lower:
        return "sample"
    if "fault_patterns" in sql_lower:
        return "patterns"
    if "quality_signals" in sql_lower:
        return "signals"
    if "digital_thread" in sql_lower:
        return "threads"
    if "ota_campaigns_issued" in sql_lower:
        return "campaigns_issued"
    if "ota_campaigns" in sql_lower:
        return "campaigns_gen"
    if "vin_cms_fleet" in sql_lower:
        return "managed_vins"
    return "unknown"


# ---------------------------------------------------------------------------
# read_signals
# ---------------------------------------------------------------------------
_SIGNAL_ROW = {
    "code_family": "P0420", "cohort_dimension": "model", "cohort_value": "Meridian MX5",
    "rate_30d": "0.023", "rate_90d": "0.019", "rise_ratio": "1.21",
    "events_30d": "45", "vehicles_affected_30d": "38",
    "first_signal_date": "2026-09-01", "parameters_version": "v2",
}


def test_read_signals_output():
    with patch("services.fleet_intelligence.health_refresh._rows", return_value=[_SIGNAL_ROW]):
        rows = population_refresh.read_signals(MagicMock())
    assert len(rows) == 1
    r = rows[0]
    assert r["codeFamily"] == "P0420"
    assert r["cohortDimension"] == "model"
    assert r["cohortValue"] == "Meridian MX5"
    assert abs(r["rate30d"] - 0.023) < 1e-9
    assert r["events30d"] == 45
    assert r["firstSignalDate"] == "2026-09-01"
    assert r["parametersVersion"] == "v2"


def test_read_signals_null_required_raises():
    bad = {**_SIGNAL_ROW, "code_family": None}
    with patch("services.fleet_intelligence.health_refresh._rows", return_value=[bad]):
        with pytest.raises(ValueError):
            population_refresh.read_signals(MagicMock())


# ---------------------------------------------------------------------------
# read_threads
# ---------------------------------------------------------------------------
_THREAD_ROW_V2 = {
    "thread_id": "T-001", "version": "2", "status": "decided", "code_family": "P0420",
    "cause_dimension": "model_year", "cause_value": "2023",
    "detection_method": "fault_pattern", "rate_ratio": "3.5", "p_value": "0.002",
    "option_id": "OPT-A", "option_remedy_type": "software_update", "decision_outcome": "approved",
    "decided_at": "2026-10-01", "affected_vins_count": "42", "affected_vins_sha256": "abc",
    "affected_vins_s3_key": "s3://x/y", "campaign_type": "software_update",
    "campaign_status": "draft", "software_campaign_id": "SW-001", "recall_campaign_id": None,
    "decided_by_kind": "engineer", "notes": "routine fix",
}


def test_read_threads_output():
    with patch("services.fleet_intelligence.health_refresh._rows", return_value=[_THREAD_ROW_V2]):
        rows = population_refresh.read_threads(MagicMock())
    assert len(rows) == 1
    r = rows[0]
    assert r["threadId"] == "T-001"
    assert r["version"] == 2
    assert r["status"] == "decided"
    assert abs(r["rateRatio"] - 3.5) < 1e-9
    assert r["decisionOutcome"] == "approved"
    assert r["decidedByKind"] == "engineer"
    assert r["notes"] == "routine fix"
    assert r["recallCampaignId"] is None


def test_read_threads_null_required_raises():
    bad = {**_THREAD_ROW_V2, "thread_id": None}
    with patch("services.fleet_intelligence.health_refresh._rows", return_value=[bad]):
        with pytest.raises(ValueError):
            population_refresh.read_threads(MagicMock())


def test_threads_sql_no_decided_by_sub():
    assert "decided_by_sub" not in population_refresh._SQL_THREADS


def test_threads_sql_has_rn_1():
    """N7: the row-number filter must be present so threads deduplicate by latest version."""
    assert "rn = 1" in population_refresh._SQL_THREADS


def test_managed_vins_sql_has_tier_managed():
    """N4: the tier filter must be present so only managed VINs are counted."""
    assert "f.tier = 'managed'" in population_refresh._SQL_MANAGED_VINS


# ---------------------------------------------------------------------------
# read_campaigns
# ---------------------------------------------------------------------------
_GEN_ROW = {
    "campaign_id": "GEN-001", "campaign_name": "Recall 2026-10",
    "release_version": "v3.2", "target_model": "Meridian MX5",
    "target_model_year_min": "2022", "target_model_year_max": "2024",
    "dispatch_start_date": "2026-10-15",
}
# DynamoDB native-type item (engineering interface § 12, written by digital_thread_writer).
_ISSUED_DDB_ITEM = {
    "campaign_id": "ISS-001", "thread_id": "T-001", "status": "draft",
    "release_version": "v3.2",
    "target_models": ["Meridian MX5", "Meridian MX7"],  # DDB list of strings
    "target_model_year_min": 2022, "target_model_year_max": 2024,
    "target_plants": ["Plant-A", "Plant-B"],
    "target_component_lots": None,
    "over_the_air": True,
    "lead_time_weeks": 4, "affected_vins_count": 150,
    "created_at": "2026-09-01", "issued_at": None,
}


def _fake_issued_table(items):
    """Return a fake DDB table whose Scan() pages through items in one batch."""
    tbl = MagicMock()
    tbl.scan.return_value = {"Items": items}
    return tbl


def test_read_campaigns_generated_output():
    def _rows(sql, *a, **kw):
        key = _sql_key(sql)
        if key == "campaigns_gen":
            return [_GEN_ROW]
        return []
    with patch("services.fleet_intelligence.health_refresh._rows", side_effect=_rows), \
         patch.object(population_refresh, "_issued_campaigns_table",
                      return_value=_fake_issued_table([])):
        rows = population_refresh.read_campaigns(MagicMock())
    gen = next(r for r in rows if r["campaignId"] == "GEN-001")
    assert gen["status"] == "generated"
    assert gen["targetModels"] == ["Meridian MX5"]
    assert gen["createdAt"] == "2026-10-15"
    assert gen["threadId"] is None
    assert gen["overTheAir"] is None


def test_read_campaigns_issued_output():
    def _rows(sql, *a, **kw):
        key = _sql_key(sql)
        if key == "campaigns_gen":
            return []
        return []
    with patch("services.fleet_intelligence.health_refresh._rows", side_effect=_rows), \
         patch.object(population_refresh, "_issued_campaigns_table",
                      return_value=_fake_issued_table([_ISSUED_DDB_ITEM])):
        rows = population_refresh.read_campaigns(MagicMock())
    iss = next(r for r in rows if r["campaignId"] == "ISS-001")
    assert iss["status"] == "draft"
    assert iss["targetModels"] == ["Meridian MX5", "Meridian MX7"]
    assert iss["targetPlants"] == ["Plant-A", "Plant-B"]
    assert iss["targetComponentLots"] is None
    assert iss["overTheAir"] is True
    assert iss["leadTimeWeeks"] == 4


# CMS PO prompt 442: the targets ADP's writer puts on a software campaign draft (prompt 433;
# engineering interface § 12) reach CS: build window and software versions as well as models,
# years, plants and lots. o1's draft (supplier lot cause) and a build-window and a software-version
# draft, in the shapes the writer stores (DynamoDB numbers as Decimal, empty targets as None).
from decimal import Decimal  # noqa: E402

_O1_DRAFT = {
    "campaign_id": "MRD-SW-2026-ABC123", "thread_id": "thread-0123456789abcdef", "status": "approved",
    "remedy_type": "software_update",
    "target_models": ["Trailwind", "Azimuth", "Windrose", "Crestwind", "Zephyr", "Sirocco", "Mistral"],
    "target_model_year_min": Decimal("0"), "target_model_year_max": Decimal("9999"),
    "target_plants": None, "target_build_from": None, "target_build_to": None,
    "target_component_lots": ["SUP-B/DUI-L05-B"], "target_software_versions": None,
    "over_the_air": True, "lead_time_weeks": Decimal("2"), "affected_vins_count": Decimal("32"),
    "created_at": "2026-11-12T00:10:00+00:00", "issued_at": "2026-11-12T00:20:00+00:00",
}
_BUILD_DRAFT = {**_O1_DRAFT, "campaign_id": "MRD-SW-2026-BLD001", "status": "draft", "issued_at": None,
                "target_component_lots": None,
                "target_build_from": "2023-03-01", "target_build_to": "2023-05-31"}
_SW_DRAFT = {**_O1_DRAFT, "campaign_id": "MRD-SW-2026-SWV001", "status": "draft", "issued_at": None,
             "target_component_lots": None, "target_software_versions": ["3.2.1"]}


def _issued_rows(items):
    with patch("services.fleet_intelligence.health_refresh._rows", return_value=[]), \
         patch.object(population_refresh, "_issued_campaigns_table",
                      return_value=_fake_issued_table(items)):
        return {r["campaignId"]: r for r in population_refresh.read_campaigns(MagicMock())}


def test_read_campaigns_issued_carries_every_target_the_writer_stores():
    rows = _issued_rows([_O1_DRAFT, _BUILD_DRAFT, _SW_DRAFT])
    o1 = rows["MRD-SW-2026-ABC123"]
    assert o1["targetModels"] == ["Trailwind", "Azimuth", "Windrose", "Crestwind", "Zephyr", "Sirocco", "Mistral"]
    assert (o1["targetModelYearMin"], o1["targetModelYearMax"]) == (0, 9999)
    assert o1["targetComponentLots"] == ["SUP-B/DUI-L05-B"]
    assert (o1["targetPlants"], o1["targetBuildFrom"], o1["targetBuildTo"], o1["targetSoftwareVersions"]) \
        == (None, None, None, None)
    assert o1["affectedVinsCount"] == 32
    assert (o1["status"], o1["issuedAt"]) == ("approved", "2026-11-12T00:20:00+00:00")
    build = rows["MRD-SW-2026-BLD001"]
    assert (build["targetBuildFrom"], build["targetBuildTo"]) == ("2023-03-01", "2023-05-31")
    assert build["targetComponentLots"] is None and build["targetSoftwareVersions"] is None
    sw = rows["MRD-SW-2026-SWV001"]
    assert sw["targetSoftwareVersions"] == ["3.2.1"]
    assert (sw["targetBuildFrom"], sw["targetBuildTo"]) == (None, None)


def test_read_campaigns_an_older_row_without_the_new_targets_reads_them_as_absent():
    """A row written before ADP's prompt 433 has no target_build_* / target_software_versions."""
    iss = _issued_rows([_ISSUED_DDB_ITEM])["ISS-001"]
    assert (iss["targetBuildFrom"], iss["targetBuildTo"], iss["targetSoftwareVersions"]) == (None, None, None)


def test_read_campaigns_generated_rows_have_no_build_window_or_software_targets():
    with patch("services.fleet_intelligence.health_refresh._rows",
               side_effect=lambda sql, *a, **kw: [_GEN_ROW] if _sql_key(sql) == "campaigns_gen" else []), \
         patch.object(population_refresh, "_issued_campaigns_table", return_value=_fake_issued_table([])):
        gen = next(r for r in population_refresh.read_campaigns(MagicMock()) if r["campaignId"] == "GEN-001")
    assert (gen["targetBuildFrom"], gen["targetBuildTo"], gen["targetSoftwareVersions"]) == (None, None, None)


def test_the_route_projection_passes_the_build_window_and_software_versions():
    rows = _issued_rows([_BUILD_DRAFT, _SW_DRAFT])
    build = maker.project_campaign(rows["MRD-SW-2026-BLD001"])
    assert (build["targetBuildFrom"], build["targetBuildTo"]) == ("2023-03-01", "2023-05-31")
    assert build["targetSoftwareVersions"] is None
    sw = maker.project_campaign(rows["MRD-SW-2026-SWV001"])
    assert sw["targetSoftwareVersions"] == ["3.2.1"]
    # Wrong shapes read as absent, as for the other targets.
    bad = maker.project_campaign({**rows["MRD-SW-2026-SWV001"], "targetSoftwareVersions": "3.2.1",
                                  "targetBuildFrom": 20230301})
    assert bad["targetSoftwareVersions"] is None and bad["targetBuildFrom"] is None


def test_read_campaigns_issued_paged_scan():
    """B-W1: Scan pages; cap exceeded raises; no Athena query for issued."""
    # Three pages, each keyed on the previous page's LastEvaluatedKey, so a scan that resumes from
    # a stale key (page 1's on every later request, mutant a-M4) or from none (A3) fails here.
    keys = [None, {"campaign_id": "ISS-001"}, {"campaign_id": "ISS-002"}]
    pages = [
        [_ISSUED_DDB_ITEM],
        [{**_ISSUED_DDB_ITEM, "campaign_id": "ISS-002"}],
        [{**_ISSUED_DDB_ITEM, "campaign_id": "ISS-003"}],
    ]
    calls = []

    def _multi_page_scan(**kwargs):
        calls.append(kwargs)
        n = len(calls) - 1
        assert n < len(pages), f"Scan request {n + 1} after the last page: {kwargs!r}"
        # Fail on the test's own assertion, not through the refresh's page-cap RuntimeError.
        assert kwargs.get("ExclusiveStartKey") == keys[n], (
            f"Scan request {n + 1} resumed from {kwargs.get('ExclusiveStartKey')!r}, "
            f"expected {keys[n]!r}")
        out = {"Items": pages[n]}
        if n + 1 < len(pages):
            out["LastEvaluatedKey"] = keys[n + 1]
        return out

    tbl = MagicMock()
    tbl.scan.side_effect = _multi_page_scan
    with patch("services.fleet_intelligence.health_refresh._rows", return_value=[]), \
         patch.object(population_refresh, "_issued_campaigns_table", return_value=tbl):
        rows = population_refresh.read_campaigns(MagicMock())
    ids = sorted(r["campaignId"] for r in rows if r["campaignId"].startswith("ISS"))
    assert ids == ["ISS-001", "ISS-002", "ISS-003"]
    assert tbl.scan.call_count == 3


def test_read_campaigns_issued_scan_page_cap_raises():
    """B-W1: exceeding _MAX_ISSUED_SCAN_PAGES raises RuntimeError."""
    def _always_has_more(**kwargs):
        return {"Items": [], "LastEvaluatedKey": {"campaign_id": "x"}}
    tbl = MagicMock()
    tbl.scan.side_effect = _always_has_more
    with patch("services.fleet_intelligence.health_refresh._rows", return_value=[]), \
         patch.object(population_refresh, "_issued_campaigns_table", return_value=tbl):
        with pytest.raises(RuntimeError, match="page cap"):
            population_refresh.read_campaigns(MagicMock())


def test_read_campaigns_invalid_status_raises():
    bad_item = {**_ISSUED_DDB_ITEM, "status": "cancelled"}
    with patch("services.fleet_intelligence.health_refresh._rows", return_value=[]), \
         patch.object(population_refresh, "_issued_campaigns_table",
                      return_value=_fake_issued_table([bad_item])):
        with pytest.raises(ValueError, match="unexpected campaign status"):
            population_refresh.read_campaigns(MagicMock())


# ---------------------------------------------------------------------------
# read_patterns
# ---------------------------------------------------------------------------
_PAT_ROW1 = {
    "pattern_id": "P-001", "code_family": "P0420", "cohort_dimension": "model",
    "cohort_value": "Meridian MX5", "candidate_rank": "1", "pattern_group_id": "GRP-001",
    "vehicles_affected": "120", "vehicles_in_service": "5000", "rate": "0.024",
    "rate_rest": "0.010", "rate_ratio": "2.4", "p_value": "0.003",
    "first_detected_month": "2026-08", "trend": "rising", "method": "cohort_chi2",
    "computed_at": "2026-10-10T00:00:00Z", "parameters_version": "v2",
}
# Group with supplier_lot candidate
_PAT_ROW2 = {
    **_PAT_ROW1, "pattern_id": "P-002", "pattern_group_id": "GRP-002",
    "cohort_dimension": "supplier_lot", "cohort_value": "SUP-B/B-2025-001",
    "candidate_rank": "1",
}
_SAMPLE_ROW1 = {
    "pattern_group_id": "GRP-001", "vin": "MRDN0000000000001",
    "model": "Meridian MX5", "model_year": "2023",
    "assembly_plant": "Plant-A", "manufacture_date": "2023-03-15",
}
_SAMPLE_ROW2_WITH_LOT = {
    "pattern_group_id": "GRP-002", "vin": "MRDN0000000000002",
    "model": "Meridian MX7", "model_year": "2024",
    "assembly_plant": "Plant-B", "manufacture_date": "2024-01-20",
}
_SAMPLE_ROW3_NO_LOT = {
    "pattern_group_id": "GRP-002", "vin": "MRDN0000000000003",
    "model": "Meridian MX5", "model_year": "2023",
    "assembly_plant": "Plant-A", "manufacture_date": "2023-06-01",
}
# Build rows: VIN 2 carries the cause lot SUP-B/B-2025-001 on COMP-1; VIN 3 carries another
# lot on COMP-1 (its own lot is shown); VIN 1 (other group) has no COMP-1 row.
_BUILD_ROW = {
    "vin": "MRDN0000000000002", "component_id": "COMP-1",
    "supplier_id": "SUP-B", "supplier_lot": "B-2025-001",
}
_BUILD_ROW_OTHER_LOT = {
    "vin": "MRDN0000000000003", "component_id": "COMP-1",
    "supplier_id": "SUP-C", "supplier_lot": "C-2025-009",
}
_BUILD_ROW_OTHER_COMPONENT = {
    "vin": "MRDN0000000000003", "component_id": "COMP-2",
    "supplier_id": "SUP-B", "supplier_lot": "B-2025-777",
}


def _pat_rows(sql, *a, **kw):
    key = _sql_key(sql)
    if key == "patterns":
        return [_PAT_ROW1, _PAT_ROW2]
    if key == "sample":
        return [_SAMPLE_ROW1, _SAMPLE_ROW2_WITH_LOT, _SAMPLE_ROW3_NO_LOT]
    if key == "build":
        return [_BUILD_ROW, _BUILD_ROW_OTHER_COMPONENT, _BUILD_ROW_OTHER_LOT]
    return []


def test_read_patterns_basic_output():
    with patch("services.fleet_intelligence.health_refresh._rows", side_effect=_pat_rows):
        rows = population_refresh.read_patterns(MagicMock())
    grp1 = next(r for r in rows if r["patternId"] == "GRP-001")
    assert grp1["codeFamily"] == "P0420"
    assert grp1["firstDetectedMonth"] == "2026-08"
    assert grp1["method"] == "cohort_chi2"
    assert len(grp1["candidates"]) == 1
    c = grp1["candidates"][0]
    assert c["cohortDimension"] == "model"
    assert c["vehiclesAffected"] == 120
    assert abs(c["rate"] - 0.024) < 1e-9
    assert c["trend"] == "rising"
    # facets
    assert grp1["facets"]["models"] == ["Meridian MX5"]
    assert grp1["facets"]["modelYears"] == [2023]
    assert grp1["facets"]["plants"] == ["Plant-A"]
    assert grp1["facets"]["supplierIds"] == []


def test_read_patterns_component_lot_rule():
    with patch("services.fleet_intelligence.health_refresh._rows", side_effect=_pat_rows):
        rows = population_refresh.read_patterns(MagicMock())
    grp2 = next(r for r in rows if r["patternId"] == "GRP-002")
    assert grp2["facets"]["supplierIds"] == ["SUP-B"]
    sample_map = {s["vin"]: s for s in grp2["affectedVinsSample"]}
    # VIN 2 has the matching build component
    assert sample_map["MRDN0000000000002"]["componentLot"] == "B-2025-001"
    # VIN 3 carries another lot on the cause's component: its own lot, not the cause's,
    # and not its lot on an unrelated component
    assert sample_map["MRDN0000000000003"]["componentLot"] == "C-2025-009"
    # A group with no supplier_lot cause has no componentLot
    grp1 = next(r for r in rows if r["patternId"] == "GRP-001")
    assert all(s["componentLot"] is None for s in grp1["affectedVinsSample"])


def test_read_patterns_build_month_from_manufacture_date():
    with patch("services.fleet_intelligence.health_refresh._rows", side_effect=_pat_rows):
        rows = population_refresh.read_patterns(MagicMock())
    grp1 = next(r for r in rows if r["patternId"] == "GRP-001")
    assert grp1["affectedVinsSample"][0]["buildMonth"] == "2023-03"


def test_read_patterns_no_rank1_raises():
    bad_row = {**_PAT_ROW1, "candidate_rank": "2"}
    def _rows(sql, *a, **kw):
        if _sql_key(sql) == "patterns":
            return [bad_row]
        return []
    with patch("services.fleet_intelligence.health_refresh._rows", side_effect=_rows):
        with pytest.raises(ValueError, match="no rank-1 row"):
            population_refresh.read_patterns(MagicMock())


def test_read_patterns_null_pattern_group_id_raises():
    bad = {**_PAT_ROW1, "pattern_group_id": None}
    def _rows(sql, *a, **kw):
        if _sql_key(sql) == "patterns":
            return [bad]
        return []
    with patch("services.fleet_intelligence.health_refresh._rows", side_effect=_rows):
        with pytest.raises(ValueError):
            population_refresh.read_patterns(MagicMock())


def test_read_patterns_facet_model_years_are_ints():
    with patch("services.fleet_intelligence.health_refresh._rows", side_effect=_pat_rows):
        rows = population_refresh.read_patterns(MagicMock())
    for row in rows:
        for yr in row["facets"]["modelYears"]:
            assert isinstance(yr, int), f"modelYear {yr!r} must be int"


# ---------------------------------------------------------------------------
# read_health_rollup
# ---------------------------------------------------------------------------
_VIN_ROW_1 = {
    "vin": "MRDN0000000000001", "model": "Meridian MX5", "model_year": "2023",
    "assembly_plant": "Plant-A", "fleet_type": "commercial", "fleet_id": "flt-test-001",
}
_VIN_ROW_2 = {
    "vin": "MRDN0000000000002", "model": "Meridian MX7", "model_year": "2024",
    "assembly_plant": "Plant-B", "fleet_type": "personal", "fleet_id": "flt-test-002",
}
_FINDINGS = [
    {"finding_id": "FND-1", "fleet_id": "flt-test-001", "vin": "MRDN0000000000001",
     "kind": "battery", "severity": "p0"},
    {"finding_id": "FND-2", "fleet_id": "flt-test-001", "vin": "MRDN0000000000001",
     "kind": "tires", "severity": "soon"},
]


def test_read_health_rollup_output():
    ddb = _fake_ddb(_FINDINGS)
    with patch("services.fleet_intelligence.health_refresh._rows",
               return_value=[_VIN_ROW_1, _VIN_ROW_2]):
        rows, total = population_refresh.read_health_rollup(
            MagicMock(), ddb, "test-findings-table", now=_NOW,
        )
    assert total == 2
    # Should have counts for MX5, 2023, Plant-A, commercial at minimum
    by_key = {(r["cohortDimension"], r["cohortValue"]): r for r in rows}
    assert ("model", "Meridian MX5") in by_key
    model_row = by_key[("model", "Meridian MX5")]
    assert model_row["kindCounts"]["battery"]["p0"] == 1
    assert model_row["kindCounts"]["tires"]["soon"] == 1


def test_read_health_rollup_no_fleet_id_in_output():
    ddb = _fake_ddb(_FINDINGS)
    with patch("services.fleet_intelligence.health_refresh._rows",
               return_value=[_VIN_ROW_1, _VIN_ROW_2]):
        rows, _ = population_refresh.read_health_rollup(
            MagicMock(), ddb, "test-findings-table", now=_NOW,
        )
    body_text = json.dumps(rows)
    assert "flt-test-001" not in body_text
    assert "flt-test-002" not in body_text
    assert "fleet_id" not in body_text
    assert "fleetId" not in body_text


def test_read_health_rollup_duplicate_vin_raises():
    ddb = _fake_ddb([])
    with patch("services.fleet_intelligence.health_refresh._rows",
               return_value=[_VIN_ROW_1, _VIN_ROW_1]):
        with pytest.raises(ValueError, match="duplicate VIN"):
            population_refresh.read_health_rollup(
                MagicMock(), ddb, "test-findings-table", now=_NOW,
            )


# ---------------------------------------------------------------------------
# refresh_population_cache
# ---------------------------------------------------------------------------
def _all_rows(sql, *a, **kw):
    key = _sql_key(sql)
    if key == "patterns":
        return [_PAT_ROW1]
    if key == "sample":
        return [_SAMPLE_ROW1]
    if key == "build":
        return []
    if key == "signals":
        return [_SIGNAL_ROW]
    if key == "threads":
        return [_THREAD_ROW_V2]
    if key == "campaigns_gen":
        return [_GEN_ROW]
    if key == "campaigns_issued":
        return [_ISSUED_ROW]
    if key == "managed_vins":
        return [_VIN_ROW_1]
    return []


def test_refresh_all_ok():
    s3 = _FakeS3()
    ddb = _fake_ddb(_FINDINGS)
    with patch("services.fleet_intelligence.health_refresh._rows", side_effect=_all_rows):
        result = population_refresh.refresh_population_cache(
            athena_client=MagicMock(), ddb_client=ddb, s3_client=s3,
            findings_table="test-findings-table", now=_NOW,
        )
    assert result["status"] == "refreshed"
    assert all(v == "ok" for v in result["datasets"].values())
    assert len(s3.puts) == 5


def test_refresh_one_fails_partial():
    s3 = _FakeS3()
    ddb = _fake_ddb([])
    call_count = {"n": 0}

    def _rows(sql, *a, **kw):
        key = _sql_key(sql)
        if key == "patterns":
            call_count["n"] += 1
            if call_count["n"] == 1:
                raise RuntimeError("Athena error")
            return []
        return _all_rows(sql, *a, **kw)

    with patch("services.fleet_intelligence.health_refresh._rows", side_effect=_rows):
        result = population_refresh.refresh_population_cache(
            athena_client=MagicMock(), ddb_client=ddb, s3_client=s3,
            findings_table="test-findings-table", now=_NOW,
        )
    assert result["status"] == "partial"
    assert result["datasets"]["patterns"] == "failed"
    # Failed dataset not written to S3
    patterns_loc = maker.cache_location("patterns")
    assert patterns_loc not in [(b, k) for (b, k) in s3.puts]
    # Other datasets written
    signals_loc = maker.cache_location("signals")
    assert signals_loc is not None and signals_loc in [(b, k) for (b, k) in s3.puts]


def test_refresh_all_fail_raises():
    s3 = _FakeS3()
    ddb = _fake_ddb([])
    with patch("services.fleet_intelligence.health_refresh._rows",
               side_effect=RuntimeError("Athena down")), \
         patch.object(ddb, "query", side_effect=RuntimeError("DDB down")), \
         patch.object(population_refresh, "_issued_campaigns_table",
                      side_effect=RuntimeError("DDB down")):
        with pytest.raises(RuntimeError, match="population cache refresh failed"):
            population_refresh.refresh_population_cache(
                athena_client=MagicMock(), ddb_client=ddb, s3_client=s3,
                findings_table="test-findings-table", now=_NOW,
            )


def test_refresh_no_fleet_id_in_published_bodies():
    s3 = _FakeS3()
    ddb = _fake_ddb(_FINDINGS)
    with patch("services.fleet_intelligence.health_refresh._rows", side_effect=_all_rows):
        population_refresh.refresh_population_cache(
            athena_client=MagicMock(), ddb_client=ddb, s3_client=s3,
            findings_table="test-findings-table", now=_NOW,
        )
    for body_bytes in s3.puts.values():
        text = body_bytes.decode() if isinstance(body_bytes, bytes) else body_bytes
        assert "flt-test-001" not in text, "fleet id leaked into published body"
        assert "flt-test-002" not in text
        assert "fleetId" not in text


def test_refresh_body_roundtrips_load_cache_and_project():
    s3 = _FakeS3()
    ddb = _fake_ddb(_FINDINGS)
    with patch("services.fleet_intelligence.health_refresh._rows", side_effect=_all_rows):
        population_refresh.refresh_population_cache(
            athena_client=MagicMock(), ddb_client=ddb, s3_client=s3,
            findings_table="test-findings-table", now=_NOW,
        )
    with patch.object(_ar, "utcnow", lambda: _NOW):
        for name in ("patterns", "signals", "threads", "campaigns", "health_rollup"):
            with patch("services.fleet_intelligence.lifecycle_cache._client", return_value=s3):
                payload, computed_at, reason = maker.load_cache(name, s3_client=s3)
            assert reason is None, f"load_cache({name!r}) reason={reason!r}"
            assert isinstance(payload, dict)
            assert isinstance(payload["data"], list)
        # Project each row
        patterns_payload, _, _ = maker.load_cache("patterns", s3_client=s3)
        for row in patterns_payload["data"]:
            proj = maker.project_pattern_item(row)
            assert "patternId" in proj

        signals_payload, _, _ = maker.load_cache("signals", s3_client=s3)
        for row in signals_payload["data"]:
            proj = maker.project_signal(row)
            assert "codeFamily" in proj

        threads_payload, _, _ = maker.load_cache("threads", s3_client=s3)
        for row in threads_payload["data"]:
            proj = maker.project_thread_item(row)
            assert "threadId" in proj

        campaigns_payload, _, _ = maker.load_cache("campaigns", s3_client=s3)
        for row in campaigns_payload["data"]:
            proj = maker.project_campaign(row)
            assert "campaignId" in proj

        rollup_payload, _, _ = maker.load_cache("health_rollup", s3_client=s3)
        for row in rollup_payload["data"]:
            proj = maker.project_rollup_row(row)
            assert "cohortValue" in proj


# ---------------------------------------------------------------------------
# index dispatch
# ---------------------------------------------------------------------------
def test_dispatch_reaches_refresh_population_cache():
    from services.fleet_intelligence import index
    with patch.object(index, "_refresh_population_cache", return_value={"status": "refreshed"}) as m:
        result = index.handler({"fleetIntelligenceTask": "refresh-population-cache"})
    m.assert_called_once()
    assert result == {"status": "refreshed"}



def test_read_health_rollup_counts_managed_vins_only():
    """U3: a finding on a VIN outside the managed set (read through a managed fleet's
    partition) is not counted, and the rollup still builds."""
    stray = {"finding_id": "FND-9", "fleet_id": "flt-test-001", "vin": "MRDN0000000000009",
             "kind": "battery", "severity": "p0"}
    ddb = _fake_ddb(_FINDINGS + [stray])
    with patch("services.fleet_intelligence.health_refresh._rows",
               return_value=[_VIN_ROW_1, _VIN_ROW_2]):
        rows, total = population_refresh.read_health_rollup(
            MagicMock(), ddb, "test-findings-table", now=_NOW,
        )
    assert total == 2
    by_key = {(r["cohortDimension"], r["cohortValue"]): r for r in rows}
    assert by_key[("model", "Meridian MX5")]["kindCounts"]["battery"] == {"p0": 1}
    assert sum(n for r in rows if r["cohortDimension"] == "model"
               for sev in r["kindCounts"].values() for n in sev.values()) == 2



# ---------------------------------------------------------------------------
# W4: _issued_campaigns_table seam — region and table-name guards
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("adp_region,table_name,exp_region", [
    (None,             "adp-staging-ota-campaigns-issued", "us-east-1"),
    ("us-east-1",      "adp-staging-ota-campaigns-issued", "us-east-1"),
    ("ap-northeast-1", "adp-staging-ota-campaigns-issued", "ap-northeast-1"),
    # A name no stage pattern produces: the seam must read OTA_CAMPAIGNS_ISSUED_TABLE_NAME, not
    # derive the name from ADP_STAGE (cycle 3 a-W1, mutant a-M3).
    ("us-east-1",      "issued-table-under-test",          "us-east-1"),
    (None,             "",                                  None),   # empty name → RuntimeError
])
def test_issued_campaigns_table_region(adp_region, table_name, exp_region):
    """A2: _issued_campaigns_table must pass region_name=ADP_REGION (or 'us-east-1') to
    boto3.resource, take the table name from OTA_CAMPAIGNS_ISSUED_TABLE_NAME, and raise
    RuntimeError when that env var is empty."""
    import boto3 as _boto3
    if not table_name:
        with patch.dict(os.environ, {"OTA_CAMPAIGNS_ISSUED_TABLE_NAME": ""}):
            with pytest.raises(RuntimeError, match="OTA_CAMPAIGNS_ISSUED_TABLE_NAME"):
                _real_issued_campaigns_table()
        return
    captured: dict = {}
    def _fake_resource(svc, region_name=None, **kw):
        captured["region"] = region_name
        tbl = MagicMock()
        def _table(name):
            captured["table_name"] = name
            return MagicMock()
        tbl.Table = _table
        return tbl
    env = {"OTA_CAMPAIGNS_ISSUED_TABLE_NAME": table_name}
    if adp_region:
        env["ADP_REGION"] = adp_region
    with patch.object(_boto3, "resource", side_effect=_fake_resource), \
         patch.dict(os.environ, env, clear=False):
        if not adp_region:
            os.environ.pop("ADP_REGION", None)
        _real_issued_campaigns_table()
    assert captured.get("region") == exp_region, (
        f"expected region_name={exp_region!r}, got {captured.get('region')!r}")
    assert captured.get("table_name") == table_name, (
        f"expected Table({table_name!r}), got Table({captured.get('table_name')!r})")
