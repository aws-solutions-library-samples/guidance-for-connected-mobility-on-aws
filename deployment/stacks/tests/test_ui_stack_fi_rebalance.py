"""Synth guards for the Fleet Intelligence rebalancing infrastructure (G7E-D8).

Spec: .kiro/specs/2026-10-06-fi-rebalancing-stage-e/ G7E-D8.
Task: 7.2 (code only, no deploy).

What this file pins, against the synthesized ``cms-staging-ui`` template:

1. ``FleetIntelligenceRebalancePolicy`` statements — exact actions and resources
   per statement; the UpdateItem attribute condition is exact-set; FiAvxActionsGetItem
   covers the base table only (no index resource); no ``restricted/`` prefix in any S3
   resource; no ``table/*`` wildcard in any DynamoDB resource.

2. ``FleetRebalanceCacheRefreshRule`` — daily at cron(40 6 * * ? *), correct input,
   zero retries.

3. Two alarms:
   * ``FiRebalanceRefreshFailingAlarm``: RebalanceRefreshFailed >= 1 in 30 h,
     NOT_BREACHING on missing data.
   * ``FiRebalanceViewsStaleAlarm``: FILL(m,0) RebalanceRefreshSucceeded < 1 in 30 h,
     BREACHING on missing data.

Mutations the tests must catch (run on git-archive copies with AWS creds unset):
- Widen UpdateItem attributes (add fleetId)          → FiVehiclesRebalancingUpdateItem tests fail
- Add Query to FiAvxActionsGetItem                   → test_avx_actions_is_getitem_only fails
- Add restricted/ to S3 read resources               → test_s3_read_resources_exclude_restricted fails
- Change cron minute (40 → 45)                       → test_daily_rule_is_cron_40_6_utc fails
- Drop FILL from stale alarm (plain metric)          → test_stale_alarm_uses_fill fails

All identifiers are synthetic; the account is the AWS-documentation placeholder.

Run from deployment/:
    .venv/bin/python -m pytest stacks/tests/test_ui_stack_fi_rebalance.py -q
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_STACKS = _HERE.parent
_DEPLOYMENT = _STACKS.parent
for _dir in (str(_DEPLOYMENT), str(_STACKS)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

_STAGE = "staging"
_ACCOUNT = "123456789012"
_PRIMARY_REGION = "us-west-2"
_ADP_REGION = "us-east-1"
_UI_STACK = f"cms-{_STAGE}-ui"
_STORAGE_PREFIX = f"cms-{_STAGE}-storage"
_NAMESPACE = "CMS/FleetIntelligence"


# ---------------------------------------------------------------------------
# Expected values: all independent of the implementation under test.
# ---------------------------------------------------------------------------

_FLEET_LOCATIONS_TABLE = f"{_STORAGE_PREFIX}-fleet-locations"
_VEHICLE_MOVES_TABLE = f"{_STORAGE_PREFIX}-vehicle-moves"
_VEHICLES_TABLE = f"{_STORAGE_PREFIX}-vehicles"
_AVX_ACTIONS_TABLE = f"vsa-{_STAGE}-avx-actions"
_ADP_LAKE_BUCKET = f"adp-{_STAGE}-foundation-lake-{_ACCOUNT}-{_ADP_REGION}"
_FR_DB = f"adp_{_STAGE}_fleet_rebalance"

# G7E-D8: eight named tables in the fleet_rebalance Glue database.
# Two are views (body-only, no S3 data); their base tables are also listed.
# Spec 9.2 G9-D4: depot_utilization_daily added (view, body-only, no data).
_FR_GLUE_TABLES = (
    "vehicle_utilization_daily",    # view
    "move_outcomes",                # view
    "depot_utilization_daily",      # view (spec 9.2)
    "supply_demand_gaps_snapshot",  # snapshot at curated/fleet_rebalance/
    "fleet_bookings_forecast",      # base at curated/fleet_bookings/
    "fleet_bookings_parameters",    # base at curated/fleet_bookings/
    "bookings_runs",                # base at curated/fleet_bookings/
    "vehicle_days",                 # base at curated/fleet_bookings/
    "booking_requests",             # base at curated/fleet_bookings/
)

# S3 prefixes reachable from the FI rebalancing policy.
# "never restricted/" is a separate test; these are the ONLY allowed prefixes.
# Spec 9.2 G9-D4: fleet_ops_history/trips/ added (base of depot_utilization_daily
# via fleet_ops.trips UNION ALL; fleet_ops_history not in ADP_PRODUCTS so the
# wide AdpLakeS3Read grant does not cover it).
_FR_S3_PREFIXES = (
    "curated/fleet_rebalance/",
    "curated/fleet_bookings/",
    # move_outcomes view bases — the two cms_ingest tables (b-C3)
    "curated/cms-ingest/vehicle_moves/",
    "curated/cms-ingest/fleet_locations/",
    # depot_utilization_daily view bases (spec 9.2 G9-D4)
    "curated/cms-ingest/vehicle_groundings/",
    "curated/fleet_ops_history/trips/",
)

# UpdateItem attribute condition: key + the two columns the move route writes.
# https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_policies_examples_dynamodb_attributes.html
_UPDATE_ATTRIBUTES = frozenset({"vehicleId", "locationId", "locationAssignedAt"})

_REBALANCE_TASK_INPUT = {"fleetIntelligenceTask": "refresh-rebalance-cache"}
# daily at cron(40 6 * * ? *) — 06:40 UTC
_REBALANCE_SCHEDULE = "cron(40 6 * * ? *)"


def _arn(service, resource_type, resource_name, *, region=None):
    r = region or _ADP_REGION
    return f"arn:aws:{service}:{r}:{_ACCOUNT}:{resource_type}/{resource_name}"


def _ddb_arn(table):
    return f"arn:aws:dynamodb:{_PRIMARY_REGION}:{_ACCOUNT}:table/{table}"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def ui_template() -> dict:
    from aws_cdk import App, Environment
    from stacks.ui_stack import UIStack  # noqa: PLC0415

    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    os.environ.setdefault("DRIVER_SELF_GUARD_ENABLED", "true")
    app = App(context={})
    UIStack(app, _UI_STACK, env=Environment(account=_ACCOUNT, region=_PRIMARY_REGION))
    raw = app.synth().get_stack_by_name(_UI_STACK).template
    return json.loads(json.dumps(raw))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _resources_of_type(template, cfn_type):
    return {k: v for k, v in template["Resources"].items() if v["Type"] == cfn_type}


def _resolve(node):
    if isinstance(node, str):
        return node
    if isinstance(node, dict):
        if set(node) == {"Ref"} and node["Ref"] == "AWS::Partition":
            return "aws"
        if "Fn::Join" in node:
            sep, parts = node["Fn::Join"]
            return sep.join(_resolve(p) for p in parts)
        return node
    if isinstance(node, list):
        return [_resolve(p) for p in node]
    return node


def _as_set(node):
    resolved = _resolve(node)
    if isinstance(resolved, str):
        return {resolved}
    return set(resolved)


def _rebalance_policy_document(template: dict) -> dict:
    """Statements from FleetIntelligenceRebalancePolicy."""
    policies = [
        v["Properties"]["PolicyDocument"]
        for k, v in _resources_of_type(template, "AWS::IAM::ManagedPolicy").items()
        if k.startswith("FleetIntelligenceRebalancePolicy")
    ]
    assert len(policies) == 1, (
        f"expected exactly one FleetIntelligenceRebalancePolicy, found {len(policies)}. "
        "Did ui_stack.py define the ManagedPolicy with logical id "
        "'FleetIntelligenceRebalancePolicy'?"
    )
    return policies[0]


def _rebalance_statement(template: dict, sid: str) -> dict:
    doc = _rebalance_policy_document(template)
    matches = [s for s in doc["Statement"] if s.get("Sid") == sid]
    assert len(matches) == 1, (
        f"expected exactly one statement with Sid={sid!r} in "
        f"FleetIntelligenceRebalancePolicy, got {len(matches)}. "
        f"SIDs present: {sorted(s.get('Sid') for s in doc['Statement'])}"
    )
    return matches[0]


def _rebalance_rule(template: dict) -> dict:
    matching = [
        r["Properties"]
        for r in _resources_of_type(template, "AWS::Events::Rule").values()
        if any(
            json.loads(t.get("Input", "{}")) == _REBALANCE_TASK_INPUT
            for t in r["Properties"].get("Targets", [])
        )
    ]
    assert len(matching) == 1, (
        f"expected exactly one EventBridge rule with input {_REBALANCE_TASK_INPUT}, "
        f"got {len(matching)}"
    )
    return matching[0]


def _rebalance_alarms(template: dict) -> dict[str, dict]:
    return {
        v["Properties"]["AlarmName"]: v["Properties"]
        for v in _resources_of_type(template, "AWS::CloudWatch::Alarm").values()
        if isinstance(v["Properties"].get("AlarmName"), str)
        and "rebalance" in v["Properties"]["AlarmName"]
    }


def _stat_from_alarm(props: dict) -> dict:
    """Alarm metric, whether plain or behind FILL(m, 0) math expression."""
    if "Metrics" not in props:
        return {"Namespace": props["Namespace"], "MetricName": props["MetricName"],
                "Stat": props["Statistic"], "Period": props["Period"]}
    stats = [m["MetricStat"] for m in props["Metrics"] if "MetricStat" in m]
    assert len(stats) == 1, props["Metrics"]
    (stat,) = stats
    return {**stat["Metric"], "Stat": stat["Stat"], "Period": stat["Period"]}


# ---------------------------------------------------------------------------
# 1. FleetIntelligenceRebalancePolicy — DynamoDB statements
# ---------------------------------------------------------------------------

class TestFleetLocationsTableAccess:
    """FiFleetLocationsTableAccess: GetItem + Query on fleet-locations base table."""

    def test_actions_are_getitem_and_query(self, ui_template) -> None:
        st = _rebalance_statement(ui_template, "FiFleetLocationsTableAccess")
        assert _as_set(st["Action"]) == {"dynamodb:GetItem", "dynamodb:Query"}, (
            "FiFleetLocationsTableAccess must grant exactly GetItem and Query"
        )

    def test_resource_is_fleet_locations_base_table_only(self, ui_template) -> None:
        """No index/ resource and no table/* wildcard."""
        st = _rebalance_statement(ui_template, "FiFleetLocationsTableAccess")
        resources = _as_set(st["Resource"])
        expected = {_ddb_arn(_FLEET_LOCATIONS_TABLE)}
        assert resources == expected, (
            f"FiFleetLocationsTableAccess resources must be exactly {expected}, "
            f"got {resources}"
        )

    def test_no_table_wildcard(self, ui_template) -> None:
        st = _rebalance_statement(ui_template, "FiFleetLocationsTableAccess")
        for r in _as_set(st["Resource"]):
            assert "table/*" not in r, f"wildcard resource in FiFleetLocationsTableAccess: {r}"


class TestVehicleMovesTableAccess:
    """FiVehicleMovesTableAccess: GetItem + Query + PutItem on vehicle-moves base table."""

    def test_actions_are_getitem_query_putitem(self, ui_template) -> None:
        st = _rebalance_statement(ui_template, "FiVehicleMovesTableAccess")
        assert _as_set(st["Action"]) == {
            "dynamodb:GetItem", "dynamodb:Query", "dynamodb:PutItem"
        }, "FiVehicleMovesTableAccess must grant exactly GetItem, Query, PutItem"

    def test_resource_is_vehicle_moves_base_table_only(self, ui_template) -> None:
        st = _rebalance_statement(ui_template, "FiVehicleMovesTableAccess")
        resources = _as_set(st["Resource"])
        expected = {_ddb_arn(_VEHICLE_MOVES_TABLE)}
        assert resources == expected, (
            f"FiVehicleMovesTableAccess resources must be exactly {expected}, "
            f"got {resources}"
        )

    def test_no_table_wildcard(self, ui_template) -> None:
        st = _rebalance_statement(ui_template, "FiVehicleMovesTableAccess")
        for r in _as_set(st["Resource"]):
            assert "table/*" not in r, f"wildcard resource in FiVehicleMovesTableAccess: {r}"


class TestVehiclesRebalancingUpdateItem:
    """FiVehiclesRebalancingUpdateItem: UpdateItem on vehicles table with
    ForAllValues:StringEquals dynamodb:Attributes condition (G7E-D8).

    The condition restricts the update to the partition key plus the two columns
    the move route writes (locationId, locationAssignedAt).
    Source: https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_policies_examples_dynamodb_attributes.html
    """

    def test_action_is_updateitem_only(self, ui_template) -> None:
        st = _rebalance_statement(ui_template, "FiVehiclesRebalancingUpdateItem")
        assert _as_set(st["Action"]) == {"dynamodb:UpdateItem"}, (
            "FiVehiclesRebalancingUpdateItem must grant exactly UpdateItem "
            "(PutItem replaces the whole item and cannot be attribute-scoped)"
        )

    def test_resource_is_vehicles_base_table_only(self, ui_template) -> None:
        """No index/ resource and no table/* wildcard — GetItem read-before-write
        happens through the existing vehicles grant, not this statement."""
        st = _rebalance_statement(ui_template, "FiVehiclesRebalancingUpdateItem")
        resources = _as_set(st["Resource"])
        expected = {_ddb_arn(_VEHICLES_TABLE)}
        assert resources == expected, (
            f"FiVehiclesRebalancingUpdateItem resources must be exactly {expected}, "
            f"got {resources}"
        )

    def test_attribute_condition_is_present(self, ui_template) -> None:
        """The condition must exist — a missing condition allows UpdateItem on any attribute."""
        st = _rebalance_statement(ui_template, "FiVehiclesRebalancingUpdateItem")
        cond = st.get("Condition", {})
        assert "ForAllValues:StringEquals" in cond, (
            "FiVehiclesRebalancingUpdateItem must carry a ForAllValues:StringEquals "
            "condition on dynamodb:Attributes (G7E-D8)"
        )

    def test_attribute_condition_is_exact_set(self, ui_template) -> None:
        """Exact-set check: adding fleetId would widen the grant silently."""
        st = _rebalance_statement(ui_template, "FiVehiclesRebalancingUpdateItem")
        attrs = frozenset(
            st["Condition"]["ForAllValues:StringEquals"]["dynamodb:Attributes"]
        )
        assert attrs == _UPDATE_ATTRIBUTES, (
            f"dynamodb:Attributes must be exactly {sorted(_UPDATE_ATTRIBUTES)}, "
            f"got {sorted(attrs)}"
        )

    def test_attribute_condition_includes_location_id(self, ui_template) -> None:
        """Mutation guard: dropping locationId leaves the SET in the transaction unguarded."""
        st = _rebalance_statement(ui_template, "FiVehiclesRebalancingUpdateItem")
        attrs = st["Condition"]["ForAllValues:StringEquals"]["dynamodb:Attributes"]
        assert "locationId" in attrs, (
            "locationId must be in the UpdateItem attributes condition; "
            "it is the column the move transaction writes"
        )

    def test_attribute_condition_includes_location_assigned_at(self, ui_template) -> None:
        st = _rebalance_statement(ui_template, "FiVehiclesRebalancingUpdateItem")
        attrs = st["Condition"]["ForAllValues:StringEquals"]["dynamodb:Attributes"]
        assert "locationAssignedAt" in attrs

    def test_no_table_wildcard(self, ui_template) -> None:
        st = _rebalance_statement(ui_template, "FiVehiclesRebalancingUpdateItem")
        for r in _as_set(st["Resource"]):
            assert "table/*" not in r


class TestAvxActionsGetItem:
    """FiAvxActionsGetItem: GetItem only on vsa-{stage}-avx-actions base table.

    G7E-D8: no index, no Query or Scan — the move route calls GetItem
    once for the named Action id, with ConsistentRead.
    """

    def test_action_is_getitem_only(self, ui_template) -> None:
        st = _rebalance_statement(ui_template, "FiAvxActionsGetItem")
        assert _as_set(st["Action"]) == {"dynamodb:GetItem"}, (
            "FiAvxActionsGetItem must grant exactly GetItem "
            "(no Query or Scan — G7E-D8)"
        )

    def test_resource_is_base_table_no_index(self, ui_template) -> None:
        """No /index/ resource — the move route never queries the table."""
        st = _rebalance_statement(ui_template, "FiAvxActionsGetItem")
        resources = _as_set(st["Resource"])
        expected = {_ddb_arn(_AVX_ACTIONS_TABLE)}
        assert resources == expected, (
            f"FiAvxActionsGetItem must cover only the base table {_AVX_ACTIONS_TABLE}, "
            f"got {resources}"
        )
        for r in resources:
            assert "/index/" not in r, f"unexpected index resource: {r}"

    def test_no_table_wildcard(self, ui_template) -> None:
        st = _rebalance_statement(ui_template, "FiAvxActionsGetItem")
        for r in _as_set(st["Resource"]):
            assert "table/*" not in r


class TestFleetsGetItem:
    """FiFleetsGetItem: GetItem only, on the CMS fleets base table only.

    Issue 2026-10-21-fi-rebalance-fleets-by-type: the FI Lambda reads one fleet's
    ``fleetType`` to decide whether rebalancing applies. Nothing lists, queries or
    scans fleets; no index; no condition (an attribute condition was left out, see
    the stack comment). Mutants this must catch: Query/Scan added, ``/index/*``
    added, a table wildcard, a different table, a second statement on the table.
    """

    _FLEETS_TABLE = f"{_STORAGE_PREFIX}-fleets"

    def test_action_is_getitem_only(self, ui_template) -> None:
        st = _rebalance_statement(ui_template, "FiFleetsGetItem")
        assert st["Effect"] == "Allow"
        assert _as_set(st["Action"]) == {"dynamodb:GetItem"}

    def test_resource_is_exactly_the_fleets_base_table(self, ui_template) -> None:
        st = _rebalance_statement(ui_template, "FiFleetsGetItem")
        assert _as_set(st["Resource"]) == {_ddb_arn(self._FLEETS_TABLE)}
        assert "Condition" not in st

    def test_no_other_fi_statement_reaches_the_fleets_table(self, ui_template) -> None:
        """Only FiFleetsGetItem names the fleets table across every FI role policy."""
        fi_docs = [
            v["Properties"]["PolicyDocument"]
            for k, v in ui_template["Resources"].items()
            if v["Type"] in ("AWS::IAM::ManagedPolicy", "AWS::IAM::Policy")
            and k.startswith("FleetIntelligence")
        ]
        assert fi_docs, "no FleetIntelligence policies found"
        naming = [
            s.get("Sid") for doc in fi_docs for s in doc["Statement"]
            if any(a.startswith("dynamodb:") or a == "*" for a in _as_set(s.get("Action", [])))
            and any(f"table/{self._FLEETS_TABLE}" in r or r.endswith(":table/*") or r == "*"
                    for r in _as_set(s.get("Resource", [])) if isinstance(r, str))
        ]
        assert naming == ["FiFleetsGetItem"], naming

    def test_lambda_env_names_the_fleets_table_and_not_the_old_list(self, ui_template) -> None:
        fns = [
            v["Properties"] for k, v in ui_template["Resources"].items()
            if v["Type"] == "AWS::Lambda::Function" and k.startswith("FleetIntelligenceFunction")
        ]
        assert len(fns) == 1, len(fns)
        env = fns[0]["Environment"]["Variables"]
        assert env["FLEETS_TABLE_NAME"] == self._FLEETS_TABLE
        assert "REBALANCE_FLEET_IDS" not in env


# ---------------------------------------------------------------------------
# 2. FleetIntelligenceRebalancePolicy — Glue statements
# ---------------------------------------------------------------------------

class TestFleetRebalanceGlueRead:
    """AdpFleetRebalanceGlueRead: eight named tables, no database/* or table/* wildcard."""

    def test_actions_are_exactly_glue_read_actions(self, ui_template) -> None:
        st = _rebalance_statement(ui_template, "AdpFleetRebalanceGlueRead")
        expected = {
            "glue:GetDatabase", "glue:GetTable", "glue:GetTables", "glue:GetPartitions",
        }
        assert _as_set(st["Action"]) == expected

    def test_glue_resources_include_catalog(self, ui_template) -> None:
        st = _rebalance_statement(ui_template, "AdpFleetRebalanceGlueRead")
        resources = _as_set(st["Resource"])
        assert f"arn:aws:glue:{_ADP_REGION}:{_ACCOUNT}:catalog" in resources, (
            "Athena requires a glue:catalog resource in every Glue grant"
        )

    def test_glue_resources_include_database(self, ui_template) -> None:
        st = _rebalance_statement(ui_template, "AdpFleetRebalanceGlueRead")
        resources = _as_set(st["Resource"])
        expected_db = f"arn:aws:glue:{_ADP_REGION}:{_ACCOUNT}:database/{_FR_DB}"
        assert expected_db in resources

    def test_all_eight_named_tables_are_granted_exact_set(self, ui_template) -> None:
        """Exact-set check: the resources must be exactly the catalog + database + 9 tables.

        A presence-only check (the previous version) allows a tenth table to be added
        silently — mutant M3 (vehicle_state added) survived 39 tests.  The exact set
        is the enforcement.  Spec 9.2 G9-D4 adds depot_utilization_daily (9th table).
        """
        st = _rebalance_statement(ui_template, "AdpFleetRebalanceGlueRead")
        resources = _as_set(st["Resource"])
        arn = f"arn:aws:glue:{_ADP_REGION}:{_ACCOUNT}"
        expected = frozenset({
            f"{arn}:catalog",
            f"{arn}:database/{_FR_DB}",
        } | {
            f"{arn}:table/{_FR_DB}/{t}" for t in _FR_GLUE_TABLES
        })
        assert resources == expected, (
            f"AdpFleetRebalanceGlueRead resources must be exactly the catalog + "
            f"database + {len(_FR_GLUE_TABLES)} named tables.\n"
            f"  extra   = {sorted(resources - expected)}\n"
            f"  missing = {sorted(expected - resources)}"
        )

    def test_no_database_wildcard(self, ui_template) -> None:
        st = _rebalance_statement(ui_template, "AdpFleetRebalanceGlueRead")
        for r in _as_set(st["Resource"]):
            assert not r.endswith(":database/*"), f"database wildcard: {r}"

    def test_no_table_wildcard(self, ui_template) -> None:
        st = _rebalance_statement(ui_template, "AdpFleetRebalanceGlueRead")
        for r in _as_set(st["Resource"]):
            assert not r.endswith(":table/*"), f"table wildcard: {r}"
            assert not r.endswith(f"/{_FR_DB}/*"), f"table wildcard in db: {r}"


# ---------------------------------------------------------------------------
# 3. FleetIntelligenceRebalancePolicy — S3 statements
# ---------------------------------------------------------------------------

class TestFleetRebalanceS3:
    """AdpFleetRebalanceS3Read and AdpFleetRebalanceS3List: two prefixes, no restricted/."""

    def test_s3_read_actions_are_getobject_only(self, ui_template) -> None:
        st = _rebalance_statement(ui_template, "AdpFleetRebalanceS3Read")
        assert _as_set(st["Action"]) == {"s3:GetObject"}

    def test_s3_read_resources_are_on_adp_lake_bucket(self, ui_template) -> None:
        st = _rebalance_statement(ui_template, "AdpFleetRebalanceS3Read")
        for r in _as_set(st["Resource"]):
            assert r.startswith(f"arn:aws:s3:::{_ADP_LAKE_BUCKET}/"), (
                f"AdpFleetRebalanceS3Read resource not on the ADP lake bucket: {r}"
            )

    def test_s3_read_resources_exclude_restricted(self, ui_template) -> None:
        """G7E-D8: never restricted/. Mutation: adding curated/fleet_rebalance/restricted/ fails."""
        st = _rebalance_statement(ui_template, "AdpFleetRebalanceS3Read")
        for r in _as_set(st["Resource"]):
            assert "restricted/" not in r, (
                f"AdpFleetRebalanceS3Read must never reach restricted/: {r}"
            )

    def test_s3_read_prefixes_are_exactly_the_expected_set(
        self, ui_template
    ) -> None:
        """Exact-set check: only the two expected prefixes, nothing wider."""
        st = _rebalance_statement(ui_template, "AdpFleetRebalanceS3Read")
        resources = _as_set(st["Resource"])
        expected = {
            f"arn:aws:s3:::{_ADP_LAKE_BUCKET}/{prefix}*"
            for prefix in _FR_S3_PREFIXES
        }
        assert resources == expected, (
            f"AdpFleetRebalanceS3Read must be exactly {sorted(expected)}, got {sorted(resources)}"
        )

    def test_s3_list_action_is_listbucket(self, ui_template) -> None:
        st = _rebalance_statement(ui_template, "AdpFleetRebalanceS3List")
        assert _as_set(st["Action"]) == {"s3:ListBucket"}

    def test_s3_list_resource_is_lake_bucket(self, ui_template) -> None:
        st = _rebalance_statement(ui_template, "AdpFleetRebalanceS3List")
        resources = _as_set(st["Resource"])
        assert resources == {f"arn:aws:s3:::{_ADP_LAKE_BUCKET}"}

    def test_s3_list_condition_excludes_restricted(self, ui_template) -> None:
        """G7E-D8: the ListBucket condition must not include restricted/."""
        st = _rebalance_statement(ui_template, "AdpFleetRebalanceS3List")
        prefixes = st.get("Condition", {}).get("StringLike", {}).get("s3:prefix", [])
        for p in prefixes:
            assert "restricted/" not in p, (
                f"AdpFleetRebalanceS3List condition must not include restricted/: {p}"
            )

    def test_s3_list_condition_covers_fleet_rebalance_and_fleet_bookings(
        self, ui_template
    ) -> None:
        st = _rebalance_statement(ui_template, "AdpFleetRebalanceS3List")
        prefixes = set(st.get("Condition", {}).get("StringLike", {}).get("s3:prefix", []))
        for prefix in _FR_S3_PREFIXES:
            bare = prefix.rstrip("/")
            wildcard = f"{prefix}*"
            assert bare in prefixes or wildcard in prefixes, (
                f"s3:prefix condition must include {bare} or {wildcard}; got {sorted(prefixes)}"
            )


# ---------------------------------------------------------------------------
# 3b. FiViewGenerationsDelete — rebalance root  (b-W2)
# ---------------------------------------------------------------------------

def _view_generations_delete_stmt(template: dict) -> dict:
    """FiViewGenerationsDelete is in the FI role's default policy (AWS::IAM::Policy)."""
    for resource in template.get("Resources", {}).values():
        rtype = resource.get("Type", "")
        if rtype not in ("AWS::IAM::Policy", "AWS::IAM::ManagedPolicy"):
            continue
        doc = resource.get("Properties", {}).get("PolicyDocument", {})
        for stmt in doc.get("Statement", []):
            if stmt.get("Sid") == "FiViewGenerationsDelete":
                return stmt
    # Also check inline policies on IAM roles
    for resource in template.get("Resources", {}).values():
        if resource.get("Type") != "AWS::IAM::Role":
            continue
        for inline in resource.get("Properties", {}).get("Policies", []):
            doc = inline.get("PolicyDocument", {})
            for stmt in doc.get("Statement", []):
                if stmt.get("Sid") == "FiViewGenerationsDelete":
                    return stmt
    raise AssertionError("FiViewGenerationsDelete not found in template")


class TestRebalanceViewGenerationsDelete:
    """FiViewGenerationsDelete must include the rebalance cache root (b-W2).

    ``_pub`` calls ``lifecycle_cache.prune(0, root=rebalance_views_root())``
    on every refresh; if the delete pattern is absent, ``prune`` silently
    logs an error (it never raises) and generations accumulate until the
    7-day Athena output expiry.

    Pattern: ``_cache/fi-rebalance-v1/2*Z-*/*`` — same layout as recall/warranty
    (no w{window}/ folder; generation directly under the root).
    """

    def test_rebalance_root_in_view_generations_delete(self, ui_template) -> None:
        stmt = _view_generations_delete_stmt(ui_template)
        resources = _as_set(stmt["Resource"])
        assert any("fi-rebalance-v1" in r for r in resources), (
            "FiViewGenerationsDelete has no resource matching 'fi-rebalance-v1'; "
            "lifecycle_cache.prune for the rebalance cache will always silently fail "
            "(b-W2). Add the pattern derived from lifecycle_cache.rebalance_views_root."
        )

    def test_rebalance_delete_pattern_matches_generation_layout(self, ui_template) -> None:
        """The pattern must match lifecycle_cache's generation-path convention."""
        stmt = _view_generations_delete_stmt(ui_template)
        resources = _as_set(stmt["Resource"])
        rebalance_resources = [r for r in resources if "fi-rebalance-v1" in r]
        assert rebalance_resources, "no fi-rebalance-v1 resource (see previous test)"
        for r in rebalance_resources:
            # Generation objects are under _cache/fi-rebalance-v1/<gen>/<kind>/<name>
            # The pattern must not match manifest keys (manifest.json is at the root).
            assert "2*Z-*" in r or "2*Z" in r, (
                f"fi-rebalance-v1 delete pattern must include a generation prefix "
                f"(e.g. '2*Z-*/*') to avoid matching the manifest key: {r!r}"
            )

    def test_rebalance_delete_root_derived_from_lifecycle_cache(self, ui_template) -> None:
        """The root prefix must equal what lifecycle_cache.rebalance_views_root returns."""
        import sys  # noqa: PLC0415
        _svc = str(_DEPLOYMENT.parent / "services" / "fleet_intelligence")
        if _svc not in sys.path:
            sys.path.insert(0, _svc)
        from lifecycle_cache import rebalance_views_root  # noqa: PLC0415
        import os  # noqa: PLC0415
        # Evaluate with the same env the stack uses.
        os.environ.setdefault("ATHENA_OUTPUT_LOC", f"s3://cms-{_STAGE}-fi-results/fleet-intelligence/")
        result = rebalance_views_root()
        if result is None:
            pytest.skip("ATHENA_OUTPUT_LOC not set; root derivation skipped")
        _, root_prefix = result
        # root_prefix ends with /; the IAM resource needs the bucket name too.
        stmt = _view_generations_delete_stmt(ui_template)
        resources = _as_set(stmt["Resource"])
        root_segment = root_prefix.lstrip("/").rstrip("/").split("/")[-1]  # fi-rebalance-v1
        assert any(root_segment in r for r in resources), (
            f"lifecycle_cache.rebalance_views_root root segment {root_segment!r} "
            f"not found in any FiViewGenerationsDelete resource: {sorted(resources)}"
        )


