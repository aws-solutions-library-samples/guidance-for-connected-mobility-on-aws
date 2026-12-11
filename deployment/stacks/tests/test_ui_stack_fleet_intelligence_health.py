# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Synth guards for Fleet Intelligence fleet-health surface (stage D).

Spec: 2026-10-05-fi-fleet-health-stage-d § G7-D4/D5/D6/D7 (task 7.3).

Run from deployment/:
    .venv/bin/python -m pytest stacks/tests/test_ui_stack_fi_fleet_health.py -v
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_STACKS = _HERE.parent
_DEPLOYMENT = _STACKS.parent
for _d in (str(_DEPLOYMENT), str(_STACKS)):
    if _d not in sys.path:
        sys.path.insert(0, _d)

import pytest

_STAGE = "staging"
_ACCOUNT = "123456789012"
_PRIMARY_REGION = "us-west-2"
_ADP_REGION = "us-east-1"
_UI_STACK = f"cms-{_STAGE}-ui"
_STORAGE = f"cms-{_STAGE}-storage"
_NAMESPACE = "CMS/FleetIntelligence"
_TOPIC_NAME = f"{_UI_STACK}-security-operators"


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


def _of_type(template: dict, cfn_type: str) -> dict:
    return {k: v for k, v in template["Resources"].items() if v["Type"] == cfn_type}


def _resolve(node):
    """Collapse CDK Fn::Join/Ref ARN nodes to plain strings where possible."""
    if isinstance(node, dict):
        if "Fn::Join" in node:
            sep, parts = node["Fn::Join"]
            return sep.join(_resolve(p) for p in parts)
        if "Ref" in node:
            known = {"AWS::Partition": "aws", "AWS::AccountId": _ACCOUNT,
                     "AWS::Region": _PRIMARY_REGION, "AWS::URLSuffix": "amazonaws.com"}
            return known.get(node["Ref"], f"{{Ref:{node['Ref']}}}")
        if "Fn::Select" in node:
            idx, arr = node["Fn::Select"]
            return _resolve(arr[idx])
        if "Fn::Split" in node:
            sep, val = node["Fn::Split"]
            return _resolve(val).split(sep)
        return {k: _resolve(v) for k, v in node.items()}
    if isinstance(node, list):
        return [_resolve(p) for p in node]
    return node


def _as_set(node) -> set:
    resolved = _resolve(node)
    if isinstance(resolved, str):
        return {resolved}
    return set(resolved)


def _fi_policy_document(template: dict) -> dict:
    """Merge FleetIntelligenceRole inline policy + all OverflowPolicy statements."""
    role_ids = [
        k for k, v in template["Resources"].items()
        if v["Type"] == "AWS::IAM::Role" and k.startswith("FleetIntelligenceRole")
    ]
    assert len(role_ids) == 1, f"expected one FleetIntelligenceRole, got {role_ids}"
    docs = [
        v["Properties"]["PolicyDocument"]
        for v in template["Resources"].values()
        if v["Type"] == "AWS::IAM::Policy"
        and any(rid in json.dumps(v["Properties"].get("Roles", [])) for rid in role_ids)
    ]
    assert len(docs) == 1
    overflow = [
        v["Properties"]["PolicyDocument"]
        for k, v in template["Resources"].items()
        if v["Type"] == "AWS::IAM::ManagedPolicy"
        and (k.startswith("FleetIntelligenceRoleOverflowPolicy")
             or any(rid in json.dumps(v["Properties"].get("Roles", [])) for rid in role_ids))
    ]
    return {**docs[0], "Statement": docs[0]["Statement"] + [s for d in overflow for s in d["Statement"]]}


def _sid(template: dict, sid: str) -> dict:
    doc = _fi_policy_document(template)
    matches = [s for s in doc["Statement"] if s.get("Sid") == sid]
    assert len(matches) == 1, (
        f"expected one statement Sid={sid!r}, found {len(matches)}; "
        f"sids: {sorted(s.get('Sid') for s in doc['Statement'])}"
    )
    return matches[0]



# ---------------------------------------------------------------------------
# DynamoDB IAM tests
# ---------------------------------------------------------------------------

_PM_PLANS_TABLE = f"{_STORAGE}-pm-plans"
_AVX_FINDINGS_TABLE = f"vsa-{_STAGE}-avx-findings"


