# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Red-phase tests for the shared campaign-coverage check.

Spec: ``.kiro/specs/2026-10-22-vehicle-data-consistency/`` § D5 (campaign pill,
decision 7) and task 2.4 (implementing task).

NOT collected by a normal pytest run (the file name doesn't match ``test_*.py``):
other main_api test files put a MagicMock in ``sys.modules['boto3']`` with
``setdefault``, and this file's module-level ``import boto3`` (for moto) loaded the
real one first, so those files' ``import index`` bound real clients and later tests
made real AWS calls. ``test_campaign_coverage.py`` runs this file in a child pytest
process with AWS credentials unset, as ``provision_cert_moto_cases.py`` is run.

The module landed with task 2.4; every case passes and carries no xfail marker.

Pinned import path
------------------
The module lives at two canonical locations — one per Lambda asset:

* **main_api Lambda** (bundled from ``modules/cms_ui/source/handlers/main_api/``
  by ``ui_stack.py`` line 2705 ``Code.from_asset("../modules/cms_ui/source/handlers/main_api")``):
  ``modules/cms_ui/source/handlers/main_api/_lib/campaign_coverage.py``

* **simulation Lambda** (``_lib/`` is overlaid from
  ``services/connectors/oem1/_lib/`` into the sim lambda build dir per
  ``deployment/stacks/simulation_stack.py`` lines ~124 and ~253):
  ``services/connectors/oem1/_lib/campaign_coverage.py``

Both Lambdas import at runtime as ``from _lib.campaign_coverage import …``.

The test's ``sys.path`` insertion points to ``handlers/main_api/`` (the main_api
bundle root), so ``from _lib.campaign_coverage`` resolves to
``handlers/main_api/_lib/campaign_coverage.py``.  Stale ``_lib.*`` entries in
``sys.modules`` are purged before the insertion; this prevents
``deployment/scripts/_lib`` (a separate, real Python package with an
``__init__.py``) from shadowing the import when both test suites run in the
same pytest session.

Interface exported by the module
---------------------------------
covers_vin(vin, fleet_id, campaigns_table) -> True | False | None
    True  = at least one RUNNING campaign whose targetArn is in
            {``vehicle:<vin>``, ``fleet:<fleet_id>``, ``"all"``} and that
            has a non-empty ``signalsToCollect``.
    False = scan completed with no match (confirmed absent).
    None  = DynamoDB raised; caller shows "Couldn't verify".

fetch_campaigns_for_vin(vin, fleet_id, campaigns_table) -> list[dict]
    Returns every RUNNING item from the campaigns table whose targetArn is in
    the three-target set.  Pages to completion via ``ExclusiveStartKey``; raises
    on DynamoDB error (caller converts to None via try/except).