# ---------------------------------------------------------------------------
# 4. FleetRebalanceCacheRefreshRule
# ---------------------------------------------------------------------------

class TestFleetRebalanceCacheRefreshRule:
    """The daily EventBridge rule that triggers the rebalancing cache refresh."""

    def test_daily_rule_is_cron_40_6_utc(self, ui_template) -> None:
        """cron(40 6 * * ? *) — 06:40 UTC daily, after the AVX agent (G7E-D2)."""
        props = _rebalance_rule(ui_template)
        assert props["ScheduleExpression"] == _REBALANCE_SCHEDULE, (
            f"FleetRebalanceCacheRefreshRule schedule must be {_REBALANCE_SCHEDULE!r} "
            f"(06:40 UTC daily), got {props['ScheduleExpression']!r}"
        )

    def test_rule_input_is_refresh_rebalance_cache(self, ui_template) -> None:
        props = _rebalance_rule(ui_template)
        (target,) = props["Targets"]
        actual = json.loads(target["Input"])
        assert actual == _REBALANCE_TASK_INPUT, (
            f"rule input must be {_REBALANCE_TASK_INPUT}, got {actual}"
        )

    def test_rule_has_zero_retries(self, ui_template) -> None:
        props = _rebalance_rule(ui_template)
        (target,) = props["Targets"]
        retry = target.get("RetryPolicy", {}).get("MaximumRetryAttempts")
        assert retry == 0, (
            f"FleetRebalanceCacheRefreshRule must have MaximumRetryAttempts=0, got {retry}"
        )