def test_fi_pm_plans_table_access_exact_actions(ui_template) -> None:
    """Exactly {GetItem, Query, PutItem, UpdateItem} — no Scan, no Delete.

    Mutation: add Scan → action set check fails.
    """
    st = _sid(ui_template, "FiPmPlansTableAccess")
    assert _as_set(st["Action"]) == {
        "dynamodb:GetItem", "dynamodb:Query",
        "dynamodb:PutItem", "dynamodb:UpdateItem",
    }, f"FiPmPlansTableAccess actions: {sorted(_as_set(st['Action']))}"


def test_fi_pm_plans_table_access_exact_resource(ui_template) -> None:
    """Exactly the pm-plans table ARN, no index suffix.

    Mutation: add /index/* → resource check fails.
    """
    st = _sid(ui_template, "FiPmPlansTableAccess")
    resources = _as_set(st["Resource"])
    expected = (
        f"arn:aws:dynamodb:{_PRIMARY_REGION}:{_ACCOUNT}:table/{_PM_PLANS_TABLE}"
    )
    assert resources == {expected}, (
        f"FiPmPlansTableAccess resources: {sorted(resources)}"
    )


def test_avx_findings_by_fleet_query_exact_actions(ui_template) -> None:
    """Exactly Query on the by_fleet index — no GetItem, no Scan."""
    st = _sid(ui_template, "AvxFindingsByFleetQuery")
    assert _as_set(st["Action"]) == {"dynamodb:Query"}, (
        f"AvxFindingsByFleetQuery actions: {sorted(_as_set(st['Action']))}"
    )


def test_avx_findings_by_fleet_query_exact_resource(ui_template) -> None:
    """Exactly …/table/vsa-staging-avx-findings/index/by_fleet.

    Mutation: grant base table instead → resource check fails.
    """
    st = _sid(ui_template, "AvxFindingsByFleetQuery")
    resources = _as_set(st["Resource"])
    expected = (
        f"arn:aws:dynamodb:{_PRIMARY_REGION}:{_ACCOUNT}:table"
        f"/{_AVX_FINDINGS_TABLE}/index/by_fleet"
    )
    assert resources == {expected}, (
        f"AvxFindingsByFleetQuery resources: {sorted(resources)}"
    )


def _resource_patterns(r) -> list[str]:
    """IAM resource patterns of one statement resource: a string as is, an ``Fn::Join`` with each
    intrinsic part as ``*``. ``Fn::GetAtt`` names this stack's own resources (never the AVX table,
    which is cross-stack and named), so it yields nothing."""
    if isinstance(r, str):
        return [r]
    if isinstance(r, dict) and "Fn::Join" in r:
        sep, parts = r["Fn::Join"]
        return [sep.join(p if isinstance(p, str) else "*" for p in parts)]
    return []


def test_no_fi_statement_reaches_the_base_avx_findings_table(ui_template) -> None:
    """G7F1.5 (review cycle 1 area B C1): no Allow statement on the FI role, with or without a
    Sid, can reach the base AVX findings table or another of its indexes, under IAM's ``*``/``?``
    matching. Only ``index/by_fleet`` and ``index/by_finding_key`` are allowed (G7-D1 + G8-D2).
    An exact-string check missed ``table/vsa-staging-avx-findings*``, which matches the base table
    and every index."""
    import fnmatch  # noqa: PLC0415

    prefix = f"arn:aws:dynamodb:{_PRIMARY_REGION}:{_ACCOUNT}:table/{_AVX_FINDINGS_TABLE}"
    # Structural (review cycle 3 W1): any resource that names or could match the findings table
    # (the base table, a stream, or any index, by literal prefix or by IAM wildcard) must be one of
    # the two allowed index ARNs. Probes stand in for indexes AVX has or may add.
    allowed = {f"{prefix}/index/by_fleet", f"{prefix}/index/by_finding_key"}
    probes = [prefix, f"{prefix}/index/by_fleet", f"{prefix}/index/by_owner",
              f"{prefix}/index/by_agent_computed_at", f"{prefix}/index/by_fx_future",
              f"{prefix}/index/by_vin",
              f"{prefix}/stream/2026-01-01T00:00:00.000"]
    doc = _fi_policy_document(ui_template)
    checked = 0
    for st in doc["Statement"]:
        if st.get("Effect") != "Allow":
            continue
        actions = _as_set(st.get("Action", []))
        if not any(isinstance(a, str) and (a.startswith("dynamodb:") or a in ("*", "dynamodb:*")) for a in actions):
            continue
        for r in _as_set(st.get("Resource", [])):
            for pat in _resource_patterns(r):
                checked += 1
                about_findings = pat.startswith(prefix) or any(fnmatch.fnmatchcase(p, pat) for p in probes)
                assert not about_findings or pat in allowed, (
                    f"Sid={st.get('Sid')!r} resource {pat!r} reaches the AVX findings table "
                    f"beyond {sorted(allowed)!r}; only by_fleet and by_finding_key may be granted"
                )
    assert checked > 0, "no DynamoDB statement resources were checked; the guard would pass vacuously"


