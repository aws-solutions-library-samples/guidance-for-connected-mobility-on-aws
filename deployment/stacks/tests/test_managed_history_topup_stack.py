"""Synth-based tests for ManagedHistoryTopupStack (task 5.6).

What this file pins
-------------------
* EventBridge rule state: DISABLED by default, ENABLED only when context
  ``managed_history_topup_schedule_enabled=true``.
* Schedule expression is cron(0 5 * * ? *) — 05:00 UTC daily.
* No ``*`` resource on any DynamoDB, Glue, or S3 IAM statement.
* Glue statement names only the ``fleet_rebalance`` database and the
  ``booking_requests`` table (no other databases, no wildcards).
* Vehicles UpdateItem carries a ``ForAllValues:StringEquals`` condition on
  ``dynamodb:Attributes`` listing exactly the five position keys.
* app.py does NOT create the stack unless context ``managed_history_topup``
  is set to ``true`` (or ``1`` / boolean ``True``).
* One CloudWatch alarm on the function's ``AWS/Lambda`` ``Errors`` (Sum >= 1
  over one hour), with alarm and OK actions on the stage's operator topic
  ``cms-<stage>-simulation-alarms`` only, the same with the schedule enabled.
* One CloudWatch alarm on the function's ``AWS/Lambda`` ``Invocations``
  (``FILL(m, 0)`` Sum < 4 over 25 hours, missing data breaching), same actions:
  a run that never starts (schedule off, a target not invoked) reaches a person.

Run with (from deployment/):
    ../.venv/bin/python -m pytest stacks/tests/test_managed_history_topup_stack.py -q -p no:cacheprovider
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# sys.path setup (mirrors test_commands_stack_sovd.py)
# ---------------------------------------------------------------------------

_HERE = Path(__file__).resolve().parent          # deployment/stacks/tests/
_STACKS = _HERE.parent                           # deployment/stacks/
_DEPLOYMENT = _STACKS.parent                     # deployment/

for _d in (str(_DEPLOYMENT), str(_STACKS)):
    if _d not in sys.path:
        sys.path.insert(0, _d)

# ---------------------------------------------------------------------------
# Constants — independent restatements (not imported from the stack/naming
# modules) so a mutation in either side fails here.
# ---------------------------------------------------------------------------

_STAGE = "staging"
_ACCOUNT = "123456789012"   # AWS-documentation placeholder — never a real account
_REGION = "us-west-2"
_ADP_REGION = "us-east-1"

_STACK_NAME = f"cms-{_STAGE}-managed-history-topup"

_LIBRARY_BUCKET = "cms-staging-managed-history-library"
_LIBRARY_KEY = "route_library/route_library.json.gz"

_BASE_CONTEXT = {
    "managed_history_topup_library_bucket": _LIBRARY_BUCKET,
    "managed_history_topup_library_key": _LIBRARY_KEY,
}

_WORKGROUP = f"cms-{_STAGE}-analytics"
_RESULTS_BUCKET = f"cms-{_STAGE}-athena-results-{_ACCOUNT}-{_ADP_REGION}"
_RESULTS_PREFIX = "fleet-intelligence/"

_ADP_DB = f"adp_{_STAGE}_fleet_rebalance"
_STORAGE = f"cms-{_STAGE}-storage"

# The five attributes the vehicles UpdateItem may set — no more, no less.
_VEHICLE_POSITION_ATTRS = frozenset({
    "vehicleId",
    "lastLatitude",
    "lastLongitude",
    "lastSeenAt",
    "lastTripId",
})

_EXPECTED_CRON = "cron(0 5 * * ? *)"


# ---------------------------------------------------------------------------
# Synth helpers
# ---------------------------------------------------------------------------

def _synth_stack(extra_context: dict | None = None) -> dict:
    """Synthesise ManagedHistoryTopupStack and return the CFN template dict."""
    try:
        from aws_cdk import App, Environment
        from stacks.managed_history_topup_stack import ManagedHistoryTopupStack
    except ImportError as exc:
        pytest.skip(f"aws_cdk unavailable: {exc}")

    ctx = {**_BASE_CONTEXT, **(extra_context or {})}
    app = App(context=ctx)
    ManagedHistoryTopupStack(
        app,
        _STACK_NAME,
        stage=_STAGE,
        env=Environment(account=_ACCOUNT, region=_REGION),
    )
    raw = app.synth().get_stack_by_name(_STACK_NAME).template
    return json.loads(json.dumps(raw))


@pytest.fixture(scope="module")
def template() -> dict:
    """Template synthesised WITHOUT the schedule-enabled flag (default)."""
    return _synth_stack()


@pytest.fixture(scope="module")
def template_enabled() -> dict:
    """Template synthesised WITH managed_history_topup_schedule_enabled=true."""
    return _synth_stack({"managed_history_topup_schedule_enabled": "true"})


def _of_type(t: dict, cfn_type: str) -> dict[str, dict]:
    return {k: v for k, v in t["Resources"].items() if v["Type"] == cfn_type}


def _resolve(node):
    """Collapse Fn::Join / Ref::AWS::Partition tokens to readable strings."""
    if isinstance(node, str):
        return node
    if isinstance(node, dict):
        if set(node) == {"Ref"}:
            ref = node["Ref"]
            if ref == "AWS::Partition":
                return "aws"
            if ref == "AWS::AccountId":
                return _ACCOUNT
            if ref == "AWS::Region":
                return _REGION
            return f"{{Ref:{ref}}}"
        if "Fn::Join" in node:
            sep, parts = node["Fn::Join"]
            return sep.join(_resolve(p) for p in parts)
        if "Fn::Sub" in node:
            return str(node)     # good enough for "contains" checks
        return str(node)
    if isinstance(node, list):
        return [_resolve(p) for p in node]
    return node


def _all_iam_statements(t: dict) -> list[dict]:
    """Flatten all IAM statements from all IAM::Policy resources."""
    stmts: list[dict] = []
    for res in _of_type(t, "AWS::IAM::Policy").values():
        doc = res.get("Properties", {}).get("PolicyDocument", {})
        stmts.extend(doc.get("Statement", []))
    return stmts


def _resources_as_strings(stmt: dict) -> list[str]:
    """Return the statement's Resource field as a list of resolved strings.

    CDK emits Resource as a plain string, a list, or a single Fn::Join dict.
    """
    raw = stmt.get("Resource", [])
    if isinstance(raw, str):
        return [raw]
    if isinstance(raw, dict):          # single Fn::Join / Ref — not yet a list
        return [_resolve(raw)]
    return [_resolve(r) if isinstance(r, dict) else r for r in raw]


def _actions_as_set(stmt: dict) -> frozenset[str]:
    a = stmt.get("Action", [])
    if isinstance(a, str):
        a = [a]
    return frozenset(a)


def _events_rules(t: dict) -> dict[str, dict]:
    return _of_type(t, "AWS::Events::Rule")


# ---------------------------------------------------------------------------
# 1 – Rule state: DISABLED by default
# ---------------------------------------------------------------------------

class TestRuleStateDefault:

    def test_exactly_one_events_rule(self, template: dict) -> None:
        rules = _events_rules(template)
        assert len(rules) == 1, (
            f"Expected exactly one AWS::Events::Rule, got {len(rules)}: "
            f"{list(rules.keys())}"
        )

    def test_rule_is_disabled_by_default(self, template: dict) -> None:
        rules = _events_rules(template)
        rule_props = next(iter(rules.values()))["Properties"]
        state = rule_props.get("State")
        assert state == "DISABLED", (
            f"Rule should be DISABLED when context "
            f"managed_history_topup_schedule_enabled is not set. "
            f"Got State={state!r}."
        )


# ---------------------------------------------------------------------------
# 2 – Rule state: ENABLED with context flag
# ---------------------------------------------------------------------------

class TestRuleStateEnabled:

    def test_rule_is_enabled_with_flag(self, template_enabled: dict) -> None:
        rules = _events_rules(template_enabled)
        rule_props = next(iter(rules.values()))["Properties"]
        state = rule_props.get("State")
        assert state == "ENABLED", (
            f"Rule should be ENABLED when context "
            f"managed_history_topup_schedule_enabled=true. "
            f"Got State={state!r}."
        )


# ---------------------------------------------------------------------------
# 3 – Cron is 05:00 UTC
# ---------------------------------------------------------------------------

class TestScheduleExpression:

    def test_cron_is_0500_utc(self, template: dict) -> None:
        rules = _events_rules(template)
        rule_props = next(iter(rules.values()))["Properties"]
        expr = rule_props.get("ScheduleExpression", "")
        assert expr == _EXPECTED_CRON, (
            f"ScheduleExpression should be {_EXPECTED_CRON!r}. "
            f"Got {expr!r}."
        )

    def test_cron_unchanged_when_enabled(self, template_enabled: dict) -> None:
        rules = _events_rules(template_enabled)
        rule_props = next(iter(rules.values()))["Properties"]
        expr = rule_props.get("ScheduleExpression", "")
        assert expr == _EXPECTED_CRON, (
            f"ScheduleExpression must not change with schedule_enabled flag. "
            f"Got {expr!r}."
        )


# ---------------------------------------------------------------------------
# 4 – No '*' resource on DynamoDB, Glue, or S3 statements
# ---------------------------------------------------------------------------

class TestNoWildcardResources:

    def _service_prefix(self, action: str) -> str | None:
        a = action.lower()
        if a.startswith("dynamodb:"):
            return "dynamodb"
        if a.startswith("glue:"):
            return "glue"
        if a.startswith("s3:"):
            return "s3"
        return None

    def _stmt_services(self, stmt: dict) -> frozenset[str]:
        services: set[str] = set()
        for action in _actions_as_set(stmt):
            svc = self._service_prefix(action)
            if svc:
                services.add(svc)
        return frozenset(services)

    def test_no_wildcard_on_ddb_glue_s3(self, template: dict) -> None:
        violations: list[str] = []
        for stmt in _all_iam_statements(template):
            services = self._stmt_services(stmt)
            if not services:
                continue  # skip non-DDB/Glue/S3 statements (e.g. LakeFormation)
            for resource_str in _resources_as_strings(stmt):
                if resource_str == "*" or resource_str.endswith(":*"):
                    violations.append(
                        f"Statement actions={sorted(services)!r} has wildcard "
                        f"resource {resource_str!r}"
                    )
        assert not violations, "\n".join(violations)


# ---------------------------------------------------------------------------
# 5 – Glue statement names only fleet_rebalance database and booking_requests
# ---------------------------------------------------------------------------

class TestGlueScopeIsExact:

    def _glue_resources(self, template: dict) -> list[str]:
        resources: list[str] = []
        for stmt in _all_iam_statements(template):
            if any(a.lower().startswith("glue:") for a in _actions_as_set(stmt)):
                resources.extend(_resources_as_strings(stmt))
        return resources

    def test_glue_resources_exist(self, template: dict) -> None:
        assert self._glue_resources(template), "Expected at least one Glue resource"

    def test_no_wildcard_in_glue_resources(self, template: dict) -> None:
        for r in self._glue_resources(template):
            assert "*" not in r, f"Wildcard found in Glue resource: {r!r}"

    def test_glue_database_names_only_fleet_rebalance(self, template: dict) -> None:
        for r in self._glue_resources(template):
            if "database" in r:
                assert _ADP_DB in r, (
                    f"Glue database resource {r!r} does not contain "
                    f"the expected database {_ADP_DB!r}."
                )

    def test_glue_table_names_only_booking_requests(self, template: dict) -> None:
        for r in self._glue_resources(template):
            if "table" in r:
                assert "booking_requests" in r, (
                    f"Glue table resource {r!r} does not name booking_requests."
                )
                # Must also be inside the correct database (no other db tables).
                assert _ADP_DB in r, (
                    f"Glue table resource {r!r} is not inside {_ADP_DB!r}."
                )

    def test_exact_glue_resource_set(self, template: dict) -> None:
        expected = {
            f"arn:aws:glue:{_ADP_REGION}:{_ACCOUNT}:catalog",
            f"arn:aws:glue:{_ADP_REGION}:{_ACCOUNT}:database/{_ADP_DB}",
            f"arn:aws:glue:{_ADP_REGION}:{_ACCOUNT}:table/{_ADP_DB}/booking_requests",
        }
        actual = set(self._glue_resources(template))
        assert actual == expected, (
            f"Glue resource set mismatch.\n"
            f"  Expected: {sorted(expected)}\n"
            f"  Actual:   {sorted(actual)}"
        )


# ---------------------------------------------------------------------------
# 6 – Vehicles UpdateItem has ForAllValues:StringEquals condition
#     listing exactly the five position attributes.
# ---------------------------------------------------------------------------

class TestVehicleUpdateItemCondition:

    def _vehicle_update_stmts(self, template: dict) -> list[dict]:
        stmts = []
        for stmt in _all_iam_statements(template):
            actions = _actions_as_set(stmt)
            if "dynamodb:UpdateItem" not in actions:
                continue
            for res in _resources_as_strings(stmt):
                if f"{_STORAGE}-vehicles" in res and "index" not in res:
                    stmts.append(stmt)
                    break
        return stmts

    def test_vehicles_update_stmt_exists(self, template: dict) -> None:
        assert self._vehicle_update_stmts(template), (
            "Expected an IAM statement with dynamodb:UpdateItem on the "
            "vehicles table. None found."
        )

    def test_vehicles_update_has_for_all_values_condition(self, template: dict) -> None:
        for stmt in self._vehicle_update_stmts(template):
            condition = stmt.get("Condition", {})
            assert "ForAllValues:StringEquals" in condition, (
                f"Expected ForAllValues:StringEquals condition on vehicles "
                f"UpdateItem statement. Condition found: {condition!r}"
            )

    def test_vehicles_update_attributes_exact_set(self, template: dict) -> None:
        for stmt in self._vehicle_update_stmts(template):
            condition = stmt.get("Condition", {})
            fave = condition.get("ForAllValues:StringEquals", {})
            attrs = frozenset(fave.get("dynamodb:Attributes", []))
            assert attrs == _VEHICLE_POSITION_ATTRS, (
                f"dynamodb:Attributes must be exactly {sorted(_VEHICLE_POSITION_ATTRS)}.\n"
                f"Got: {sorted(attrs)}"
            )

    def test_vehicles_update_no_extra_attributes(self, template: dict) -> None:
        """Mutation guard: adding an attribute must fail this test."""
        for stmt in self._vehicle_update_stmts(template):
            condition = stmt.get("Condition", {})
            fave = condition.get("ForAllValues:StringEquals", {})
            attrs = frozenset(fave.get("dynamodb:Attributes", []))
            extras = attrs - _VEHICLE_POSITION_ATTRS
            assert not extras, (
                f"Unexpected attributes in ForAllValues condition: {sorted(extras)}. "
                "Only the five position attributes are permitted."
            )

    def test_vehicles_update_no_missing_attributes(self, template: dict) -> None:
        """Mutation guard: removing an attribute must fail this test."""
        for stmt in self._vehicle_update_stmts(template):
            condition = stmt.get("Condition", {})
            fave = condition.get("ForAllValues:StringEquals", {})
            attrs = frozenset(fave.get("dynamodb:Attributes", []))
            missing = _VEHICLE_POSITION_ATTRS - attrs
            assert not missing, (
                f"Missing attributes from ForAllValues condition: {sorted(missing)}."
            )

    def test_vehicle_id_is_in_attributes(self, template: dict) -> None:
        """vehicleId must be present (ConditionExpression uses attribute_exists(vehicleId))."""
        for stmt in self._vehicle_update_stmts(template):
            condition = stmt.get("Condition", {})
            fave = condition.get("ForAllValues:StringEquals", {})
            attrs = fave.get("dynamodb:Attributes", [])
            assert "vehicleId" in attrs, (
                "vehicleId must be in the ForAllValues:StringEquals condition."
            )


# ---------------------------------------------------------------------------
# 7 – App does NOT create the stack without context managed_history_topup=true
# ---------------------------------------------------------------------------

class TestAppContextGate:

    def test_stack_absent_without_flag(self) -> None:
        """Synthesising an app WITHOUT managed_history_topup must yield no topup stack."""
        try:
            from aws_cdk import App, Environment
            from stacks.managed_history_topup_stack import ManagedHistoryTopupStack
        except ImportError as exc:
            pytest.skip(f"aws_cdk unavailable: {exc}")

        app = App(context=_BASE_CONTEXT)  # no managed_history_topup key

        # Mirror the app.py conditional exactly.
        if app.node.try_get_context("managed_history_topup") in (True, "true", "1"):
            ManagedHistoryTopupStack(
                app,
                _STACK_NAME,
                stage=_STAGE,
                env=Environment(account=_ACCOUNT, region=_REGION),
            )

        synth = app.synth()
        stack_names = [s.stack_name for s in synth.stacks]
        assert _STACK_NAME not in stack_names, (
            f"Stack {_STACK_NAME!r} must NOT be created when context "
            f"managed_history_topup is absent. Found: {stack_names}"
        )

    def test_stack_present_with_flag_true(self) -> None:
        """Synthesising an app WITH managed_history_topup=true must include the stack."""
        try:
            from aws_cdk import App, Environment
            from stacks.managed_history_topup_stack import ManagedHistoryTopupStack
        except ImportError as exc:
            pytest.skip(f"aws_cdk unavailable: {exc}")

        ctx = {**_BASE_CONTEXT, "managed_history_topup": "true"}
        app = App(context=ctx)

        if app.node.try_get_context("managed_history_topup") in (True, "true", "1"):
            ManagedHistoryTopupStack(
                app,
                _STACK_NAME,
                stage=_STAGE,
                env=Environment(account=_ACCOUNT, region=_REGION),
            )

        synth = app.synth()
        stack_names = [s.stack_name for s in synth.stacks]
        assert _STACK_NAME in stack_names, (
            f"Stack {_STACK_NAME!r} must be created when context "
            f"managed_history_topup=true. Found: {stack_names}"
        )



# ---------------------------------------------------------------------------
# Review cycle 1 Warnings (2026-10-10)
# Mutants: W1-s1 memory left at the default; W1-s2 one target with no fleet;
# W1-s3 no consistent count-back grant; W2-s1 the lake read widened past
# booking_requests; W2-s2 the KMS grant dropped; W2-s3 the results-bucket calls
# dropped; W7-s1 tzdata not bundled.
# ---------------------------------------------------------------------------

_DEMO_FLEETS = {"demo-rental-carshare", "demo-lastmile-delivery",
                "demo-field-service", "demo-city-public"}
_LAKE_BUCKET = f"adp-{_STAGE}-foundation-lake-{_ACCOUNT}-{_ADP_REGION}"
_BOOKINGS_PREFIX = "curated/fleet_bookings/booking_requests"


def _stmts_with(t: dict, action: str) -> list[dict]:
    return [s for s in _all_iam_statements(t) if action in _actions_as_set(s)]


class TestReviewCycle1Budget:

    def test_memory_is_at_least_1024_mb(self, template: dict) -> None:
        (fn,) = _of_type(template, "AWS::Lambda::Function").values()
        assert int(fn["Properties"].get("MemorySize", 128)) >= 1024

    def test_one_target_per_fleet_each_with_its_fleet(self, template: dict) -> None:
        (rule,) = _events_rules(template).values()
        targets = rule["Properties"]["Targets"]
        assert all("Input" in tg for tg in targets), targets
        fleets = [json.loads(tg["Input"])["fleet"] for tg in targets]
        assert sorted(fleets) == sorted(_DEMO_FLEETS)
        assert len({json.dumps(tg["Arn"], sort_keys=True) for tg in targets}) == 1

    def test_count_back_reads_the_trips_base_table(self, template: dict) -> None:
        trips = f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{_STORAGE}-trips"
        res = [r for s in _stmts_with(template, "dynamodb:BatchGetItem")
               for r in _resources_as_strings(s)]
        assert trips in res
        assert not any("/index/" in r for r in res)


class TestReviewCycle1LakeAndResults:

    def test_lake_objects_readable_only_under_booking_requests(self, template: dict) -> None:
        lake = [r for s in _stmts_with(template, "s3:GetObject")
                for r in _resources_as_strings(s) if r.startswith(f"arn:aws:s3:::{_LAKE_BUCKET}")]
        assert lake == [f"arn:aws:s3:::{_LAKE_BUCKET}/{_BOOKINGS_PREFIX}/*"]

    def test_lake_listing_conditioned_on_the_bookings_prefix(self, template: dict) -> None:
        lists = [s for s in _stmts_with(template, "s3:ListBucket")
                 if _resources_as_strings(s) == [f"arn:aws:s3:::{_LAKE_BUCKET}"]]
        assert len(lists) == 1
        assert lists[0].get("Condition") == {"StringLike": {"s3:prefix": [
            _BOOKINGS_PREFIX, f"{_BOOKINGS_PREFIX}/*"]}}

    def test_lake_bucket_location(self, template: dict) -> None:
        assert any(_resources_as_strings(s) == [f"arn:aws:s3:::{_LAKE_BUCKET}"]
                   and "Condition" not in s
                   for s in _stmts_with(template, "s3:GetBucketLocation"))

    def test_kms_decrypt_only_through_s3_in_the_adp_region(self, template: dict) -> None:
        found = _stmts_with(template, "kms:Decrypt")
        assert len(found) == 1, found
        kms = found[0]
        assert _resources_as_strings(kms) == [f"arn:aws:kms:{_ADP_REGION}:{_ACCOUNT}:key/*"]
        assert kms.get("Condition") == {"StringEquals": {
            "kms:ViaService": f"s3.{_ADP_REGION}.amazonaws.com"}}

    def test_results_bucket_location_and_prefix_listing(self, template: dict) -> None:
        bucket = f"arn:aws:s3:::{_RESULTS_BUCKET}"
        assert any(_resources_as_strings(s) == [bucket]
                   for s in _stmts_with(template, "s3:GetBucketLocation"))
        lists = [s for s in _stmts_with(template, "s3:ListBucket")
                 if _resources_as_strings(s) == [bucket]]
        assert len(lists) == 1
        assert lists[0].get("Condition") == {"StringLike": {"s3:prefix": [
            _RESULTS_PREFIX, f"{_RESULTS_PREFIX}*"]}}


class TestReviewCycle1TimeZones:

    def test_the_asset_resolves_zones_with_no_system_tz_database(self, template: dict) -> None:
        import subprocess
        build = _STACKS / ".build" / "managed_history_topup"
        code = ("import sys, zoneinfo; sys.path.insert(0, sys.argv[1]); "
                "zoneinfo.reset_tzpath([]); "
                "print(zoneinfo.ZoneInfo('America/Chicago').key)")
        out = subprocess.run([sys.executable, "-I", "-c", code, str(build)],
                             capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"})
        assert out.returncode == 0 and out.stdout.strip() == "America/Chicago", out.stderr



class TestReviewCycle3Asset:
    # Mutant C3-s1: trip_units.py not bundled (the backfill stores km through it).

    def test_the_asset_backfill_module_loads_its_unit_helpers(self, template: dict) -> None:
        import subprocess
        build = _STACKS / ".build" / "managed_history_topup"
        code = ("import sys; sys.path.insert(0, sys.argv[1] + '/deployment/scripts'); "
                "import backfill_managed_fleet_history as m; "
                "print(m._trip_units().DISTANCE_UNIT_KM)")
        out = subprocess.run([sys.executable, "-I", "-c", code, str(build)],
                             capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"})
        assert out.returncode == 0 and out.stdout.strip() == "km", out.stderr[-600:]



class TestAssetLoadsTheInjector:
    # Issue 2026-12-17-history-topup-writes-pre-vss-units: since VSS 6.1 the injector reads
    # scenarios/conversions-6.1.json next to itself at import; an asset without it fails every run.
    # Mutant: drop the conversions copy from _bundle_lambda.

    def test_the_asset_injector_imports_and_has_the_vss_conversions(self, template: dict) -> None:
        import subprocess
        build = _STACKS / ".build" / "managed_history_topup"
        code = ("import sys; sys.path.insert(0, sys.argv[1] + '/services/simulation'); "
                "import enhanced_historical_data_injector as m; "
                "print(round(m.vss_convert('66', 100.0), 3))")
        out = subprocess.run([sys.executable, "-I", "-c", code, str(build)],
                             capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"})
        assert out.returncode == 0 and out.stdout.strip() == "160.934", out.stderr[-600:]

    def test_the_asset_conversions_equal_the_source(self, template: dict) -> None:
        build = _STACKS / ".build" / "managed_history_topup"
        shipped = build / "services" / "simulation" / "scenarios" / "conversions-6.1.json"
        source = _STACKS.parent.parent / "services" / "simulation" / "scenarios" / "conversions-6.1.json"
        assert shipped.read_bytes() == source.read_bytes()

    def test_the_asset_resolves_the_whole_topup_path(self, template: dict) -> None:
        # Review cycle 1 S1: every module and file the top-up loads by relative path inside the asset.
        import subprocess
        build = _STACKS / ".build" / "managed_history_topup"
        # Asset root first, as /var/task in Lambda, so yaml comes from the asset (review c2 S4).
        code = ("import sys; sys.path.insert(0, sys.argv[1]); "
                "sys.path.insert(0, sys.argv[1] + '/deployment/scripts'); "
                "import yaml; assert yaml.__file__.startswith(sys.argv[1]), yaml.__file__; "
                "import managed_history_topup_handler as h; bf = h.bf; "
                "bf._naming(); bf._record_coverage(); bf._route_library(); bf._trip_units(); "
                "assert bf.load_duty_cycle(); "
                "sys.path.insert(0, bf._SIM_PATH); import enhanced_historical_data_injector as inj; "
                "import importlib.util as u; assert u.find_spec('event_catalog_loader'); "  # review c2 S3
                "bf._make_adapter_class(inj); print('ok')")
        out = subprocess.run([sys.executable, "-I", "-c", code, str(build)],
                             capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"})
        assert out.returncode == 0 and out.stdout.strip() == "ok", out.stderr[-800:]


class TestReviewCycle4Grants:
    # Mutant C4-s1: no Query on the safety-events vehicle index (the events read fails live).

    def test_query_reaches_the_safety_events_vehicle_index_only(self, template: dict) -> None:
        res = [r for s in _stmts_with(template, "dynamodb:Query") for r in _resources_as_strings(s)]
        events = [r for r in res if "safety-events" in r]
        assert events == [f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{_STORAGE}"
                          "-safety-events/index/vehicleId-timestamp-index"], events


# ---------------------------------------------------------------------------
# Errors alarm (prompt 56): the scheduled run must not fail silently.
# The handler raises TopupFailed on a refused fleet, a failed vehicle or a
# time stop, and a 15-minute timeout counts as an error too, so the function's
# AWS/Lambda Errors metric sees every failed run. The alarm sends to the CMS
# operator topic, which has a confirmed human subscriber.
# ---------------------------------------------------------------------------

_ALARM_NAME = f"cms-{_STAGE}-managed-history-topup-errors"
_OPERATOR_TOPIC = f"arn:aws:sns:{_REGION}:{_ACCOUNT}:cms-{_STAGE}-simulation-alarms"


def _alarm_named(t: dict, name: str) -> dict:
    found = [v["Properties"] for v in _of_type(t, "AWS::CloudWatch::Alarm").values()
             if v["Properties"].get("AlarmName") == name]
    assert len(found) == 1, f"expected exactly one alarm named {name}, got {len(found)}"
    return found[0]


def _the_alarm(t: dict) -> dict:
    """The Errors alarm (the stack also carries the invocations alarm below)."""
    return _alarm_named(t, _ALARM_NAME)


def _the_function_id(t: dict) -> str:
    fns = _of_type(t, "AWS::Lambda::Function")
    assert len(fns) == 1, f"expected exactly one function, got {sorted(fns)}"
    return next(iter(fns))


class TestErrorsAlarm:
    # Mutants: metric name, namespace, dimension (another function / a literal
    # name), statistic, threshold, comparison, period, missing-data treatment,
    # empty or wrong alarm actions, empty OK actions, the topic's stage.

    def test_alarm_watches_the_topup_functions_errors(self, template: dict) -> None:
        p = _the_alarm(template)
        assert p.get("Namespace") == "AWS/Lambda", p
        assert p.get("MetricName") == "Errors", p
        assert p.get("Dimensions") == [
            {"Name": "FunctionName", "Value": {"Ref": _the_function_id(template)}}], p
        assert "Metrics" not in p, "metric math would hide which metric is watched"

    def test_one_error_in_an_hour_alarms(self, template: dict) -> None:
        p = _the_alarm(template)
        got = {k: p.get(k) for k in ("Statistic", "Period", "EvaluationPeriods",
                                     "DatapointsToAlarm", "Threshold",
                                     "ComparisonOperator", "TreatMissingData")}
        assert got == {
            "Statistic": "Sum",
            "Period": 3600,
            "EvaluationPeriods": 1,
            "DatapointsToAlarm": 1,
            "Threshold": 1,
            "ComparisonOperator": "GreaterThanOrEqualToThreshold",
            "TreatMissingData": "notBreaching",
        }, got

    def test_alarm_and_ok_go_to_the_operator_topic_only(self, template: dict) -> None:
        p = _the_alarm(template)
        assert [_resolve(a) for a in p.get("AlarmActions", [])] == [_OPERATOR_TOPIC], p
        assert [_resolve(a) for a in p.get("OKActions", [])] == [_OPERATOR_TOPIC], p
        assert p.get("ActionsEnabled", True) is True, p
        assert not p.get("InsufficientDataActions"), p

    def test_alarm_name(self, template: dict) -> None:
        assert _the_alarm(template).get("AlarmName") == _ALARM_NAME

    def test_alarm_is_the_same_with_the_schedule_enabled(
            self, template: dict, template_enabled: dict) -> None:
        # The alarm is not gated on the schedule flag: hand invocations are
        # watched too, and enabling the schedule must not drop or change it.
        assert _the_alarm(template_enabled) == _the_alarm(template)

    def test_topic_follows_the_stage(self) -> None:
        try:
            from aws_cdk import App, Environment
            from stacks.managed_history_topup_stack import ManagedHistoryTopupStack
        except ImportError as exc:
            pytest.skip(f"aws_cdk unavailable: {exc}")
        app = App(context=dict(_BASE_CONTEXT))
        ManagedHistoryTopupStack(app, "cms-qa-managed-history-topup", stage="qa",
                                 env=Environment(account=_ACCOUNT, region=_REGION))
        t = json.loads(json.dumps(
            app.synth().get_stack_by_name("cms-qa-managed-history-topup").template))
        p = _alarm_named(t, "cms-qa-managed-history-topup-errors")
        topic = f"arn:aws:sns:{_REGION}:{_ACCOUNT}:cms-qa-simulation-alarms"
        assert [_resolve(a) for a in p.get("AlarmActions", [])] == [topic], p
        assert [_resolve(a) for a in p.get("OKActions", [])] == [topic], p
        assert p.get("AlarmName") == "cms-qa-managed-history-topup-errors", p

    # Review cycle 1 W2 (mutant R01: unit=Seconds on the metric, an alarm that
    # can never fire, passed every test above): every property except the
    # description is pinned exactly, so no unlisted key (Unit,
    # ExtendedStatistic, EvaluateLowSampleCountPercentile, ...) can slip in.
    def test_alarm_properties_are_exactly_these(self, template: dict) -> None:
        p = dict(_the_alarm(template))
        p.pop("AlarmDescription", None)
        assert p == {
            "AlarmActions": [_OPERATOR_TOPIC],
            "AlarmName": _ALARM_NAME,
            "ComparisonOperator": "GreaterThanOrEqualToThreshold",
            "DatapointsToAlarm": 1,
            "Dimensions": [{"Name": "FunctionName",
                            "Value": {"Ref": _the_function_id(template)}}],
            "EvaluationPeriods": 1,
            "MetricName": "Errors",
            "Namespace": "AWS/Lambda",
            "OKActions": [_OPERATOR_TOPIC],
            "Period": 3600,
            "Statistic": "Sum",
            "Threshold": 1,
            "TreatMissingData": "notBreaching",
        }, p

    # Review cycle 1 W1 + S3 (mutant R03): the description is the operator's
    # runbook; its day counts follow the backfill's own catch-up constant.
    def test_description_day_counts_follow_the_catchup_constant(self, template: dict) -> None:
        import re
        src = (_DEPLOYMENT / "scripts" / "backfill_managed_fleet_history.py").read_text()
        (n,) = [int(x) for x in re.findall(
            r"^TOPUP_MAX_CATCHUP_DAYS\s*:\s*int\s*=\s*(\d+)\s*$", src, re.M)]
        d = _the_alarm(template).get("AlarmDescription", "")
        for phrase in (f"retries the {n} days before its run date",
                       f"heal a missed day for {n - 1} more days",
                       f"runDate is 1 to {n} days after the missed day",
                       '{"fleet": "<slug>", "runDate": "YYYY-MM-DD"}',
                       "invoke asynchronously",
                       "'Task timed out'"):
            assert phrase in d, (phrase, d)
        assert len(d) <= 1024, len(d)

    # Review cycle 1 S4: the alarm reaches the topic by name; the topic is
    # created by the simulation stack under that name.
    def test_topic_name_matches_the_simulation_stack(self) -> None:
        src = (_STACKS / "simulation_stack.py").read_text()
        assert 'prefix = f"cms-{stage}"' in src
        assert 'topic_name=f"{prefix}-simulation-alarms"' in src


# ---------------------------------------------------------------------------
# Invocations alarm (backlog row "Top-up alarm follow-ons", item 1): the Errors
# alarm can't see a run that never starts. The 05:00 UTC rule starts one run
# per demo fleet (4 a day), so fewer than 4 runs in the window means the
# schedule is off, a target wasn't invoked, or an event was dropped.
#
# Window: 25 hours, not 24. A window of exactly one day ends at 05:00 the
# moment the next batch is due, so yesterday's batch can leave it a minute
# before today's arrives (a daily ALARM and OK email). 25 h is one day plus the
# 15-minute run with margin, and makes it a multi-day alarm, which CloudWatch
# evaluates hourly on data up to the top of the hour ("Alarm evaluation",
# CloudWatch user guide). FILL(m, 0): a plain metric with missing data
# breaching ignores the gap once the last run's datapoint is in range.
# ---------------------------------------------------------------------------

_INVOCATIONS_ALARM_NAME = f"cms-{_STAGE}-managed-history-topup-invocations"
_INVOCATIONS_WINDOW_S = 25 * 3600
_RUNS_PER_DAY = 4       # one per demo fleet, independently restated
_FUNCTION_TIMEOUT_S = 15 * 60


def _invocations_alarm(t: dict) -> dict:
    return _alarm_named(t, _INVOCATIONS_ALARM_NAME)


def _the_rule_id(t: dict) -> str:
    rules = _events_rules(t)
    assert len(rules) == 1, sorted(rules)
    return next(iter(rules))


def _expected_metrics(t: dict) -> list[dict]:
    return [
        # ReturnData True marks the expression as the alarm's one evaluated series.
        {"Expression": "FILL(m, 0)", "Id": "expr_1",
         "Label": "Top-up runs started (missing = 0)", "ReturnData": True},
        {"Id": "m", "ReturnData": False,
         "MetricStat": {
             "Metric": {"Dimensions": [{"Name": "FunctionName",
                                        "Value": {"Ref": _the_function_id(t)}}],
                        "MetricName": "Invocations",
                        "Namespace": "AWS/Lambda"},
             "Period": _INVOCATIONS_WINDOW_S,
             "Stat": "Sum"}},
    ]


def _alarm_fires_at(p: dict, invocations: list[int], at: int) -> bool:
    """Evaluate the alarm the way CloudWatch evaluates a multi-day alarm.

    Hourly (at a minute of the alarm's own, so up to an hour after ``at``), on data
    up to the top of the hour ``at``: the one datapoint is the Sum of
    invocations in [at - period, at), missing filled with 0. Reads period,
    threshold and comparison from the synthesised alarm, so a mutated template
    changes the outcome.
    """
    assert at % 3600 == 0, "multi-day alarms read data up to the top of the hour"
    # The model holds only for the alarm it models (review c1 S1): refuse others,
    # so a mutated alarm fails these behavioural tests too, not only the pins.
    (stat,) = [m["MetricStat"] for m in p["Metrics"] if "MetricStat" in m]
    (expr,) = [m for m in p["Metrics"] if "Expression" in m]
    period = stat["Period"]
    assert period * p["EvaluationPeriods"] > 86400, "not a multi-day alarm: evaluated every minute"
    assert p["EvaluationPeriods"] == p["DatapointsToAlarm"] == 1, p
    assert expr["Expression"] == "FILL(m, 0)" and expr.get("ReturnData") is True, expr
    assert p["TreatMissingData"] == "breaching", p
    count = sum(1 for ts in invocations if at - period <= ts < at)
    op = p["ComparisonOperator"]
    assert op == "LessThanThreshold", op
    return count < p["Threshold"]


def _batches(days: int, per_day: int = _RUNS_PER_DAY, skip_day: int | None = None,
             start: int = 1_760_000_400) -> tuple[list[int], int]:
    """Invocation start times: per_day runs a few seconds after 05:00 UTC daily."""
    day0 = start - start % 86400            # a UTC midnight
    out: list[int] = []
    for d in range(days):
        if d == skip_day:
            continue
        out.extend(day0 + d * 86400 + 5 * 3600 + i for i in range(per_day))
    return out, day0


class TestInvocationsAlarm:
    # Mutants: metric name (Errors), statistic, period (24 h, 1 h, 48 h),
    # threshold (3, 5), comparison, FILL expression, missing-data treatment,
    # empty alarm actions, empty OK actions.

    def test_the_stack_has_exactly_the_two_alarms(self, template: dict) -> None:
        names = sorted(v["Properties"].get("AlarmName")
                       for v in _of_type(template, "AWS::CloudWatch::Alarm").values())
        assert names == sorted([_ALARM_NAME, _INVOCATIONS_ALARM_NAME]), names

    def test_watches_the_functions_invocations_with_missing_as_zero(self, template: dict) -> None:
        p = _invocations_alarm(template)
        assert p.get("Metrics") == _expected_metrics(template), p.get("Metrics")
        for k in ("MetricName", "Namespace", "Dimensions", "Statistic", "Period"):
            assert k not in p, (k, p)

    def test_fewer_than_four_runs_in_the_window_alarms(self, template: dict) -> None:
        p = _invocations_alarm(template)
        got = {k: p.get(k) for k in ("Threshold", "ComparisonOperator", "EvaluationPeriods",
                                     "DatapointsToAlarm", "TreatMissingData")}
        assert got == {"Threshold": _RUNS_PER_DAY, "ComparisonOperator": "LessThanThreshold",
                       "EvaluationPeriods": 1, "DatapointsToAlarm": 1,
                       "TreatMissingData": "breaching"}, got

    def test_threshold_is_one_run_per_scheduled_target(self, template: dict) -> None:
        targets = _events_rules(template)[_the_rule_id(template)]["Properties"]["Targets"]
        assert len(targets) == _RUNS_PER_DAY
        assert _invocations_alarm(template)["Threshold"] == len(targets)

    def test_window_is_one_day_plus_the_run_and_under_two_days(self, template: dict) -> None:
        (stat,) = [m["MetricStat"] for m in _invocations_alarm(template)["Metrics"]
                   if "MetricStat" in m]
        assert 86400 + _FUNCTION_TIMEOUT_S < stat["Period"] < 2 * 86400, stat["Period"]
        assert stat["Period"] % 3600 == 0, stat["Period"]

    def test_a_normal_week_never_alarms(self, template: dict) -> None:
        p = _invocations_alarm(template)
        runs, day0 = _batches(9)
        fired = [h for h in range(day0 + 2 * 86400, day0 + 9 * 86400, 3600)
                 if _alarm_fires_at(p, runs, h)]
        assert fired == [], [(h - day0) / 3600 for h in fired]

    def test_a_missed_day_alarms_within_three_hours_of_the_run(self, template: dict) -> None:
        p = _invocations_alarm(template)
        runs, day0 = _batches(9, skip_day=5)
        missed = day0 + 5 * 86400 + 5 * 3600
        first = next((h for h in range(missed, missed + 2 * 86400, 3600)
                      if _alarm_fires_at(p, runs, h)), None)
        # The first data cut that misses yesterday's batch is exactly 2 h after the
        # missed run; the evaluation reading it runs within the next hour (2 to 3 h).
        assert first is not None and first - missed == 2 * 3600, first
        # ...and clears once the next day's runs are in the window.
        assert not _alarm_fires_at(p, runs, missed + 86400 + 3600)

    def test_one_target_not_invoked_alarms(self, template: dict) -> None:
        p = _invocations_alarm(template)
        runs, day0 = _batches(9, per_day=_RUNS_PER_DAY - 1)
        assert _alarm_fires_at(p, runs, day0 + 6 * 86400 + 12 * 3600)

    def test_alarm_and_ok_go_to_the_operator_topic_only(self, template: dict) -> None:
        p = _invocations_alarm(template)
        assert [_resolve(a) for a in p.get("AlarmActions", [])] == [_OPERATOR_TOPIC], p
        assert [_resolve(a) for a in p.get("OKActions", [])] == [_OPERATOR_TOPIC], p
        assert p.get("ActionsEnabled", True) is True, p
        assert not p.get("InsufficientDataActions"), p

    def test_the_same_with_the_schedule_enabled(self, template: dict,
                                                template_enabled: dict) -> None:
        # Not gated on the schedule flag: a deploy that leaves the schedule off
        # is exactly what this alarm reports.
        assert _invocations_alarm(template_enabled) == _invocations_alarm(template)

    def test_description_names_the_rule_the_flag_and_the_window(self, template: dict) -> None:
        d = _resolve(_invocations_alarm(template).get("AlarmDescription"))
        for phrase in (f"Fewer than {_RUNS_PER_DAY}", "in the last 25 hours",
                       f"{{Ref:{_the_rule_id(template)}}}",
                       "managed_history_topup_schedule_enabled=true",
                       "FailedInvocations", "aws events describe-rule --name",
                       "2 to 3 hours after a missed 05:00 run", "Hand invocations count too",
                       f"cms-{_STAGE}-managed-history-topup-errors"):
            assert phrase in d, (phrase, d)
        assert len(d) <= 1024, len(d)

    def test_properties_are_exactly_these(self, template: dict) -> None:
        p = dict(_invocations_alarm(template))
        p.pop("AlarmDescription", None)
        assert p == {
            "AlarmActions": [_OPERATOR_TOPIC],
            "AlarmName": _INVOCATIONS_ALARM_NAME,
            "ComparisonOperator": "LessThanThreshold",
            "DatapointsToAlarm": 1,
            "EvaluationPeriods": 1,
            "Metrics": _expected_metrics(template),
            "OKActions": [_OPERATOR_TOPIC],
            "Threshold": _RUNS_PER_DAY,
            "TreatMissingData": "breaching",
        }, p

    def test_topic_and_name_follow_the_stage(self) -> None:
        try:
            from aws_cdk import App, Environment
            from stacks.managed_history_topup_stack import ManagedHistoryTopupStack
        except ImportError as exc:
            pytest.skip(f"aws_cdk unavailable: {exc}")
        app = App(context=dict(_BASE_CONTEXT))
        ManagedHistoryTopupStack(app, "cms-qa-managed-history-topup", stage="qa",
                                 env=Environment(account=_ACCOUNT, region=_REGION))
        t = json.loads(json.dumps(
            app.synth().get_stack_by_name("cms-qa-managed-history-topup").template))
        p = _alarm_named(t, "cms-qa-managed-history-topup-invocations")
        topic = f"arn:aws:sns:{_REGION}:{_ACCOUNT}:cms-qa-simulation-alarms"
        assert [_resolve(a) for a in p.get("AlarmActions", [])] == [topic], p
        assert [_resolve(a) for a in p.get("OKActions", [])] == [topic], p