# ---------------------------------------------------------------------------
# 5. Rebalancing alarms
# ---------------------------------------------------------------------------

_EXPECTED_ALARM_NAMES = {
    f"{_UI_STACK}-fi-rebalance-refresh-failing",
    f"{_UI_STACK}-fi-rebalance-views-stale",
}

# (metric_name, period_s, threshold, operator, missing_data)
_EXPECTED_ALARM_SETTINGS = {
    f"{_UI_STACK}-fi-rebalance-refresh-failing": (
        "RebalanceRefreshFailed", 108000, 1,
        "GreaterThanOrEqualToThreshold", "notBreaching",
    ),
    f"{_UI_STACK}-fi-rebalance-views-stale": (
        "RebalanceRefreshSucceeded", 108000, 1,
        "LessThanThreshold", "breaching",
    ),
}


class TestRebalanceRefreshAlarms:
    """Two alarms: refresh failing and views stale."""

    def test_exactly_two_rebalance_alarms_exist(self, ui_template) -> None:
        alarms = _rebalance_alarms(ui_template)
        assert set(alarms) == _EXPECTED_ALARM_NAMES, (
            f"expected alarms {sorted(_EXPECTED_ALARM_NAMES)}, "
            f"got {sorted(alarms)}"
        )

    @pytest.mark.parametrize("alarm_name", sorted(_EXPECTED_ALARM_SETTINGS))
    def test_alarm_evaluation_is_exact(self, ui_template, alarm_name) -> None:
        metric, period, threshold, operator, missing = _EXPECTED_ALARM_SETTINGS[alarm_name]
        alarms = _rebalance_alarms(ui_template)
        assert alarm_name in alarms, (
            f"alarm {alarm_name!r} not found; "
            f"present: {sorted(alarms)}"
        )
        props = alarms[alarm_name]
        stat = _stat_from_alarm(props)
        assert stat["Namespace"] == _NAMESPACE, f"{alarm_name}: namespace mismatch"
        assert stat["MetricName"] == metric, f"{alarm_name}: metric mismatch"
        assert stat["Period"] == period, f"{alarm_name}: period mismatch (30 h = 108000 s)"
        assert props["Threshold"] == threshold, f"{alarm_name}: threshold mismatch"
        assert props["ComparisonOperator"] == operator
        assert props["EvaluationPeriods"] == 1
        assert props["DatapointsToAlarm"] == 1
        assert props["TreatMissingData"] == missing

    def test_stale_alarm_uses_fill(self, ui_template) -> None:
        """FILL(m, 0) is essential: a plain metric ignores the gap once any datapoint is
        in the evaluated range, so a schedule that stops writing records never alarms.
        Mutation: removing FILL (using a plain metric) must fail this test."""
        stale_name = f"{_UI_STACK}-fi-rebalance-views-stale"
        alarms = _rebalance_alarms(ui_template)
        props = alarms[stale_name]
        # A FILL-based alarm has a `Metrics` list with a math-expression entry.
        assert "Metrics" in props, (
            f"{stale_name}: must be a MathExpression alarm using FILL(m, 0), "
            "not a plain metric alarm"
        )
        math_entries = [m for m in props["Metrics"] if m.get("Expression")]
        assert len(math_entries) == 1, (
            f"{stale_name}: expected one math expression, got {len(math_entries)}"
        )
        assert "FILL" in math_entries[0]["Expression"], (
            f"{stale_name}: math expression must use FILL, "
            f"got {math_entries[0]['Expression']!r}"
        )

    def test_failing_alarm_is_not_breaching_on_missing_data(self, ui_template) -> None:
        failing_name = f"{_UI_STACK}-fi-rebalance-refresh-failing"
        alarms = _rebalance_alarms(ui_template)
        props = alarms[failing_name]
        assert props["TreatMissingData"] == "notBreaching", (
            f"{failing_name}: daily schedule means missing data is normal on days "
            "with no failures; NOT_BREACHING prevents false alarms"
        )

    def test_stale_alarm_is_breaching_on_missing_data(self, ui_template) -> None:
        stale_name = f"{_UI_STACK}-fi-rebalance-views-stale"
        alarms = _rebalance_alarms(ui_template)
        props = alarms[stale_name]
        assert props["TreatMissingData"] == "breaching", (
            f"{stale_name}: a schedule that stops writing records must alarm; "
            "BREACHING triggers even when no datapoints exist (FILL makes the gap 0)"
        )

    def test_alarm_metrics_are_the_names_the_handler_emits(self, ui_template) -> None:
        """Cross-boundary tie (cycle 2 requirement; cycle 1 revB-M7 survived): the two
        rebalance alarms watch exactly the metric names, namespace and Stage dimension
        that index.py's ``_emit_rebalance_refresh_metrics`` writes, resolved by AST from
        rebalance_refresh.py's constants through index.py's aliases (no import, no copy of
        either side's constants). Renaming the name on the handler side alone, pointing
        the emitter at another constant, or emitting a value under a different key than
        the one declared fails here."""
        import ast  # noqa: PLC0415

        fi_dir = _DEPLOYMENT.parent / "services" / "fleet_intelligence"
        rr = {
            n.targets[0].id: n.value.value
            for n in ast.parse((fi_dir / "rebalance_refresh.py").read_text()).body
            if isinstance(n, ast.Assign) and len(n.targets) == 1
            and isinstance(n.targets[0], ast.Name)
            and isinstance(n.value, ast.Constant) and isinstance(n.value.value, str)
        }
        index_tree = ast.parse((fi_dir / "index.py").read_text())
        consts: dict[str, str] = {}
        for n in index_tree.body:
            if not (isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name)):
                continue
            v = n.value
            if isinstance(v, ast.Constant) and isinstance(v.value, str):
                consts[n.targets[0].id] = v.value
            elif (isinstance(v, ast.Attribute) and isinstance(v.value, ast.Name)
                  and v.value.id == "rebalance_refresh" and v.attr in rr):
                consts[n.targets[0].id] = rr[v.attr]
        (emitter,) = [n for n in index_tree.body
                      if isinstance(n, ast.FunctionDef) and n.name == "_emit_rebalance_refresh_metrics"]

        def resolve(node: ast.AST) -> str:
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                return node.value
            assert isinstance(node, ast.Name) and node.id in consts, ast.dump(node)
            return consts[node.id]

        declared: set[str] = set()      # CloudWatchMetrics[].Metrics[].Name
        namespaces: set[str] = set()
        dimensions: list = []
        value_keys: set[str] = set()    # top-level record keys that carry a metric value
        record_literal_keys: set[str] = set()  # literal string keys in the top-level record
        for d in ast.walk(emitter):
            if not isinstance(d, ast.Dict):
                continue
            keys = [k.value if isinstance(k, ast.Constant) else None for k in d.keys]
            if "Name" in keys and "Unit" in keys:
                declared.add(resolve(d.values[keys.index("Name")]))
            if "Namespace" in keys:
                namespaces.add(resolve(d.values[keys.index("Namespace")]))
                dimensions.append(ast.literal_eval(d.values[keys.index("Dimensions")]))
            if "_aws" in keys:
                value_keys = {resolve(k) for k in d.keys
                              if isinstance(k, ast.Name) and k.id.startswith("_METRIC_")}
                record_literal_keys = {
                    k.value for k in d.keys
                    if isinstance(k, ast.Constant) and isinstance(k.value, str) and k.value != "_aws"
                }
        assert len(declared) == 2, declared
        assert value_keys == declared, (value_keys, declared)
        assert namespaces == {_NAMESPACE} and dimensions == [[["Stage"]]], (namespaces, dimensions)
        dim_names = {name for dim_set_list in dimensions for dim_set in dim_set_list for name in dim_set}
        assert dim_names <= record_literal_keys, (dim_names, record_literal_keys)

        alarms = _rebalance_alarms(ui_template)
        assert set(alarms) == _EXPECTED_ALARM_NAMES, sorted(alarms)
        watched = set()
        for name, props in alarms.items():
            stat = _stat_from_alarm(props)
            dims = props.get("Dimensions") if "Metrics" not in props else stat.get("Dimensions")
            assert stat["Namespace"] == _NAMESPACE, name
            assert dims == [{"Name": "Stage", "Value": _STAGE}], (name, dims)
            watched.add(stat["MetricName"])
        assert watched == declared, {"alarms": sorted(watched), "handler": sorted(declared)}