def test_adp_fleet_health_read_statements_have_exact_actions(ui_template) -> None:
    """G7F1.5 (B-C2): the stage D ADP read statements carry exactly the actions the refresh uses."""
    assert _as_set(_sid(ui_template, "AdpFleetHealthS3Read")["Action"]) == {"s3:GetObject"}
    assert _as_set(_sid(ui_template, "AdpFleetHealthS3List")["Action"]) == {"s3:ListBucket"}
    assert _as_set(_sid(ui_template, "AdpFleetHealthGlueRead")["Action"]) == {
        "glue:GetDatabase", "glue:GetTable", "glue:GetTables", "glue:GetPartitions",
    }


def test_no_fi_statement_names_pm_schedules(ui_template) -> None:
    """No FI statement references pm-schedules (replaced by pm-plans in § D5)."""
    doc = _fi_policy_document(ui_template)
    for st in doc["Statement"]:
        for r in _as_set(st.get("Resource", [])):
            assert "pm-schedules" not in str(r), (
                f"Sid={st.get('Sid')!r} still references pm-schedules: {r!r}"
            )



# ---------------------------------------------------------------------------
# Glue + S3 IAM tests (AdpFleetHealthGlueRead / S3Read / no restricted/)
# ---------------------------------------------------------------------------

_FH_DB = f"adp_{_STAGE}_fleet_health"
_CI_DB = f"adp_{_STAGE}_cms_ingest"
_CI_TABLES = frozenset({
    "vin_cms_fleet", "vehicles", "fleets", "fleet_enrollment",
    "pm_plans", "pm_operator_completions",
})
_ADP_LAKE = f"adp-{_STAGE}-foundation-lake-{_ACCOUNT}-{_ADP_REGION}"
_FH_S3_PREFIXES = frozenset({
    "curated/fleet_fault_events/",
    "config/fleet_health/",
    "curated/cms-ingest/vehicles/",
    "curated/cms-ingest/fleets/",
    "curated/cms-ingest/fleet_enrollment/",
    "curated/cms-ingest/pm_plans/",
})


def test_adp_fleet_health_glue_fleet_health_db_wildcard(ui_template) -> None:
    """fleet_health Glue grant uses table/<db>/* — all tables in that DB.

    Mutation: replace with named tables → wildcard check fails.
    """
    st = _sid(ui_template, "AdpFleetHealthGlueRead")
    resources = _as_set(st["Resource"])
    wildcard = f"arn:aws:glue:{_ADP_REGION}:{_ACCOUNT}:table/{_FH_DB}/*"
    assert wildcard in resources, (
        f"fleet_health wildcard {wildcard!r} not in AdpFleetHealthGlueRead; "
        f"resources: {sorted(resources)}"
    )


def test_adp_fleet_health_glue_cms_ingest_exact_tables(ui_template) -> None:
    """cms_ingest uses exactly the six named tables — no wildcard table/cms_ingest/*.

    Mutation: replace with table/<db>/* → wildcard-absent check fails.
    Mutation: drop pm_plans → exact-set check fails.
    """
    st = _sid(ui_template, "AdpFleetHealthGlueRead")
    resources = _as_set(st["Resource"])
    ci_table_prefix = f"arn:aws:glue:{_ADP_REGION}:{_ACCOUNT}:table/{_CI_DB}/"
    found = {r.removeprefix(ci_table_prefix) for r in resources if r.startswith(ci_table_prefix)}
    assert found == _CI_TABLES, f"cms_ingest Glue tables: {sorted(found)!r}"


def test_adp_fleet_health_glue_cms_ingest_no_wildcard(ui_template) -> None:
    """No wildcard table/adp_staging_cms_ingest/* in AdpFleetHealthGlueRead.

    Such a wildcard would reach vehicle_state (location PII) and the raw
    Firehose staging records.
    """
    st = _sid(ui_template, "AdpFleetHealthGlueRead")
    wildcard = f"arn:aws:glue:{_ADP_REGION}:{_ACCOUNT}:table/{_CI_DB}/*"
    assert wildcard not in _as_set(st["Resource"]), (
        f"AdpFleetHealthGlueRead contains cms_ingest wildcard {wildcard!r}; "
        "only the six named tables must be granted"
    )


