"""fi_action_queue's findings row filter, evaluated by moto's DynamoDB.

Issue 2026-10-24-fi-queue-incomplete-carshare. Run by tests/test_fi_queue_prefilter_moto.py
in a child process (other main_api test files replace boto3 with a MagicMock), or directly::

    python -m pytest -q tests/fi_queue_prefilter_moto_cases.py

Properties:
  * The filter never changes the route's answer: read_queue with it equals read_queue
    without it, for every feature and status filter (no row the route would show is lost).
  * DynamoDB returns exactly the rows the filter is meant to keep (an independent model
    below, with its own copy of the prefixes and agent ids), so a filter that drops a
    kept row or keeps a dropped one fails.
  * A row the route can't render still reaches the route under every filter, so every view
    of that fleet stays unavailable.
Real DynamoDB is the last word on the expression's semantics: the LIVE_TESTS=1 module
test_fi_action_queue_carshare_live.py runs the same comparison against staging.
"""
from __future__ import annotations

import itertools
import json
import os
import sys
from datetime import datetime, timezone
from decimal import Decimal

import boto3
import pytest
from moto import mock_aws

HANDLER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HANDLER_DIR)
import fi_action_queue as q  # noqa: E402

NOW = datetime(2026, 10, 3, 15, 0, 0, tzinfo=timezone.utc)
NOW_ISO = "2026-10-03T15:00:00Z"
REGION = "us-west-2"

# The model's own copy of feature_of()'s rules (not read from the module under test).
MODEL_RULES = {
    "cost": ("fleet.cost.", "agent-fi-cost"),
    "warranty": ("fleet.warranty.", None),
    "recall": ("fleet.recall.", "agent-fi-recall-warranty"),
    "rebalancing": ("fleet.rebalance.", "agent-fi-rebalancing"),
    "fleet-health": ("fleet.health.", "agent-fi-fleet-health"),
    "health": ("health.", "agent-2-vehicle-health"),
}
REC = {"action_kind": "acknowledge_only", "target_system": "none", "parameters": {},
       "estimated_value_usd": Decimal("40")}


def row(fid, fleet="FLEET-A", **over):
    r = {"finding_id": fid, "fleet_id": fleet, "agent_id": "agent-fi-cost", "finding_kind": "fleet.cost.anomaly",
         "severity": "attention", "confidence": "high", "headline": f"{fid} headline",
         "computed_at": "2026-10-03T14:00:00Z", "expires_at": "2026-10-09T14:00:00Z",
         "agent_version": "1.0.0", "scope": {"fleet_id": fleet}, "evidence": [], "recommended_action": REC}
    for k, v in over.items():
        if v is DROP:
            r.pop(k, None)
        else:
            r[k] = v
    return r


DROP = object()


def info(fid, fleet="FLEET-A", **over):
    base = {"agent_id": "agent-2-vehicle-health", "finding_kind": "health.battery", "recommended_action": DROP}
    base.update(over)
    return row(fid, fleet, **base)