# ---------------------------------------------------------------------------
# 5a. Six rebalancing API methods with COGNITO_USER_POOLS authorization (b-W3b)
# ---------------------------------------------------------------------------

# The six routes added in G7E-D8 (task 7.2).
_EXPECTED_REBALANCE_METHODS = frozenset({
    ("GET",  "locations"),
    ("GET",  "utilization"),
    ("GET",  "demand"),
    ("GET",  "gaps"),
    ("GET",  "moves"),
    ("POST", "moves"),
})


class TestRebalancingApiMethods:
    """The six rebalancing methods exist in the synthesized API and each carries
    COGNITO_USER_POOLS authorization (b-W3b).

    A previous gap (M5: POST moves deleted) survived the entire stack suite because
    no stack test pinned which methods existed; only services/.../test_authorization.py
    caught it, and that test was authored from the (wrong) stack paths.
    """

    def _api_resources(self, template: dict) -> dict[str, dict]:
        """Return {logicalId: resource} for the AWS::ApiGateway::Method resources on CMSAPI.

        Stage E Group 8 adds a second ``POST .../moves`` (``internal/moves``) on its own
        IAM-authorized REST API; that one is pinned in test_ui_stack_fi_internal_moves.py.
        These tests are about the six Cognito routes on CMSAPI, so they read only CMSAPI.
        """
        (cmsapi,) = [k for k, v in template["Resources"].items()
                     if v["Type"] == "AWS::ApiGateway::RestApi"
                     and v["Properties"].get("Name") == f"{_UI_STACK}-api"]
        return {k: v for k, v in template["Resources"].items()
                if v["Type"] == "AWS::ApiGateway::Method"
                and v["Properties"].get("RestApiId") == {"Ref": cmsapi}}

    def test_all_six_rebalance_methods_exist(self, ui_template) -> None:
        """The stack synthesizes exactly the six (method, path-segment) pairs."""
        methods = self._api_resources(ui_template)
        found: set[tuple[str, str]] = set()
        for props in methods.values():
            p = props.get("Properties", {})
            http = p.get("HttpMethod", "")
            res_ref = p.get("ResourceId")
            if not isinstance(res_ref, dict):
                continue
            # ResourceId is {"Ref": "<logicalId>"} — look up the path part segment.
            res_logical = res_ref.get("Ref")
            if res_logical is None:
                continue
            res_props = template_resources = ui_template["Resources"].get(res_logical, {}).get("Properties", {})
            segment = res_props.get("PathPart")
            if segment and (http, segment) in _EXPECTED_REBALANCE_METHODS:
                found.add((http, segment))
        assert found == _EXPECTED_REBALANCE_METHODS, (
            f"Expected rebalancing methods: {sorted(_EXPECTED_REBALANCE_METHODS)}\n"
            f"Found: {sorted(found)}\n"
            f"Missing: {sorted(_EXPECTED_REBALANCE_METHODS - found)}\n"
            f"Extra: {sorted(found - _EXPECTED_REBALANCE_METHODS)}"
        )

    def test_all_six_rebalance_methods_have_cognito_auth(self, ui_template) -> None:
        """Each rebalancing method must carry COGNITO_USER_POOLS authorization."""
        methods = self._api_resources(ui_template)
        for logical, resource in methods.items():
            p = resource.get("Properties", {})
            http = p.get("HttpMethod", "")
            res_ref = p.get("ResourceId")
            if not isinstance(res_ref, dict):
                continue
            res_logical = res_ref.get("Ref")
            if res_logical is None:
                continue
            res_props = ui_template["Resources"].get(res_logical, {}).get("Properties", {})
            segment = res_props.get("PathPart")
            if (http, segment) not in _EXPECTED_REBALANCE_METHODS:
                continue
            auth_type = p.get("AuthorizationType")
            assert auth_type == "COGNITO_USER_POOLS", (
                f"{http} {segment} (logical {logical}): expected AuthorizationType "
                f"COGNITO_USER_POOLS, got {auth_type!r}"
            )