def test_adp_fleet_health_glue_absent_dangerous_tables(ui_template) -> None:
    """vehicle_state and _firehose_staging_records must not appear anywhere in AdpFleetHealthGlueRead."""
    st = _sid(ui_template, "AdpFleetHealthGlueRead")
    for r in _as_set(st["Resource"]):
        assert "vehicle_state" not in str(r), f"vehicle_state in AdpFleetHealthGlueRead: {r!r}"
        assert "_firehose_staging_records" not in str(r), (
            f"_firehose_staging_records in AdpFleetHealthGlueRead: {r!r}"
        )


def test_adp_fleet_health_s3_read_exact_prefixes(ui_template) -> None:
    """S3 GetObject on exactly the six fleet-health prefixes.

    Mutation: add an extra prefix → exact-set check fails.
    """
    st = _sid(ui_template, "AdpFleetHealthS3Read")
    lake_prefix = f"arn:aws:s3:::{_ADP_LAKE}/"
    found = frozenset(
        r.removeprefix(lake_prefix).rstrip("*")
        for r in _as_set(st["Resource"])
        if r.startswith(lake_prefix)
    )
    assert found == _FH_S3_PREFIXES, (
        f"AdpFleetHealthS3Read prefixes: {sorted(found)!r}"
    )


def test_adp_fleet_health_s3_list_prefix_condition_exact(ui_template) -> None:
    """AdpFleetHealthS3List s3:prefix condition is exactly {p.rstrip('/'), p+'*'}
    for every fleet-health S3 prefix — no more, no less.

    Mutation b9: drops every prefix* (bare folder name only) → found set != expected.
    Mutation b10: adds restricted/fleet_fault_events/* → found set != expected.
    """
    st = _sid(ui_template, "AdpFleetHealthS3List")
    cond = st.get("Condition", {})
    prefixes = set(cond.get("StringLike", {}).get("s3:prefix", []))
    assert prefixes, "AdpFleetHealthS3List has no s3:prefix condition"
    expected = frozenset(
        p
        for prefix in _FH_S3_PREFIXES
        for p in (prefix.rstrip("/"), f"{prefix}*")
    )
    assert prefixes == expected, (
        f"AdpFleetHealthS3List s3:prefix condition mismatch:\n"
        f"  expected: {sorted(expected)}\n"
        f"  found:    {sorted(prefixes)}"
    )


def test_no_fi_statement_resource_contains_restricted_path(ui_template) -> None:
    """No FI statement resource OR Condition value may contain 'restricted/' —
    the planted answer keys.

    Mutation b1: adds restricted/engineering* to AdpEngineeringS3List Condition
    → Condition-value check fails even though Resource is clean.
    """
    def _can_reach(pattern: str, prefix: str = "restricted/") -> bool:
        """True when the IAM StringLike pattern matches SOME string that starts with `prefix`
        (cycle 3 b-W1: a probe list missed `*/engineering/*` and `?estricted/engineering/*`).
        `*` matches any run of characters, `?` one character; once the prefix is consumed, any
        remaining pattern can match some suffix."""
        seen = set()
        stack = [(0, 0)]
        while stack:
            i, j = stack.pop()
            if j == len(prefix):
                return True
            if (i, j) in seen or i == len(pattern):
                continue
            seen.add((i, j))
            c = pattern[i]
            if c == "*":
                stack.append((i + 1, j))
                stack.append((i, j + 1))
            elif c == "?" or c == prefix[j]:
                stack.append((i + 1, j + 1))
        return False

    for _ok in ("curated/engineering/*", "config/fleet_health/*", "curated/fleet_fault_events"):
        assert not _can_reach(_ok), _ok
    for _bad in ("*", "*/engineering/*", "?estricted/engineering/*", "r*", "restricted/x/answer_key/x"):
        assert _can_reach(_bad), _bad

    doc = _fi_policy_document(ui_template)
    for st in doc["Statement"]:
        if st.get("Effect") != "Allow":
            continue
        for r in _as_set(st.get("Resource", [])):
            assert "restricted/" not in str(r), (
                f"Sid={st.get('Sid')!r} resource contains 'restricted/': {r!r}"
            )
        for cond_op, cond_map in st.get("Condition", {}).items():
            for cond_key, cond_values in cond_map.items():
                values = [cond_values] if isinstance(cond_values, str) else cond_values
                for val in values:
                    assert "restricted" not in str(val) and not _can_reach(str(val)), (
                        f"Sid={st.get('Sid')!r} Condition {cond_key}={val!r} "
                        f"can access restricted/ path (contains 'restricted' or can match a key under restricted/)"
                    )