Table schema (data_processing_stack.py)
----------------------------------------
PK: campaignId  (STRING)
GSI ``targetArn-index``: PK targetArn (STRING), Projection ALL, no sort key.
"""
from __future__ import annotations

import os
import sys

import boto3
import pytest
from boto3.dynamodb.conditions import ConditionExpressionBuilder
from moto import mock_aws

# ── sys.path: make the handler directory importable ─────────────────────────
# Purge any stale _lib.* from sys.modules FIRST.
# deployment/scripts/_lib is a real Python package (has __init__.py); if it was
# loaded earlier in the same pytest session its cached entry shadows our import.
_to_purge = [k for k in list(sys.modules) if k == "_lib" or k.startswith("_lib.")]
for _k in _to_purge:
    del sys.modules[_k]

# _HANDLER_DIR == handlers/main_api/ — the root that Code.from_asset bundles.
# Inserting at [0] ensures "from _lib.campaign_coverage" resolves to
# handlers/main_api/_lib/campaign_coverage.py, which is inside the bundle.
_HANDLER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _HANDLER_DIR not in sys.path:
    sys.path.insert(0, _HANDLER_DIR)

_REASON = "vehicle-data-consistency task 2.4"
_RAISES = ImportError

# ── Campaigns table helpers (moto) ───────────────────────────────────────────
# Schema mirrors data_processing_stack.py lines 141-166:
#   PK  campaignId (STRING)
#   GSI targetArn-index  PK targetArn (STRING)  Projection ALL
_TABLE_NAME = "cms-test-campaigns"


def _make_table(dynamodb_resource):
    """Create a moto-backed campaigns table with the real targetArn-index GSI."""
    return dynamodb_resource.create_table(
        TableName=_TABLE_NAME,
        KeySchema=[{"AttributeName": "campaignId", "KeyType": "HASH"}],
        AttributeDefinitions=[
            {"AttributeName": "campaignId", "AttributeType": "S"},
            {"AttributeName": "targetArn", "AttributeType": "S"},
        ],
        GlobalSecondaryIndexes=[{
            "IndexName": "targetArn-index",
            "KeySchema": [{"AttributeName": "targetArn", "KeyType": "HASH"}],
            "Projection": {"ProjectionType": "ALL"},
        }],
        BillingMode="PAY_PER_REQUEST",
    )


def _put(table, *, cid: str, target_arn: str,
         status: str = "RUNNING", signals: list | None = None) -> None:
    """Insert a campaign item; ``signals`` omitted → attribute absent."""
    item: dict = {"campaignId": cid, "targetArn": target_arn, "status": status}
    if signals is not None:
        item["signalsToCollect"] = signals
    table.put_item(Item=item)


# ── Pagination fake (replaces the scan-based _FakeTable from task 1.3) ───────
class _FakePaginatingTable:
    """Fake DynamoDB Table that tests paginated GSI queries per target.

    Implements ``query`` (NOT ``scan``) on ``targetArn-index``.

    Pages are keyed on the queried target value extracted from
    ``ExpressionAttributeValues[":t"]`` (the conventional key for
    ``KeyConditionExpression="targetArn = :t"``).  Each distinct target gets
    its own two-page sequence drawn from the shared ``page0`` / ``page1``
    pools, filtered to items whose ``targetArn`` equals the queried target.

    This means one GSI query per target (the pattern used by the 409 gate and
    by ``fetch_campaigns_for_vin``) sees exactly the items for that target and
    no others.  A function that queries all three targets and pages each one to
    completion collects the correct deduplicated result; a function that never
    passes ``ExclusiveStartKey`` misses items that land only on page 1.

    Cycle 2 finding: the previous version ignored ``KeyConditionExpression``,
    so a correct per-target implementation received the same two global pages
    for all three targets and accumulated three copies of any page-1 item.
    """

    def __init__(self, page0: list[dict], page1: list[dict]) -> None:
        self._page0 = page0
        self._page1 = page1
        self.call_count = 0

    def _for_target(self, page: list[dict], target: str) -> list[dict]:
        return [i for i in page if i.get("targetArn") == target]

    def query(self, **kwargs) -> dict:
        self.call_count += 1
        index = kwargs.get("IndexName")
        assert index == "targetArn-index", (
            f"Expected IndexName='targetArn-index', got {index!r}. "
            "The function must query the GSI, not scan the full table."
        )
        ev = kwargs.get("ExpressionAttributeValues", {})
        # The conventional key is ":t"; fall back to the first string value
        # so the fake works even if the caller uses a different placeholder.
        target: str = ev.get(":t") or next(
            (v for v in ev.values() if isinstance(v, str)), ""
        )
        # Also handle boto3 condition objects, e.g.
        #   KeyConditionExpression=Key('targetArn').eq('vehicle:<vin>')
        # This is main_api's existing hasCampaign style (index.py:8544-8547).
        # In that path ExpressionAttributeValues is absent, so the ev-based
        # extraction above gives "".  Use the public ConditionExpressionBuilder
        # API to pull the value out of the condition object instead.
        if not target:
            kce = kwargs.get("KeyConditionExpression")
            if kce is not None:
                try:
                    expr = ConditionExpressionBuilder().build_expression(kce)
                    target = next(
                        (v for v in expr.attribute_value_placeholders.values()
                         if isinstance(v, str)),
                        "",
                    )
                except (AttributeError, TypeError):
                    pass
        esk = kwargs.get("ExclusiveStartKey")

        if esk is None:
            # Page 0: return items matching this target from page0.
            items = self._for_target(self._page0, target)
            result: dict = {"Items": items}
            # Signal page 1 only when there are matching items there.
            if self._for_target(self._page1, target):
                result["LastEvaluatedKey"] = {
                    "targetArn": target,
                    "campaignId": "_p0_end",
                }
            return result
        else:
            # Page 1: return items matching this target from page1.
            items = self._for_target(self._page1, target)
            return {"Items": items}


# ═══ Tests ═══════════════════════════════════════════════════════════════════


@mock_aws
def test_vin_target_covers_the_car():
    """RUNNING campaign with targetArn='vehicle:<vin>' and signals → True."""
    dynamodb = boto3.resource("dynamodb", region_name="us-east-1")
    table = _make_table(dynamodb)
    vin = "MRDAZ01S0SC02GPD4"
    _put(table, cid="c1", target_arn=f"vehicle:{vin}", signals=["VehicleSpeed"])

    from _lib.campaign_coverage import covers_vin  # noqa: PLC0415
    assert covers_vin(vin=vin, fleet_id="demo-field-service",
                      campaigns_table=table) is True


@mock_aws
def test_fleet_target_covers_the_car():
    """RUNNING campaign with targetArn='fleet:<fleet_id>' and signals → True.

    This is the defect in the current main_api index.py: it only queries
    ``vehicle:<vin>`` and ``all``, missing fleet-level campaigns (spec § D5).
    """
    dynamodb = boto3.resource("dynamodb", region_name="us-east-1")
    table = _make_table(dynamodb)
    vin, fleet = "MRDAZ01S0SC02GPD4", "demo-field-service"
    _put(table, cid="c1", target_arn=f"fleet:{fleet}", signals=["VehicleSpeed"])

    from _lib.campaign_coverage import covers_vin  # noqa: PLC0415
    assert covers_vin(vin=vin, fleet_id=fleet, campaigns_table=table) is True


@mock_aws
def test_all_target_covers_every_car():
    """RUNNING campaign with targetArn='all' and signals → True for any VIN."""
    dynamodb = boto3.resource("dynamodb", region_name="us-east-1")
    table = _make_table(dynamodb)
    _put(table, cid="c1", target_arn="all", signals=["VehicleSpeed"])

    from _lib.campaign_coverage import covers_vin  # noqa: PLC0415
    assert covers_vin(vin="ANY-VIN", fleet_id="any-fleet",
                      campaigns_table=table) is True


@mock_aws
def test_confirmed_absent_returns_false():
    """No matching RUNNING campaign with signals → False (confirmed absent)."""
    dynamodb = boto3.resource("dynamodb", region_name="us-east-1")
    table = _make_table(dynamodb)
    _put(table, cid="c0", target_arn="vehicle:OTHER-VIN", signals=["VehicleSpeed"])
    _put(table, cid="c1", target_arn="fleet:other-fleet", signals=["VehicleSpeed"])

    from _lib.campaign_coverage import covers_vin  # noqa: PLC0415
    result = covers_vin(vin="MRDAZ01S0SC02GPD4", fleet_id="demo-field-service",
                        campaigns_table=table)
    assert result is False, f"expected False, got {result!r}"


def test_ddb_error_returns_none():
    """DynamoDB error → None (not False).

    Collapsing a read failure into False would silently report 'no campaign'
    on a car that has one — the defect logged in
    issues/2026-09-02-campaign-guard-queries-wrong-stage-table.
    """
    class _ErrorTable:
        def query(self, **_):
            raise RuntimeError("DynamoDB unavailable")

        def scan(self, **_):
            raise RuntimeError("DynamoDB unavailable")

    from _lib.campaign_coverage import covers_vin  # noqa: PLC0415
    result = covers_vin(vin="SOME-VIN", fleet_id="some-fleet",
                        campaigns_table=_ErrorTable())
    assert result is None, f"expected None on error, got {result!r}"


@mock_aws
def test_non_running_campaign_does_not_cover():
    """Campaigns with status ACTIVE or SUSPENDED on the VIN → False.

    Template campaigns carry status='ACTIVE'; spec § D5 says only a RUNNING
    campaign counts as live coverage.
    """
    dynamodb = boto3.resource("dynamodb", region_name="us-east-1")
    table = _make_table(dynamodb)
    vin = "MRDAZ01S0SC02GPD4"
    _put(table, cid="c1", target_arn=f"vehicle:{vin}",
         status="ACTIVE",     signals=["VehicleSpeed"])
    _put(table, cid="c2", target_arn=f"vehicle:{vin}",
         status="SUSPENDED",  signals=["VehicleSpeed"])

    from _lib.campaign_coverage import covers_vin  # noqa: PLC0415
    result = covers_vin(vin=vin, fleet_id="demo-field-service",
                        campaigns_table=table)
    assert result is False, (
        f"expected False — ACTIVE/SUSPENDED campaigns are not live coverage, "
        f"got {result!r}"
    )


@mock_aws
def test_empty_signals_to_collect_does_not_cover():
    """RUNNING campaign with absent or empty signalsToCollect → False.

    A trip running under such a campaign would start the FWE agent but transmit
    nothing.  The simulation 409-gate (simulation_lambda.py:2425) gates on
    ``c.get("signalsToCollect")``; the shared function follows the same rule so
    that main_api and the simulation gate agree on what 'covered' means.
    """
    dynamodb = boto3.resource("dynamodb", region_name="us-east-1")
    table = _make_table(dynamodb)
    vin = "MRDAZ01S0SC02GPD4"
    # signalsToCollect attribute absent entirely
    _put(table, cid="c1", target_arn=f"vehicle:{vin}", status="RUNNING")
    # signalsToCollect present but empty list
    _put(table, cid="c2", target_arn=f"vehicle:{vin}", status="RUNNING",
         signals=[])

    from _lib.campaign_coverage import covers_vin  # noqa: PLC0415
    result = covers_vin(vin=vin, fleet_id="demo-field-service",
                        campaigns_table=table)
    assert result is False, (
        f"expected False — RUNNING campaign with no signalsToCollect is not "
        f"coverage, got {result!r}"
    )


def test_fetch_pages_to_completion():
    """fetch_campaigns_for_vin follows ExclusiveStartKey and returns all pages.

    Uses _FakePaginatingTable which only advances to page 1 when the caller
    passes the LastEvaluatedKey from page 0.  A function that never passes
    ExclusiveStartKey always reads page 0 and misses the matching item on page 1.
    """
    vin, fleet = "MRDN0000000000015", "demo-city-fleet"
    page0 = [{"campaignId": "other", "targetArn": "vehicle:OTHER-VIN",
              "status": "RUNNING", "signalsToCollect": ["VehicleSpeed"]}]
    page1 = [{"campaignId": "c2", "targetArn": f"vehicle:{vin}",
              "status": "RUNNING", "signalsToCollect": ["VehicleSpeed"]}]
    table = _FakePaginatingTable(page0, page1)

    from _lib.campaign_coverage import fetch_campaigns_for_vin  # noqa: PLC0415
    items = fetch_campaigns_for_vin(vin=vin, fleet_id=fleet,
                                    campaigns_table=table)
    matching = [i for i in items
                if i.get("targetArn") == f"vehicle:{vin}"
                and i.get("status") == "RUNNING"]
    assert len(matching) == 1, (
        f"expected 1 matching item across both pages (pagination), "
        f"got {len(matching)} from {len(items)} total. "
        f"Did the function pass ExclusiveStartKey to reach page 1?"
    )


def test_falsy_fleet_id_skips_fleet_target():
    """covers_vin and fetch_campaigns_for_vin skip the fleet target when fleet_id is falsy.

    Spec § D6 (decision 1 2026-10-23 ~00:05Z): a falsy fleet_id must not produce a
    ``fleet:None`` or ``fleet:`` query target.

    Records the queried targets via a fake table.

    Mutation: include the fleet target unconditionally (the pre-fix code) →
    ``fleet:None`` or ``fleet:`` appears in queried → assert fails.
    """
    queried: list[str] = []

    class _RecordingTable:
        def query(self, **kwargs):
            ev = kwargs.get("ExpressionAttributeValues", {})
            target: str = ev.get(":t") or ""
            if not target:
                kce = kwargs.get("KeyConditionExpression")
                if kce is not None:
                    try:
                        from boto3.dynamodb.conditions import ConditionExpressionBuilder
                        expr = ConditionExpressionBuilder().build_expression(kce)
                        target = next(
                            (v for v in expr.attribute_value_placeholders.values()
                             if isinstance(v, str)),
                            "",
                        )
                    except (AttributeError, TypeError):
                        pass
            queried.append(target)
            return {"Items": []}

    from _lib.campaign_coverage import covers_vin, fetch_campaigns_for_vin  # noqa: PLC0415

    # covers_vin with fleet_id=None must not query any "fleet:..." target.
    queried.clear()
    covers_vin(vin="MRDAZ01S0SC02GPD4", fleet_id=None, campaigns_table=_RecordingTable())
    fleet_queries = [t for t in queried if t.startswith("fleet:")]
    assert not fleet_queries, (
        f"fleet: targets must not be queried when fleet_id is None; "
        f"queried {queried!r}, fleet targets: {fleet_queries!r}. "
        "Mutation: include fleet target unconditionally → fleet:None appears → fails."
    )

    # covers_vin with fleet_id="" (empty string) must also skip the fleet target.
    queried.clear()
    covers_vin(vin="MRDAZ01S0SC02GPD4", fleet_id="", campaigns_table=_RecordingTable())
    fleet_queries = [t for t in queried if t.startswith("fleet:")]
    assert not fleet_queries, (
        f"fleet: targets must not be queried when fleet_id is ''; "
        f"queried {queried!r}. "
        "Mutation: include fleet target unconditionally → fleet: appears → fails."
    )

    # fetch_campaigns_for_vin with fleet_id=None must not query any fleet target.
    queried.clear()
    fetch_campaigns_for_vin(vin="MRDAZ01S0SC02GPD4", fleet_id=None,
                            campaigns_table=_RecordingTable())
    fleet_queries = [t for t in queried if t.startswith("fleet:")]
    assert not fleet_queries, (
        f"fleet: targets must not be queried by fetch when fleet_id is None; "
        f"queried {queried!r}. "
        "Mutation: include fleet target unconditionally → fleet:None appears → fails."
    )


def test_page_cap_stops_non_advancing_lek():
    """_query_target raises RuntimeError when LastEvaluatedKey never advances.

    S4: cap _query_target's pages like the simulator's _query_gsi_running helper.
    A table that always returns a LastEvaluatedKey (simulating a bug or stubbed
    test that never returns an empty key) must not spin forever.

    Because the cap raises, covers_vin's except branch returns None (undetermined),
    not False (confirmed absent) — the correct fail-closed behaviour.

    Mutation: remove the page cap (while True loop instead of for-range) →
    the test hangs and eventually times out, or _query_target runs >_QUERY_MAX_PAGES
    iterations and the assertion `call_count <= _QUERY_MAX_PAGES` fails.
    """
    from _lib.campaign_coverage import covers_vin, _QUERY_MAX_PAGES  # noqa: PLC0415

    call_count = 0

    class _NonAdvancingTable:
        def query(self, **kwargs):
            nonlocal call_count
            call_count += 1
            # N-S5: raise after ~100 calls so that removing the page cap causes a
            # fast failure (`call_count > _QUERY_MAX_PAGES * 3 = 60`) instead of
            # an infinite hang.  With the cap present, each target exhausts its
            # _QUERY_MAX_PAGES pages and raises RuntimeError before reaching 100.
            if call_count > 100:
                raise RuntimeError("fake: call limit exceeded (page cap should have fired first)")
            # Always return a LastEvaluatedKey to simulate a stuck paginator.
            return {
                "Items": [],
                "LastEvaluatedKey": {"targetArn": "stuck", "campaignId": "x"},
            }

    result = covers_vin(
        vin="SOME-VIN",
        fleet_id="some-fleet",
        campaigns_table=_NonAdvancingTable(),
    )

    # The non-advancing LEK must not cause an infinite loop; covers_vin
    # catches the RuntimeError from _query_target and returns None.
    assert result is None, (
        f"expected None (coverage undetermined) when LEK never advances, "
        f"got {result!r}"
    )
    # _query_target is called once per target (vehicle, fleet, all = 3 targets),
    # each hitting the cap after _QUERY_MAX_PAGES queries.
    assert call_count <= _QUERY_MAX_PAGES * 3, (
        f"page cap exceeded: {call_count} queries (max {_QUERY_MAX_PAGES * 3}). "
        "Mutation: remove the cap → this assertion fails (too many calls)."
    )
    # The cap must actually have fired (otherwise the function would return
    # True or False without the cap protecting anything).
    assert call_count >= _QUERY_MAX_PAGES, (
        f"expected at least {_QUERY_MAX_PAGES} calls (cap on first target), "
        f"got {call_count}"
    )