# ---------------------------------------------------------------------------
# 5b. move_outcomes view bases: cms_ingest Glue + S3 grants (b-C3)
# ---------------------------------------------------------------------------

# The move_outcomes view in adp_{stage}_fleet_rebalance reads from:
#   adp_{stage}_cms_ingest.vehicle_moves  (Iceberg, curated/cms-ingest/vehicle_moves/)
#   adp_{stage}_cms_ingest.fleet_locations (Iceberg, curated/cms-ingest/fleet_locations/)
# Athena resolves views as the caller, so the FI role needs Glue + S3 on both tables.
# The ADP Lake Formation half is already granted; only the IAM half was missing (b-C3).
# Spec 9.2 adds vehicle_groundings (depot_utilization_daily's grounding exclusion).
_MOVE_OUTCOMES_BASES = ("vehicle_moves", "fleet_locations", "vehicle_groundings")
_MOVE_OUTCOMES_CMS_INGEST_PREFIXES = tuple(
    f"curated/cms-ingest/{t}/" for t in _MOVE_OUTCOMES_BASES
)
_CI_DB = f"adp_{_STAGE}_cms_ingest"
_MOVE_OUTCOMES_GLUE_SID = "AdpRebalanceMoveOutcomesBasesGlueRead"


class TestMoveOutcomesBaseGrants:
    """Verify that the FleetIntelligenceRebalancePolicy grants read access to the
    cms_ingest tables that the move_outcomes view resolves to (b-C3).

    Athena resolves views as the calling role (see ui_stack.py comment at the
    naming module reference).  Without Glue GetTable on the base tables and
    s3:GetObject on their data prefix, every outcomes query fails with
    AccessDeniedException and the history tab never shows outcome data.

    ADP's Lake Formation grants already cover the LF half (ADP
    fleet_rebalance_stack.py CMS_FI_NEW_CMS_INGEST_TABLES); only the IAM half
    was missing.
    """

    def test_move_outcomes_bases_glue_sid_exists(self, ui_template) -> None:
        """The rebalance policy has a dedicated Glue statement for cms_ingest bases."""
        doc = _rebalance_policy_document(ui_template)
        sids = [s.get("Sid") for s in doc["Statement"]]
        assert _MOVE_OUTCOMES_GLUE_SID in sids, (
            f"{_MOVE_OUTCOMES_GLUE_SID!r} not found in FleetIntelligenceRebalancePolicy. "
            f"SIDs: {sorted(sids)}"
        )

    def test_move_outcomes_bases_glue_covers_both_tables(self, ui_template) -> None:
        st = _rebalance_statement(ui_template, _MOVE_OUTCOMES_GLUE_SID)
        resources = _as_set(st["Resource"])
        arn = f"arn:aws:glue:{_ADP_REGION}:{_ACCOUNT}"
        assert f"{arn}:database/{_CI_DB}" in resources, (
            f"cms_ingest database ARN missing from {_MOVE_OUTCOMES_GLUE_SID}"
        )
        for table in _MOVE_OUTCOMES_BASES:
            expected = f"{arn}:table/{_CI_DB}/{table}"
            assert expected in resources, (
                f"cms_ingest.{table} not granted in {_MOVE_OUTCOMES_GLUE_SID}; "
                "move_outcomes view Athena resolution will fail at runtime"
            )

    def test_move_outcomes_bases_glue_covers_only_named_tables(self, ui_template) -> None:
        """No database/* or table/* wildcard — only the two base tables."""
        st = _rebalance_statement(ui_template, _MOVE_OUTCOMES_GLUE_SID)
        for r in _as_set(st["Resource"]):
            assert not r.endswith(f"/{_CI_DB}/*"), (
                f"wildcard cms_ingest grant in {_MOVE_OUTCOMES_GLUE_SID}: {r!r}"
            )

    def test_move_outcomes_bases_glue_resources_exact_set(self, ui_template) -> None:
        """Exact-set: catalog + database + exactly the two base-table ARNs.

        A presence-only check (covers_both_tables + covers_only_named_tables) allows
        a third table such as vehicle_state (location PII) to be silently added;
        mutant b2-bases-vehicle-state survived those two tests (W2).
        """
        st = _rebalance_statement(ui_template, _MOVE_OUTCOMES_GLUE_SID)
        resources = _as_set(st["Resource"])
        arn = f"arn:aws:glue:{_ADP_REGION}:{_ACCOUNT}"
        expected = frozenset({
            f"{arn}:catalog",
            f"{arn}:database/{_CI_DB}",
        } | {
            f"{arn}:table/{_CI_DB}/{t}" for t in _MOVE_OUTCOMES_BASES
        })
        assert resources == expected, (
            f"{_MOVE_OUTCOMES_GLUE_SID} resources must be exactly catalog + database + "
            f"the three named tables.\n"
            f"  extra   = {sorted(resources - expected)}\n"
            f"  missing = {sorted(expected - resources)}"
        )

    def test_move_outcomes_bases_glue_actions_and_effect_exact(self, ui_template) -> None:
        """Exact actions, Allow, and no NotAction or NotResource (cycle 3 be-W2).

        The resources are pinned above; the actions were not, so glue:UpdateTable
        or glue:* on ADP's cms_ingest.{vehicle_moves,fleet_locations} passed every
        stack test (mutant be3-glue-update-action survived).
        """
        st = _rebalance_statement(ui_template, _MOVE_OUTCOMES_GLUE_SID)
        actions = _as_set(st["Action"])
        expected = frozenset({
            "glue:GetDatabase", "glue:GetTable", "glue:GetTables", "glue:GetPartitions",
        })
        assert actions == expected, (
            f"{_MOVE_OUTCOMES_GLUE_SID} actions must be exactly the four Glue reads.\n"
            f"  extra   = {sorted(actions - expected)}\n"
            f"  missing = {sorted(expected - actions)}"
        )
        assert st.get("Effect") == "Allow", st.get("Effect")
        assert "NotAction" not in st and "NotResource" not in st, sorted(st)

    def test_move_outcomes_bases_s3_prefixes_in_rebalance_read(self, ui_template) -> None:
        """curated/cms-ingest/vehicle_moves/ and .../fleet_locations/ are in the
        S3 read statement so Athena can fetch the table data."""
        st = _rebalance_statement(ui_template, "AdpFleetRebalanceS3Read")
        resources = _as_set(st["Resource"])
        for prefix in _MOVE_OUTCOMES_CMS_INGEST_PREFIXES:
            expected = f"arn:aws:s3:::{_ADP_LAKE_BUCKET}/{prefix}*"
            assert expected in resources, (
                f"S3 read for {prefix!r} missing from AdpFleetRebalanceS3Read; "
                "move_outcomes base table data unreachable (b-C3)"
            )

    def test_move_outcomes_bases_s3_prefixes_in_list_condition(self, ui_template) -> None:
        st = _rebalance_statement(ui_template, "AdpFleetRebalanceS3List")
        prefixes = set(st.get("Condition", {}).get("StringLike", {}).get("s3:prefix", []))
        for prefix in _MOVE_OUTCOMES_CMS_INGEST_PREFIXES:
            bare = prefix.rstrip("/")
            assert bare in prefixes or f"{prefix}*" in prefixes, (
                f"s3:prefix condition must include {bare} or {prefix}*; got {sorted(prefixes)}"
            )