CORPUS = [
    row("F-COST"),
    row("F-WARR", agent_id="agent-fi-recall-warranty", finding_kind="fleet.warranty.claim_candidate"),
    row("F-RECALL", agent_id="agent-fi-recall-warranty", finding_kind="fleet.recall.vehicle"),
    row("F-MOVE", agent_id="agent-fi-rebalancing", finding_kind="fleet.rebalance.move"),
    info("F-GAP", agent_id="agent-fi-rebalancing", finding_kind="fleet.rebalance.gap"),
    row("F-SERVICE", agent_id="agent-fi-fleet-health", finding_kind="fleet.health.service"),
    info("F-HEALTH"),
    # Matched by agent only, by kind only, and the precedence cases.
    row("F-COST-BY-AGENT", finding_kind="custom.kind"),
    row("F-REBAL-NO-KIND", agent_id="agent-fi-rebalancing", finding_kind=DROP),
    row("F-WARR-KIND-COST-AGENT", finding_kind="fleet.warranty.claim_candidate"),
    row("F-RECALL-KIND-OTHER-AGENT", agent_id="agent-x", finding_kind="fleet.recall.vehicle"),
    info("F-HEALTH-NUMBER-KIND", finding_kind=7),
    row("F-RECALL-NUMBER-AGENT", agent_id=3, finding_kind="fleet.recall.vehicle"),
    row("F-OTHER", agent_id="agent-x", finding_kind="fleet.other.x"),
    row("F-NEAR-PREFIX", agent_id="agent-x", finding_kind="fleet.cost"),
    # Expiry: informational rows are dropped once expired; FI rows stay as history.
    info("F-INFO-EXPIRED", expires_at="2026-10-01T00:00:00Z"),
    info("F-INFO-EXPIRES-NOW", expires_at=NOW_ISO),
    info("F-INFO-EXPIRES-SOON", expires_at="2026-10-03T15:00:01Z"),
    info("F-INFO-EMPTY-EXPIRY", expires_at=""),
    info("F-INFO-NUMBER-EXPIRY", expires_at=Decimal("1")),
    info("F-INFO-NO-EXPIRY", expires_at=DROP),
    info("F-INFO-STRING-ACTION-EXPIRED", recommended_action="book", expires_at="2026-10-01T00:00:00Z"),
    row("F-FI-EXPIRED", expires_at="2026-10-01T00:00:00Z"),
    info("F-REBAL-INFO-EXPIRED", agent_id="agent-fi-rebalancing", finding_kind="fleet.rebalance.gap",
         expires_at="2026-10-02T00:00:00Z"),
    # Another fleet's rows: never read for FLEET-A.
    row("F-B-COST", fleet="FLEET-B"),
    info("F-B-HEALTH", fleet="FLEET-B"),
]
# One row the route can't render, on its own fleet each (with a renderable cost row beside it).
UNRENDERABLE = {
    "FLEET-U1": info("U1-NO-HEADLINE", "FLEET-U1", headline=DROP),
    "FLEET-U2": row("U2-EMPTY-HEADLINE", "FLEET-U2", headline=""),
    "FLEET-U3": info("U3-NUMBER-HEADLINE", "FLEET-U3", headline=Decimal("5")),
    "FLEET-U4": info("U4-NO-HEADLINE-EXPIRED", "FLEET-U4", headline=DROP, expires_at="2026-10-01T00:00:00Z"),
    "FLEET-U5": row("U5-OTHER-NO-HEADLINE", "FLEET-U5", agent_id="agent-x", finding_kind="x", headline=DROP),
}

FEATURE_SHAPES = [None, "cost", "warranty", "recall", "rebalancing", "fleet-health", "health",
                  "recall,warranty", "cost,health", ",".join(q.FEATURES)]
STATUS_SHAPES = [None, "pending", "expired", "pending,expired"]


def model_keeps(r, features):
    """What the filter must keep: unrenderable rows, else not expired-informational and
    (no feature filter, or a requested rule's prefix or agent matches)."""
    def s(v):
        return isinstance(v, str) and bool(v)
    if not s(r.get("finding_id")) or not s(r.get("headline")):
        return True
    if not isinstance(r.get("recommended_action"), dict) and s(r.get("expires_at")) and r["expires_at"] <= NOW_ISO:
        return False
    if not features:
        return True
    kind = r.get("finding_kind") if isinstance(r.get("finding_kind"), str) else None
    agent = r.get("agent_id") if isinstance(r.get("agent_id"), str) else None
    return any((kind is not None and kind.startswith(MODEL_RULES[f][0]))
               or (MODEL_RULES[f][1] is not None and agent == MODEL_RULES[f][1]) for f in features)


class Recording:
    def __init__(self, table):
        self.table, self.returned = table, []

    def query(self, **kw):
        out = self.table.query(**kw)
        self.returned.extend(i["finding_id"] for i in out.get("Items", []))
        return out