# ---------------------------------------------------------------------------
# Lambda env vars + EventBridge rule
# ---------------------------------------------------------------------------

def _fi_fn_env(template: dict) -> dict:
    fns = [
        v for k, v in _of_type(template, "AWS::Lambda::Function").items()
        if k.startswith("FleetIntelligenceFunction")
    ]
    assert len(fns) == 1
    return fns[0]["Properties"]["Environment"]["Variables"]


def test_fi_env_pm_plans_table_name(ui_template) -> None:
    """PM_PLANS_TABLE_NAME = cms-staging-storage-pm-plans.

    Mutation: change to any other value → equality fails.
    """
    env = _fi_fn_env(ui_template)
    assert env.get("PM_PLANS_TABLE_NAME") == _PM_PLANS_TABLE, (
        f"PM_PLANS_TABLE_NAME={env.get('PM_PLANS_TABLE_NAME')!r}; expected {_PM_PLANS_TABLE!r}"
    )


def test_fi_env_avx_findings_table_name(ui_template) -> None:
    """AVX_FINDINGS_TABLE_NAME = vsa-staging-avx-findings."""
    env = _fi_fn_env(ui_template)
    assert env.get("AVX_FINDINGS_TABLE_NAME") == _AVX_FINDINGS_TABLE, (
        f"AVX_FINDINGS_TABLE_NAME={env.get('AVX_FINDINGS_TABLE_NAME')!r}; "
        f"expected {_AVX_FINDINGS_TABLE!r}"
    )


def _health_rule(template: dict) -> dict:
    rules = {
        k: v for k, v in _of_type(template, "AWS::Events::Rule").items()
        if k.startswith("FleetHealthCacheRefreshRule")
    }
    assert len(rules) == 1, (
        f"expected exactly one FleetHealthCacheRefreshRule, got {sorted(rules)}"
    )
    return next(iter(rules.values()))["Properties"]


def test_health_rule_schedule_expression(ui_template) -> None:
    """cron(47 * * * ? *) — minute 47 of every hour.

    Mutation: change minute → equality fails.
    """
    props = _health_rule(ui_template)
    assert props.get("ScheduleExpression") == "cron(47 * * * ? *)", (
        f"ScheduleExpression={props.get('ScheduleExpression')!r}"
    )


def test_health_rule_input_matches_index_constant(ui_template) -> None:
    """Target input == {{'fleetIntelligenceTask': 'refresh-health-cache'}}.

    Cross-boundary pin: read _REFRESH_HEALTH_TASK from index.py so a rename
    on one side alone fails this test.
    """
    import ast as _ast  # noqa: PLC0415

    src = (_DEPLOYMENT.parent / "services" / "fleet_intelligence" / "index.py").read_text()
    consts = {
        n.targets[0].id: n.value.value
        for n in _ast.parse(src).body
        if isinstance(n, _ast.Assign) and len(n.targets) == 1
        and isinstance(n.targets[0], _ast.Name)
        and isinstance(n.value, _ast.Constant)
    }
    task_value = consts.get("_REFRESH_HEALTH_TASK")
    assert task_value is not None, "_REFRESH_HEALTH_TASK not found in index.py"

    targets = _health_rule(ui_template).get("Targets", [])
    assert targets, "FleetHealthCacheRefreshRule has no targets"
    for tgt in targets:
        raw_input = tgt.get("Input")
        if raw_input is not None:
            parsed = json.loads(raw_input)
            assert parsed.get("fleetIntelligenceTask") == task_value, (
                f"fleetIntelligenceTask={parsed.get('fleetIntelligenceTask')!r}; "
                f"expected {task_value!r} (index._REFRESH_HEALTH_TASK)"
            )


def test_health_rule_max_retry_attempts_zero(ui_template) -> None:
    """MaximumRetryAttempts=0 — a failed refresh is not retried."""
    targets = _health_rule(ui_template).get("Targets", [])
    assert targets, "FleetHealthCacheRefreshRule has no targets"
    for tgt in targets:
        retry = tgt.get("RetryPolicy", {}).get("MaximumRetryAttempts")
        assert retry == 0, f"MaximumRetryAttempts={retry!r}; expected 0"