# ---------------------------------------------------------------------------
# 6. Cross-boundary pin: moves.py Update attributes vs policy set  (b-C2)
# ---------------------------------------------------------------------------

import ast as _ast
import re as _re

_MOVES_PY = _DEPLOYMENT.parent / "services" / "fleet_intelligence" / "moves.py"


def _extract_moves_vehicles_update_attrs(path: "Path | None" = None) -> set[str]:
    """AST-read moves.py and return every attribute name accessed by the vehicles
    Update item in the move transaction (Key keys, UpdateExpression targets,
    ConditionExpression attribute references).

    ``dynamodb:Attributes`` counts every attribute a request names, including those
    in condition expressions.  Any attribute present here but absent from the IAM
    policy set causes AccessDeniedException at runtime (b-C2 root cause analysis).

    Raises ValueError if any of Key/UpdateExpression/ConditionExpression in a
    vehicles Update item is not a string literal (non-literals silently hide
    attribute names from the cross-pin check).
    """
    resolved_path = path if path is not None else _MOVES_PY
    src = resolved_path.read_text()
    tree = _ast.parse(src, filename=str(resolved_path))

    attrs: set[str] = set()

    for node in _ast.walk(tree):
        # Looking for txn_items.append({"Update": {...}})
        if not (
            isinstance(node, _ast.Call)
            and isinstance(node.func, _ast.Attribute)
            and node.func.attr == "append"
            and node.args
            and isinstance(node.args[0], _ast.Dict)
        ):
            continue
        outer_dict = node.args[0]
        # Find the "Update" key
        upd_val = None
        for k, v in zip(outer_dict.keys, outer_dict.values):
            if isinstance(k, _ast.Constant) and k.value == "Update" and isinstance(v, _ast.Dict):
                upd_val = v
                break
        if upd_val is None:
            continue

        # Materialize the Update dict to a {str: AST} map
        upd: dict[str, _ast.AST] = {}
        for k, v in zip(upd_val.keys, upd_val.values):
            if isinstance(k, _ast.Constant) and isinstance(k.value, str):
                upd[k.value] = v

        # Key — string dict keys
        key_node = upd.get("Key")
        if isinstance(key_node, _ast.Dict):
            for k in key_node.keys:
                if isinstance(k, _ast.Constant) and isinstance(k.value, str):
                    attrs.add(k.value)

        # UpdateExpression / ConditionExpression — attribute names in the strings.
        # An attribute name is a word boundary identifier that does not start with ':'
        # and is not a DynamoDB keyword (SET, AND, OR, NOT).
        _DDB_KEYWORDS = frozenset(
            {"SET", "REMOVE", "ADD", "DELETE", "AND", "OR", "NOT", "BETWEEN", "IN"}
        )
        for expr_key in ("UpdateExpression", "ConditionExpression"):
            expr_node = upd.get(expr_key)
            if expr_node is None:
                continue
            if not (isinstance(expr_node, _ast.Constant) and isinstance(expr_node.value, str)):
                raise ValueError(
                    f"_extract_moves_vehicles_update_attrs: {expr_key} in the vehicles "
                    f"Update is not a string literal (got {_ast.dump(expr_node)}). "
                    "A non-literal silently hides attribute names from the cross-pin "
                    "check. Use a string literal in moves.py or update the extractor."
                )
            # Attribute names: word identifiers NOT preceded by ':' and NOT
            # immediately followed by '(' (function names such as attribute_exists
            # or attribute_not_exists are not attribute names — Decision 1d).
            for name in _re.findall(
                r'(?<!:)\b([a-zA-Z][a-zA-Z0-9_]*)\b(?!\s*\()', expr_node.value
            ):
                if name.upper() not in _DDB_KEYWORDS:
                    attrs.add(name)

    return attrs


def _read_update_attrs_or_fail() -> set[str]:
    """The real moves.py's vehicles Update attributes, or an AssertionError.

    The extractor refuses (ValueError) a Key/UpdateExpression/ConditionExpression it
    can't read as a literal, because a non-literal can hide an attribute from the
    cross-pin.  On the real moves.py that refusal IS the cross-pin failing, so it is
    raised as this test's own assertion, naming the expression it could not read.
    """
    try:
        return _extract_moves_vehicles_update_attrs()
    except ValueError as exc:
        raise AssertionError(
            "moves.py's vehicles Update must use string-literal Key / UpdateExpression / "
            "ConditionExpression so every attribute it names can be checked against "
            f"FiVehiclesRebalancingUpdateItem's dynamodb:Attributes set: {exc}"
        ) from exc


