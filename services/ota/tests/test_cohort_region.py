# SPDX-License-Identifier: Apache-2.0
"""v1a cohort has no region (user, 2026-12-11): a cohort naming ``region`` is refused, never silently ignored.

Mutation recorded for the hand-back: removing ``refuse_region(cohort)`` from ``DynamoCohortSource.vins`` (region
silently ignored) makes every test here except the model-only one fail on its own assertion.
"""
from __future__ import annotations

import pytest

from services.ota import cohort
from services.ota import transitions as t
from services.ota.tests.fakes import OPERATOR_A, FakeScanTable, campaign_row

_PAGES = [[{"vin": "MER00000000000101"}, {"vin": "MER00000000000102"}],
          [{"vin": "MER00000000000201"}, {"vin": "MER00000000000202"}, {"vin": "MER00000000000203"}]]


def _cohort_without_region(**extra) -> dict:
    c = {k: v for k, v in campaign_row("CREATED")["cohort"].items() if k != "region"}
    c.update(extra)
    return c


@pytest.mark.parametrize("region", ["eu-central", "", "*", None])
def test_cohort_naming_region_is_refused_before_any_scan(region):
    table = FakeScanTable(_PAGES)
    with pytest.raises(cohort.CohortRefused) as e:
        cohort.DynamoCohortSource(table).vins({"model": "meridian-m1", "region": region})
    assert e.value.code == "COHORT_REGION_UNSUPPORTED"
    assert table.calls == []


def test_start_request_naming_region_is_refused_with_nothing_written(deps):
    table = FakeScanTable(_PAGES)
    deps.cohort_source = cohort.DynamoCohortSource(table)
    deps.campaigns.seed(campaign_row("CREATED", cohort=_cohort_without_region(region="eu-central")))
    with pytest.raises(cohort.CohortRefused) as e:
        t.request_start(deps, OPERATOR_A, "camp-1")
    assert e.value.code == "COHORT_REGION_UNSUPPORTED"
    assert table.calls == []
    assert deps.assignments.waves == {} and deps.campaigns.writes == []
    assert deps.campaigns.item(campaignId="camp-1")["status"] == t.CAMPAIGN_CREATED


def test_model_only_cohort_resolves_without_a_region_filter():
    table = FakeScanTable(_PAGES)
    vins = cohort.DynamoCohortSource(table).vins(_cohort_without_region())
    assert sorted(vins) == [v["vin"] for page in _PAGES for v in page]
    first = table.calls[0]
    assert first["FilterExpression"] == "#m = :m"
    assert first["ExpressionAttributeNames"] == {"#m": "modelManifestName", "#v": "vin"}
    assert first["ExpressionAttributeValues"] == {":m": "meridian-m1"}


def test_model_only_start_request_resolves_and_writes_the_waves(deps):
    deps.cohort_source = cohort.DynamoCohortSource(FakeScanTable(_PAGES))
    deps.campaigns.seed(campaign_row("CREATED", cohort=_cohort_without_region()))
    req = t.request_start(deps, OPERATOR_A, "camp-1")
    assert set(req["waveRoots"]) == {"1", "2"}
    assert deps.assignments.vins("camp-1", 1) == ["MER00000000000101", "MER00000000000102"]
    assert deps.campaigns.item(campaignId="camp-1")["status"] == t.CAMPAIGN_START_REQUESTED