# ---------------------------------------------------------------------------
# Health refresh alarms
# ---------------------------------------------------------------------------

_FAILING_ALARM = f"{_UI_STACK}-fi-health-refresh-failing"
_STALE_ALARM = f"{_UI_STACK}-fi-health-views-stale"
_HEALTH_PERIOD_S = 10800  # 3 hours


def _alarm_by_name(template: dict, name: str) -> dict:
    for v in _of_type(template, "AWS::CloudWatch::Alarm").values():
        if v["Properties"].get("AlarmName") == name:
            return v["Properties"]
    alarms = [
        v["Properties"].get("AlarmName")
        for v in _of_type(template, "AWS::CloudWatch::Alarm").values()
    ]
    assert False, f"Alarm {name!r} not found; present: {sorted(str(a) for a in alarms if a)}"


def _operator_topic_id(template: dict) -> str:
    topics = [
        k for k, v in _of_type(template, "AWS::SNS::Topic").items()
        if v["Properties"].get("TopicName") == _TOPIC_NAME
    ]
    assert len(topics) == 1, f"expected one {_TOPIC_NAME} topic, got {topics}"
    return topics[0]


def test_health_failing_alarm_metric(ui_template) -> None:
    """HealthRefreshFailed, Sum, 10800 s, namespace CMS/FleetIntelligence, Stage=staging."""
    props = _alarm_by_name(ui_template, _FAILING_ALARM)
    assert props["Namespace"] == _NAMESPACE
    assert props["MetricName"] == "HealthRefreshFailed"
    assert props.get("Statistic") == "Sum"
    assert props["Period"] == _HEALTH_PERIOD_S
    assert props["Dimensions"] == [{"Name": "Stage", "Value": _STAGE}]


def test_health_failing_alarm_evaluation(ui_template) -> None:
    """threshold=2, GreaterThanOrEqualToThreshold, notBreaching."""
    props = _alarm_by_name(ui_template, _FAILING_ALARM)
    assert props["Threshold"] == 2
    assert props["ComparisonOperator"] == "GreaterThanOrEqualToThreshold"
    assert props["TreatMissingData"] == "notBreaching"
    assert props["EvaluationPeriods"] == 1


def test_health_stale_alarm_math_expression(ui_template) -> None:
    """Expression exactly FILL(m, 0), period 10800, threshold=1, LessThanThreshold, breaching."""
    props = _alarm_by_name(ui_template, _STALE_ALARM)
    metrics = props.get("Metrics", [])
    assert metrics, f"{_STALE_ALARM} has no Metrics block (expected MathExpression)"
    exprs = [m for m in metrics if "Expression" in m]
    assert exprs, f"no expression entry in Metrics: {metrics}"
    assert exprs[0]["Expression"] == "FILL(m, 0)", (
        f"expression is {exprs[0]['Expression']!r}; expected 'FILL(m, 0)'"
    )
    # For MathExpression alarms the period lives in MetricStat.Period of the
    # source metric entry, not on the outer alarm props or the expression entry.
    src_period = next(
        (m["MetricStat"]["Period"] for m in metrics if "MetricStat" in m), None
    )
    assert src_period == _HEALTH_PERIOD_S, (
        f"stale alarm source metric period={src_period!r}; expected {_HEALTH_PERIOD_S}; "
        f"Metrics={metrics}"
    )
    assert props["Threshold"] == 1
    assert props["ComparisonOperator"] == "LessThanThreshold"
    assert props["TreatMissingData"] == "breaching"