class TestMovesUpdateAttributesCrossPin:
    """Cross-boundary: every attribute moves.py's vehicles Update requests must be
    in the policy's ``dynamodb:Attributes`` set.

    ``ForAllValues:StringEquals`` on ``dynamodb:Attributes`` means the request set
    must be a SUBSET of the policy set.  A condition expression is a request parameter
    (per the DynamoDB Developer Guide), so its attributes count.  One attribute outside
    the set → ``AccessDeniedException`` on every approved move (b-C2 finding).

    The test reads the actual attribute names from moves.py by AST so the two sides
    are always checked against each other, not against a shared constant both were
    written from.  Mutation guard: adding ``fleetId`` back to the condition → this
    test fails before any deployment.
    """

    def test_moves_update_attributes_are_subset_of_policy_set(self, ui_template) -> None:
        st = _rebalance_statement(ui_template, "FiVehiclesRebalancingUpdateItem")
        policy_attrs = frozenset(
            st["Condition"]["ForAllValues:StringEquals"]["dynamodb:Attributes"]
        )
        update_attrs = _read_update_attrs_or_fail()
        assert update_attrs, (
            "AST walk found no Update attributes in moves.py; "
            "_extract_moves_vehicles_update_attrs may need updating"
        )
        for attr in sorted(update_attrs):
            assert attr in policy_attrs, (
                f"moves.py uses attribute {attr!r} in the vehicles Update "
                f"(Key / UpdateExpression / ConditionExpression) but it is not in "
                f"FiVehiclesRebalancingUpdateItem's dynamodb:Attributes set "
                f"{sorted(policy_attrs)}. Either add the attribute to "
                f"FiVehiclesRebalancingUpdateItem in ui_stack.py (which widens the "
                f"grant) or remove it from the code expression."
            )

    def test_extraction_finds_expected_attributes(self) -> None:
        """Anti-vacuity: the AST walk must find at least the key and two SET columns."""
        update_attrs = _read_update_attrs_or_fail()
        for expected in ("vehicleId", "locationId", "locationAssignedAt"):
            assert expected in update_attrs, (
                f"AST extraction did not find {expected!r} in moves.py vehicles Update; "
                "the extraction logic may need updating if the Update structure changed"
            )

    def test_extraction_does_not_count_function_names(self, tmp_path) -> None:
        """Decision 1d: attribute_exists(locationId) yields 'locationId', NOT 'attribute_exists'.

        DynamoDB function names are not attribute names; including them in the
        cross-pin set compares unlike objects and silently hides real new attributes.
        BinOp refusal (non-literal expression) is tested separately and must be kept.

        S1 (review cycle 2): asserts set equality so that a regex without the
        trailing \\b can be caught (the old check only tested absence of one name).
        """
        src = (
            "def f(txn_items, t):\n"
            "    txn_items.append({'Update': {\n"
            "        'Key': {'vehicleId': 'v'},\n"
            "        'UpdateExpression': 'SET locationId = :to',\n"
            "        'ConditionExpression': 'attribute_exists(locationId)',\n"
            "    }})\n"
        )
        fake = tmp_path / "moves.py"
        fake.write_text(src)
        attrs = _extract_moves_vehicles_update_attrs(fake)
        assert attrs == {"vehicleId", "locationId"}, (
            "attribute_exists(locationId) must yield exactly "
            "{vehicleId, locationId} (function name excluded, argument kept); "
            f"got {attrs!r}"
        )
        # attribute_not_exists is also a function name — same rule
        src2 = src.replace("attribute_exists", "attribute_not_exists")
        fake2 = tmp_path / "moves2.py"
        fake2.write_text(src2)
        attrs2 = _extract_moves_vehicles_update_attrs(fake2)
        assert attrs2 == {"vehicleId", "locationId"}, (
            "attribute_not_exists(locationId) must yield exactly "
            "{vehicleId, locationId} (function name excluded); "
            f"got {attrs2!r}"
        )

    def test_extraction_raises_on_binop_condition_expression(self, tmp_path) -> None:
        """Fail-fast on a non-literal ConditionExpression (mutant b2-cond-concat-vin).
        A BinOp like 'locationId = :from' + ' AND attribute_exists(vin)' hides the
        extra 'vin' attribute from the cross-pin check; the extractor must raise
        rather than silently skip it."""
        src = (
            "def f(txn_items, t):\n"
            "    txn_items.append({'Update': {\n"
            "        'Key': {'vehicleId': 'v'},\n"
            "        'UpdateExpression': 'SET locationId = :to',\n"
            "        'ConditionExpression': 'locationId = :from'"
            " + ' AND attribute_exists(vin)',\n"
            "    }})\n"
        )
        fake = tmp_path / "moves.py"
        fake.write_text(src)
        with pytest.raises(ValueError, match="ConditionExpression"):
            _extract_moves_vehicles_update_attrs(fake)

    def test_extraction_set_equality_for_known_expressions(self, tmp_path) -> None:
        """C1: extractor returns exactly the expected attribute sets for four canonical
        ConditionExpression shapes, each with Key={'vehicleId': 'v'}.

        This pins both what IS included and what is NOT — a loose 'absent' check lets
        the regex backtrack and return truncated names (attribute_exist, siz) which
        look like real attribute names and silently corrupt the cross-pin.
        """
        def _attrs_for(condition_expr: str, update_expr: str = "SET locationId = :to") -> set:
            src = (
                "def f(txn_items, t):\n"
                "    txn_items.append({'Update': {\n"
                "        'Key': {'vehicleId': 'v'},\n"
                f"        'UpdateExpression': {update_expr!r},\n"
                f"        'ConditionExpression': {condition_expr!r},\n"
                "    }})\n"
            )
            fake = tmp_path / f"moves_{abs(hash(condition_expr))}.py"
            fake.write_text(src)
            return _extract_moves_vehicles_update_attrs(fake)

        # Case 1: simple equality — no functions; Key contributes vehicleId
        assert _attrs_for("locationId = :from") == {"vehicleId", "locationId"}, (
            "'locationId = :from' must yield exactly {vehicleId, locationId}"
        )

        # Case 2: attribute_exists(vehicleId) — function excluded, argument kept
        assert _attrs_for("locationId = :from AND attribute_exists(vehicleId)") == {
            "vehicleId", "locationId",
        }, (
            "'attribute_exists(vehicleId)' must keep vehicleId but drop the function name"
        )

        # Case 3: attribute_not_exists(vin) — function excluded, argument vin kept
        assert _attrs_for("attribute_not_exists(vin) AND locationId = :from") == {
            "vehicleId", "vin", "locationId",
        }, (
            "'attribute_not_exists(vin)' must keep vin (the argument) but not the function"
        )

        # Case 4: size (tags) — size is a function followed by whitespace+paren, excluded
        assert _attrs_for("size (tags) > :n") == {
            "vehicleId", "locationId", "tags",
        }, (
            "'size (tags) > :n' must keep tags but not size (size is a DynamoDB function)"
        )



# 9.2 (spec G9-D4): AdpFleetOpsHistoryGlueRead
# ---------------------------------------------------------------------------

_FR_OPS_HISTORY_DB = f"adp_{_STAGE}_fleet_ops_history"


class TestFleetOpsHistoryGlueRead:
    """AdpFleetOpsHistoryGlueRead: catalog + fleet_ops_history DB + trips table only.

    Spec 9.2 G9-D4: depot_utilization_daily reads fleet_ops.trips (a view), which
    UNION ALLs fleet_ops_history.trips.  Athena resolves views as the caller, so
    the FI role needs Glue metadata on fleet_ops_history.trips.
    fleet_ops_history is absent from governance_stack._CMS_SHARE_DATABASES, so a
    named-table grant is required.

    Mutations this class must catch:
    - Remove the statement entirely              → test_sid_exists fails
    - Widen to table/*                          → test_no_table_wildcard fails
    - Add safety_events beside trips            → test_only_trips_table_is_granted fails
    - Use database/* instead of named tables    → test_no_database_wildcard fails
    - Wrong database (e.g. fleet_ops)           → test_database_is_fleet_ops_history fails
    """

    def test_sid_exists(self, ui_template) -> None:
        """The statement must be present; its absence silently denies the depot query."""
        _rebalance_statement(ui_template, "AdpFleetOpsHistoryGlueRead")  # asserts exactly one

    def test_actions_are_exactly_glue_read_actions(self, ui_template) -> None:
        st = _rebalance_statement(ui_template, "AdpFleetOpsHistoryGlueRead")
        assert _as_set(st["Action"]) == {
            "glue:GetDatabase", "glue:GetTable", "glue:GetTables", "glue:GetPartitions",
        }

    def test_glue_resources_include_catalog(self, ui_template) -> None:
        st = _rebalance_statement(ui_template, "AdpFleetOpsHistoryGlueRead")
        assert f"arn:aws:glue:{_ADP_REGION}:{_ACCOUNT}:catalog" in _as_set(st["Resource"])

    def test_database_is_fleet_ops_history(self, ui_template) -> None:
        st = _rebalance_statement(ui_template, "AdpFleetOpsHistoryGlueRead")
        expected_db = f"arn:aws:glue:{_ADP_REGION}:{_ACCOUNT}:database/{_FR_OPS_HISTORY_DB}"
        assert expected_db in _as_set(st["Resource"]), (
            f"AdpFleetOpsHistoryGlueRead must grant {_FR_OPS_HISTORY_DB}, "
            f"resources = {sorted(_as_set(st['Resource']))}"
        )

    def test_only_trips_table_is_granted(self, ui_template) -> None:
        """Exact-set check: only the catalog + DB + trips table, nothing wider."""
        st = _rebalance_statement(ui_template, "AdpFleetOpsHistoryGlueRead")
        resources = _as_set(st["Resource"])
        arn = f"arn:aws:glue:{_ADP_REGION}:{_ACCOUNT}"
        expected = frozenset({
            f"{arn}:catalog",
            f"{arn}:database/{_FR_OPS_HISTORY_DB}",
            f"{arn}:table/{_FR_OPS_HISTORY_DB}/trips",
        })
        assert resources == expected, (
            f"AdpFleetOpsHistoryGlueRead must be exactly catalog + database + trips.\n"
            f"  extra   = {sorted(resources - expected)}\n"
            f"  missing = {sorted(expected - resources)}"
        )

    def test_no_database_wildcard(self, ui_template) -> None:
        st = _rebalance_statement(ui_template, "AdpFleetOpsHistoryGlueRead")
        for r in _as_set(st["Resource"]):
            assert not r.endswith(":database/*"), f"database wildcard: {r}"

    def test_no_table_wildcard(self, ui_template) -> None:
        st = _rebalance_statement(ui_template, "AdpFleetOpsHistoryGlueRead")
        for r in _as_set(st["Resource"]):
            assert not r.endswith(":table/*"), f"table wildcard: {r}"
            assert not r.endswith(f"/{_FR_OPS_HISTORY_DB}/*"), f"db-scoped wildcard: {r}"

    def test_safety_events_table_not_granted(self, ui_template) -> None:
        """safety_events is in fleet_ops_history but not needed by depot_utilization_daily."""
        st = _rebalance_statement(ui_template, "AdpFleetOpsHistoryGlueRead")
        resources = _as_set(st["Resource"])
        assert f"arn:aws:glue:{_ADP_REGION}:{_ACCOUNT}:table/{_FR_OPS_HISTORY_DB}/safety_events" \
               not in resources, (
            "safety_events must not be in AdpFleetOpsHistoryGlueRead; "
            "only trips is needed by depot_utilization_daily"
        )