@pytest.fixture(scope="module")
def aws():
    os.environ.update({"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing",
                       "AWS_DEFAULT_REGION": REGION})
    os.environ.pop("AWS_ENDPOINT_URL", None)
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name=REGION)
        ddb.create_table(
            TableName="findings", BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "finding_id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "finding_id", "AttributeType": "S"},
                                  {"AttributeName": "fleet_id", "AttributeType": "S"}],
            GlobalSecondaryIndexes=[{"IndexName": "by_fleet", "KeySchema": [{"AttributeName": "fleet_id", "KeyType": "HASH"}],
                                     "Projection": {"ProjectionType": "ALL"}}])
        ddb.create_table(
            TableName="actions", BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "action_id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "action_id", "AttributeType": "S"},
                                  {"AttributeName": "fleet_id", "AttributeType": "S"},
                                  {"AttributeName": "updated_at", "AttributeType": "S"}],
            GlobalSecondaryIndexes=[{"IndexName": "by_fleet", "KeySchema": [
                {"AttributeName": "fleet_id", "KeyType": "HASH"}, {"AttributeName": "updated_at", "KeyType": "RANGE"}],
                "Projection": {"ProjectionType": "ALL"}}])
        ddb.create_table(
            TableName="runs", BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "agent_component", "KeyType": "HASH"},
                       {"AttributeName": "started_at", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": "agent_component", "AttributeType": "S"},
                                  {"AttributeName": "started_at", "AttributeType": "S"}])
        findings = ddb.Table("findings")
        for r in CORPUS + list(UNRENDERABLE.values()) + [row(f"{f}-COST", f) for f in UNRENDERABLE]:
            findings.put_item(Item=r)
        runs = ddb.Table("runs")
        for agent, (_, comps) in q.AGENTS.items():
            for comp, _ in comps:
                runs.put_item(Item={"agent_component": f"{agent}#{comp}", "started_at": "2026-10-03T14:30:00Z",
                                    "finished_at": "2026-10-03T14:31:00Z", "status": "completed"})
        yield ddb


def read(ddb, fleet, feature, status, with_filter=True, view=None):
    rec = Recording(ddb.Table("findings"))
    tables = {"findings_table": rec, "actions_table": ddb.Table("actions"),
              "runs_table": ddb.Table("runs"), "rules_table": None}
    caller = q.Caller(groups=frozenset({"fleet-operator"}), fleet_ids=(fleet,), unscoped=False,
                      read_only=False, sub="moto")
    query = {k: v for k, v in (("feature", feature), ("status", status), ("view", view)) if v}
    if with_filter:
        resp = q.read_queue(caller, query, tables, None, NOW)
    else:
        real = q.findings_filter
        q.findings_filter = lambda features, now_iso, **_: None
        try:
            resp = q.read_queue(caller, query, tables, None, NOW)
        finally:
            q.findings_filter = real
    return json.loads(resp["body"]), rec.returned


@pytest.mark.parametrize("feature,status,view", [
    (f, s, v) for f, s in itertools.product(FEATURE_SHAPES, STATUS_SHAPES)
    for v in (None, "top")
])
def test_answer_is_the_same_with_and_without_the_filter(aws, feature, status, view):
    with_filter, _ = read(aws, "FLEET-A", feature, status, view=view)
    without, _ = read(aws, "FLEET-A", feature, status, with_filter=False, view=view)
    assert with_filter == without
    assert with_filter["queueState"] in ("data", "empty", "agent_never_ran"), with_filter.get("reason")


@pytest.mark.parametrize("feature", FEATURE_SHAPES)
def test_dynamodb_returns_exactly_the_rows_the_filter_keeps(aws, feature):
    _, returned = read(aws, "FLEET-A", feature, None)
    features = feature.split(",") if feature else None
    expected = {r["finding_id"] for r in CORPUS if r["fleet_id"] == "FLEET-A" and model_keeps(r, features)}
    assert sorted(returned) == sorted(expected)


def test_the_filter_returns_fewer_rows_than_the_partition(aws):
    _, unfiltered = read(aws, "FLEET-A", "cost", None, with_filter=False)
    _, filtered = read(aws, "FLEET-A", "cost", None)
    assert set(filtered) < set(unfiltered)
    # Expired informational rows are dropped with no feature filter too.
    _, all_features = read(aws, "FLEET-A", None, None)
    assert "F-INFO-EXPIRED" not in all_features and "F-HEALTH" in all_features


def test_shown_items_cover_every_model_row_the_route_shows(aws):
    """The route shows each requested feature's rows; check a few by name."""
    body, _ = read(aws, "FLEET-A", "warranty", None)
    assert {i["findingId"] for i in body["items"]} == {"F-WARR"}
    body, _ = read(aws, "FLEET-A", "cost", None)
    assert {i["findingId"] for i in body["items"]} == {"F-COST", "F-COST-BY-AGENT", "F-WARR-KIND-COST-AGENT",
                                                       "F-FI-EXPIRED"}
    body, _ = read(aws, "FLEET-A", "health", None)
    assert {i["findingId"] for i in body["items"]} == {
        "F-HEALTH", "F-HEALTH-NUMBER-KIND", "F-INFO-EXPIRES-SOON", "F-INFO-EMPTY-EXPIRY",
        "F-INFO-NUMBER-EXPIRY", "F-INFO-NO-EXPIRY"}