def test_health_stale_alarm_metric_names_match_index(ui_template) -> None:
    """m in FILL(m,0) is HealthRefreshSucceeded — cross-pinned to index._METRIC_HEALTH_*."""
    import ast as _ast  # noqa: PLC0415

    src = (_DEPLOYMENT.parent / "services" / "fleet_intelligence" / "index.py").read_text()
    consts = {
        n.targets[0].id: n.value.value
        for n in _ast.parse(src).body
        if isinstance(n, _ast.Assign) and len(n.targets) == 1
        and isinstance(n.targets[0], _ast.Name)
        and isinstance(n.value, _ast.Constant)
    }
    assert consts.get("_METRICS_NAMESPACE") == _NAMESPACE
    succeeded = consts.get("_METRIC_HEALTH_SUCCEEDED")
    failed = consts.get("_METRIC_HEALTH_FAILED")
    assert succeeded == "HealthRefreshSucceeded", f"index._METRIC_HEALTH_SUCCEEDED={succeeded!r}"
    assert failed == "HealthRefreshFailed", f"index._METRIC_HEALTH_FAILED={failed!r}"
    # stale alarm's m metric uses succeeded
    props = _alarm_by_name(ui_template, _STALE_ALARM)
    src_metrics = [m for m in props.get("Metrics", []) if "MetricStat" in m]
    assert src_metrics, "no MetricStat in stale alarm Metrics"
    mn = src_metrics[0]["MetricStat"]["Metric"]["MetricName"]
    assert mn == succeeded, f"stale alarm m={mn!r}; expected {succeeded!r}"


def test_health_alarms_have_alarm_and_ok_actions(ui_template) -> None:
    """Both alarms notify (and clear via) the security operators topic."""
    tid = _operator_topic_id(ui_template)
    for alarm_name in (_FAILING_ALARM, _STALE_ALARM):
        props = _alarm_by_name(ui_template, alarm_name)
        assert props.get("AlarmActions") == [{"Ref": tid}], (
            f"{alarm_name} AlarmActions={props.get('AlarmActions')!r}"
        )
        assert props.get("OKActions") == [{"Ref": tid}], (
            f"{alarm_name} OKActions={props.get('OKActions')!r}"
        )



# ---------------------------------------------------------------------------
# Overflow managed-policy attachment
# ---------------------------------------------------------------------------

def test_overflow_policies_attached_only_to_fi_role(ui_template) -> None:
    """Every FleetIntelligenceRoleOverflowPolicy* and FleetIntelligenceHealthPolicy is attached to exactly the FI role.

    Mutation: attach one to another role → the role-id check fails.
    G7F1.6: moving the five stage-D statements to FleetIntelligenceHealthPolicy reduced
    the inline size below CDK's split threshold; no overflow is the correct new state.
    """
    role_ids = {
        k for k, v in ui_template["Resources"].items()
        if v["Type"] == "AWS::IAM::Role" and k.startswith("FleetIntelligenceRole")
    }
    assert len(role_ids) == 1
    fi_role_id = next(iter(role_ids))

    # CDK's overflow policies (none while the inline policy fits) and the named stage D policy
    # (always present, so the check can't pass vacuously).
    overflows = {
        k: v for k, v in ui_template["Resources"].items()
        if v["Type"] == "AWS::IAM::ManagedPolicy"
        and (k.startswith("FleetIntelligenceRoleOverflowPolicy") or k.startswith("FleetIntelligenceHealthPolicy"))
    }
    assert any(k.startswith("FleetIntelligenceHealthPolicy") for k in overflows), sorted(overflows)
    for key, val in overflows.items():
        roles_raw = _resolve(val["Properties"].get("Roles", []))
        role_refs = set(json.dumps(r) for r in roles_raw)
        assert any(fi_role_id in r for r in role_refs), (
            f"{key} is not attached to {fi_role_id}; Roles={roles_raw!r}"
        )
        assert len(roles_raw) == 1, (
            f"{key} is attached to more than one role: {roles_raw!r}"
        )


# ---------------------------------------------------------------------------
# API Gateway route + COGNITO authorization
# ---------------------------------------------------------------------------

def _build_path_map(template: dict) -> dict[str, str]:
    """Map logical resource id → full path string for AWS::ApiGateway::Resource."""
    resources = _of_type(template, "AWS::ApiGateway::Resource")
    # id → (PathPart, ParentId)
    entries: dict[str, tuple[str, object]] = {
        k: (v["Properties"]["PathPart"], v["Properties"]["ParentId"])
        for k, v in resources.items()
    }

    def _path(rid: str) -> str:
        if rid not in entries:
            return ""
        part, parent = entries[rid]
        if isinstance(parent, dict) and "Fn::GetAtt" in parent:
            return f"/{part}"
        if isinstance(parent, dict) and "Ref" in parent:
            parent_path = _path(parent["Ref"])
            return f"{parent_path}/{part}"
        return f"/{part}"

    return {rid: _path(rid) for rid in entries}