# ---------------------------------------------------------------------------
# 9.2 (spec G9-D4): depot_utilization_daily view bases — complete coverage
# ---------------------------------------------------------------------------


class TestDepotUtilizationDailyBasesCovered:
    """All bases of depot_utilization_daily that need new IAM grants are covered.

    The bases already granted before 9.2 (cms_ingest.trips, vehicles, etc.) are
    checked by the broader grant tests.  This class pins the two new grants 9.2 adds:
    1. depot_utilization_daily itself in AdpFleetRebalanceGlueRead.
    2. fleet_ops_history.trips in AdpFleetOpsHistoryGlueRead.
    3. curated/fleet_ops_history/trips/ in AdpFleetRebalanceS3Read.

    Mutations:
    - Remove depot_utilization_daily from FR Glue set  → test_depot_view_in_fr_glue fails
    - Remove fleet_ops_history.trips from OpsHist Glue → test_ops_history_trips_in_glue fails
    - Remove curated/fleet_ops_history/trips/ prefix   → test_ops_history_trips_s3_covered fails
    """

    def test_depot_view_in_fr_glue(self, ui_template) -> None:
        """depot_utilization_daily must be in AdpFleetRebalanceGlueRead."""
        st = _rebalance_statement(ui_template, "AdpFleetRebalanceGlueRead")
        arn = f"arn:aws:glue:{_ADP_REGION}:{_ACCOUNT}:table/{_FR_DB}/depot_utilization_daily"
        assert arn in _as_set(st["Resource"]), (
            "depot_utilization_daily is missing from AdpFleetRebalanceGlueRead; "
            "Athena cannot resolve the view without its Glue entry"
        )

    def test_ops_history_trips_in_glue(self, ui_template) -> None:
        """fleet_ops_history.trips must be in AdpFleetOpsHistoryGlueRead."""
        st = _rebalance_statement(ui_template, "AdpFleetOpsHistoryGlueRead")
        arn = f"arn:aws:glue:{_ADP_REGION}:{_ACCOUNT}:table/{_FR_OPS_HISTORY_DB}/trips"
        assert arn in _as_set(st["Resource"]), (
            "fleet_ops_history.trips is missing from AdpFleetOpsHistoryGlueRead; "
            "Athena resolves fleet_ops.trips as the caller and needs Glue metadata "
            "on the generated-history UNION ALL side"
        )

    def test_ops_history_trips_s3_covered(self, ui_template) -> None:
        """curated/fleet_ops_history/trips/ must be in AdpFleetRebalanceS3Read.

        fleet_ops_history.trips is NOT in ADP_PRODUCTS so AdpLakeS3Read does not
        cover it.  The FI role needs s3:GetObject on this prefix to read the
        Iceberg data files when Athena resolves the view.
        """
        st = _rebalance_statement(ui_template, "AdpFleetRebalanceS3Read")
        expected = f"arn:aws:s3:::{_ADP_LAKE_BUCKET}/curated/fleet_ops_history/trips/*"
        assert expected in _as_set(st["Resource"]), (
            f"curated/fleet_ops_history/trips/* is missing from AdpFleetRebalanceS3Read;\n"
            f"  expected: {expected}\n"
            f"  got:      {sorted(_as_set(st['Resource']))}"
        )

    def test_ops_history_trips_in_s3_list_condition(self, ui_template) -> None:
        """The ListBucket condition must include curated/fleet_ops_history/trips/."""
        st = _rebalance_statement(ui_template, "AdpFleetRebalanceS3List")
        prefixes = set(st.get("Condition", {}).get("StringLike", {}).get("s3:prefix", []))
        bare = "curated/fleet_ops_history/trips"
        wildcard = "curated/fleet_ops_history/trips/*"
        assert bare in prefixes or wildcard in prefixes, (
            f"s3:prefix condition must include {bare!r} or {wildcard!r}; "
            f"got {sorted(prefixes)}"
        )

    def test_restricted_still_never_in_s3_read(self, ui_template) -> None:
        """G9-D4 must not widen the restricted/ exclusion guard."""
        st = _rebalance_statement(ui_template, "AdpFleetRebalanceS3Read")
        for r in _as_set(st["Resource"]):
            assert "restricted/" not in r, (
                f"restricted/ must never appear in AdpFleetRebalanceS3Read: {r}"
            )


# ---------------------------------------------------------------------------
# 7. depot_utilization_daily (task 9.2): every table its query touches has Glue IAM
# ---------------------------------------------------------------------------

# Athena resolves a view with the caller's permissions, so the FI role needs Glue
# metadata on the view and on every table and view it reads, all the way down.
# Closure of ADP platform-foundation/source/data-products/fleet_bookings/views/
# depot_utilization_daily.sql (ADP branch wip/fi-rebal-e-92-adp), through
# fleet_ops/trips.sql and cms_ingest/vin_cms_fleet_view.sql. Named literally: a
# test that derived this list from the code it checks could not catch a dropped base.
_DEPOT_VIEW_GLUE_CLOSURE = (
    ("fleet_rebalance", "depot_utilization_daily"),
    ("fleet_ops", "trips"),
    ("fleet_ops_history", "trips"),
    ("cms_ingest", "vehicles"),
    ("cms_ingest", "fleet_locations"),
    ("cms_ingest", "vehicle_groundings"),
    ("cms_ingest", "trips"),
    ("cms_ingest", "record_coverage"),
    ("cms_ingest", "vin_cms_fleet"),
    ("cms_ingest", "fleets"),
    ("cms_ingest", "fleet_enrollment"),
    ("service_records", "service_records"),
    ("dimensions", "vins"),
)


def _fi_role_glue_resources(template: dict) -> set[str]:
    """Every Glue resource any Allow statement of any policy attached to the FI role names."""
    role_ids = [
        k for k, v in template["Resources"].items()
        if v["Type"] == "AWS::IAM::Role" and k.startswith("FleetIntelligenceRole")
    ]
    assert len(role_ids) == 1, role_ids
    rid = role_ids[0]
    out: set[str] = set()
    for k, v in template["Resources"].items():
        if v["Type"] not in ("AWS::IAM::Policy", "AWS::IAM::ManagedPolicy"):
            continue
        props = v.get("Properties", {})
        if rid not in json.dumps(props.get("Roles", [])):
            continue
        for st in props.get("PolicyDocument", {}).get("Statement", []):
            if st.get("Effect") != "Allow":
                continue
            actions = _as_set(st.get("Action", []))
            if not ({"glue:GetTable", "glue:GetTables"} & actions):
                continue
            out |= {r for r in _as_set(st.get("Resource", [])) if r.startswith("arn:aws:glue:")}
    return out


class TestDepotUtilizationDailyGlueClosure:
    """Every table and view depot_utilization_daily's query reads has Glue IAM on this role.

    Mutation: drop vehicle_groundings (or any base) from the grants → this test fails
    naming it. The existing per-statement tests pin only what each statement holds.
    """

    def test_every_table_of_the_view_closure_is_glue_granted(self, ui_template) -> None:
        glue = _fi_role_glue_resources(ui_template)
        arn = f"arn:aws:glue:{_ADP_REGION}:{_ACCOUNT}"
        missing = []
        for db, table in _DEPOT_VIEW_GLUE_CLOSURE:
            full_db = f"adp_{_STAGE}_{db}"
            if f"{arn}:database/{full_db}" not in glue:
                missing.append(f"{full_db} (database)")
            if not ({f"{arn}:table/{full_db}/{table}", f"{arn}:table/{full_db}/*"} & glue):
                missing.append(f"{full_db}.{table}")
        assert not missing, f"Glue IAM missing for the depot view's closure: {missing}"

    def test_no_cms_ingest_or_history_wildcard(self, ui_template) -> None:
        """The closure is granted by name: no table/* on cms_ingest or fleet_ops_history."""
        glue = _fi_role_glue_resources(ui_template)
        arn = f"arn:aws:glue:{_ADP_REGION}:{_ACCOUNT}"
        for db in ("cms_ingest", "fleet_ops_history"):
            assert f"{arn}:table/adp_{_STAGE}_{db}/*" not in glue, db