@pytest.mark.parametrize("fleet,feature,view", list(itertools.product(sorted(UNRENDERABLE), FEATURE_SHAPES,
                                                                       (None, "top"))))
def test_unrenderable_row_still_makes_every_view_unavailable(aws, fleet, feature, view):
    # view=top adds the decisions-only clause; it must sit inside `unrenderable OR (...)`.
    body, returned = read(aws, fleet, feature, None, view=view)
    assert (body["queueState"], body.get("reason"), body["items"]) == ("unavailable", "queue_unreadable", [])
    assert UNRENDERABLE[fleet]["finding_id"] in returned


def _model_keeps_top(r, features):
    """rows the decisions_only filter must keep: unrenderable always, else model_keeps AND
    recommended_action is a map (the ``top`` view's additional requirement)."""
    def s(v):
        return isinstance(v, str) and bool(v)
    if not s(r.get("finding_id")) or not s(r.get("headline")):
        return True  # unrenderable always kept
    return model_keeps(r, features) and isinstance(r.get("recommended_action"), dict)


@pytest.mark.parametrize("feature", FEATURE_SHAPES)
def test_dynamodb_returns_exactly_the_rows_the_decisions_only_filter_keeps(aws, feature):
    """view=top uses decisions_only=True; DynamoDB must return exactly the model_keeps set
    intersected with 'recommended_action is a map' (plus unrenderable rows)."""
    _, returned = read(aws, "FLEET-A", feature, None, view="top")
    features = feature.split(",") if feature else None
    expected = {r["finding_id"] for r in CORPUS
                if r["fleet_id"] == "FLEET-A" and _model_keeps_top(r, features)}
    assert sorted(returned) == sorted(expected)


# ── view=page moto case ───────────────────────────────────────────────────────

def _read_all_pages(ddb, fleet, feature, page_status="all", vin="", limit=50):
    """Join all pages of view=page from moto DynamoDB. Returns (items, body_page1)."""
    caller = q.Caller(groups=frozenset({"fleet-operator"}), fleet_ids=(fleet,), unscoped=False,
                      read_only=False, sub="moto")
    tables = {"findings_table": ddb.Table("findings"), "actions_table": ddb.Table("actions"),
              "runs_table": ddb.Table("runs"), "rules_table": None}
    items_all = []
    cursor = None
    body_first = None
    for _ in range(200):
        q_dict = {"view": "page", "limit": str(limit)}
        if feature:
            q_dict["feature"] = feature
        if page_status and page_status != "all":
            q_dict["status"] = page_status
        if vin:
            q_dict["vin"] = vin
        if cursor:
            q_dict["cursor"] = cursor
        resp = q.read_queue(caller, q_dict, tables, None, NOW)
        body = json.loads(resp["body"])
        assert body["queueState"] in ("data", "empty", "no_fleets"), body
        if body_first is None:
            body_first = body
        items_all.extend(body.get("items") or [])
        cursor = body.get("nextCursor")
        if not cursor:
            break
    return items_all, body_first


def test_page_view_joins_all_items_matching_full_view_on_moto(aws):
    """view=page joined across pages returns the same item IDs as view=full, minus grouped items."""
    # full-view items for FLEET-A (no feature filter)
    body_full, _ = read(aws, "FLEET-A", None, None)
    full_ids = {i["findingId"] for i in body_full.get("items", [])}
    # page view joined
    items_page, body1 = _read_all_pages(aws, "FLEET-A", feature=None)
    page_ids = {i["findingId"] for i in items_page}
    # Groups (if any) hold items excluded from items list; for the corpus there are none.
    groups = body1.get("groups") or []
    grouped_ids = {mid for g in groups for mid in g.get("memberIds", [])}
    assert page_ids | grouped_ids == full_ids, (
        f"page∪groups != full:\n  missing: {full_ids - (page_ids | grouped_ids)}\n"
        f"  extra:   {(page_ids | grouped_ids) - full_ids}"
    )
    # Required fields on first page
    for field in ("view", "items", "nextCursor", "itemsTotal", "groups", "summary"):
        assert field in body1, f"missing field {field!r}"
    assert body1["view"] == "page"
    assert isinstance(body1["groups"], list), "groups must be a list on first page"
    # summary.total = total items (before page slice, after filters)
    assert body1["summary"]["total"] == len(full_ids), (
        f"summary.total {body1['summary']['total']} != full view total {len(full_ids)}"
    )