def _fi_methods(template: dict) -> list[tuple[str, str]]:
    """Return (HTTP_method, path) for every FI-routed COGNITO method."""
    path_map = _build_path_map(template)
    result: list[tuple[str, str]] = []
    for v in _of_type(template, "AWS::ApiGateway::Method").values():
        props = v["Properties"]
        if props.get("AuthorizationType") != "COGNITO_USER_POOLS":
            continue
        rid_ref = props.get("ResourceId", {})
        if isinstance(rid_ref, dict) and "Ref" in rid_ref:
            path = path_map.get(rid_ref["Ref"], "")
        else:
            continue
        if "/fleet-intelligence" in path:
            result.append((props["HttpMethod"], path))
    return result


_REQUIRED_FI_ROUTES = {
    ("GET",  "/fleet-intelligence/faults"),
    ("GET",  "/fleet-intelligence/faults/summary"),
    ("GET",  "/fleet-intelligence/vehicles/{vin}/faults"),
    ("GET",  "/fleet-intelligence/health-findings"),
    ("GET",  "/fleet-intelligence/pm/plans"),
    ("POST", "/fleet-intelligence/pm/plans"),
    ("PUT",  "/fleet-intelligence/pm/plans/{planId}"),
    ("POST", "/fleet-intelligence/pm/plans/{planId}/complete"),
}


def test_required_fi_health_routes_present_with_cognito(ui_template) -> None:
    """Every fleet-health route exists with COGNITO authorization.

    Mutation: remove _fi_method call for any route → that route absent.
    """
    actual = {(m, p) for m, p in _fi_methods(ui_template)}
    missing = _REQUIRED_FI_ROUTES - {
        (m, p) for m, p in actual
        if any(p.endswith(req_p) or req_p in p for _, req_p in _REQUIRED_FI_ROUTES)
    }
    # Rebuild: match on suffix of path (v1 prefix is not in the resource tree)
    found = {
        (method, re.sub(r".*/fleet-intelligence", "/fleet-intelligence", path))
        for method, path in actual
    }
    still_missing = _REQUIRED_FI_ROUTES - found
    assert not still_missing, (
        f"Required FI health routes missing COGNITO method:\n"
        + "\n".join(f"  {m} {p}" for m, p in sorted(still_missing))
    )



# ---------------------------------------------------------------------------
# IAM inline + managed-policy budget (G7F1.6 / W1)
# ---------------------------------------------------------------------------

def _size(doc) -> int:
    """Minified JSON size of a resolved policy document."""
    return len(json.dumps(_resolve(doc), separators=(",", ":")))


def test_fi_role_inline_and_health_policy_fit_iam_limits(ui_template) -> None:
    """G7F1.6 / W1: ADP's CmsFiThreadReadPolicy (313 chars) attaches to the FI role
    inline alongside the CDK default policy. Guard that the CDK inline total plus 313
    plus a 300-char margin stays under IAM's 10,240-character cap, and that the new
    FleetIntelligenceHealthPolicy stays under the 6,144 managed-policy cap.
    """
    role_ids = [
        k for k, v in ui_template["Resources"].items()
        if v["Type"] == "AWS::IAM::Role" and k.startswith("FleetIntelligenceRole")
    ]
    assert len(role_ids) == 1
    fi_role_id = role_ids[0]
    inline_docs = [
        v["Properties"]["PolicyDocument"]
        for v in ui_template["Resources"].values()
        if v["Type"] == "AWS::IAM::Policy"
        and {"Ref": fi_role_id} in v["Properties"].get("Roles", [])
    ]
    _ADP_ATTACHED = 313   # CmsFiThreadReadPolicy (ADP fleet_health_stack.py)
    _MARGIN = 300
    inline_total = sum(_size(d) for d in inline_docs)
    assert inline_total + _ADP_ATTACHED + _MARGIN <= 10240, (
        f"FI inline {inline_total} + ADP {_ADP_ATTACHED} + margin {_MARGIN} = "
        f"{inline_total + _ADP_ATTACHED + _MARGIN} > 10240"
    )
    health_docs = [
        v["Properties"]["PolicyDocument"]
        for k, v in ui_template["Resources"].items()
        if v["Type"] == "AWS::IAM::ManagedPolicy"
        and k.startswith("FleetIntelligenceHealthPolicy")
    ]
    assert len(health_docs) == 1, (
        f"expected one FleetIntelligenceHealthPolicy, got {len(health_docs)}"
    )
    assert _size(health_docs[0]) <= 6144, (
        f"FleetIntelligenceHealthPolicy {_size(health_docs[0])} > 6144"
    )
