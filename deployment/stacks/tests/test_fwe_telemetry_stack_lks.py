"""Guard: FlinkCampaignSyncPolicy includes LKS-required IAM statements and
CampaignSyncProcessor runtime property group includes LKS config keys.

T3.3c — spec 2026-12-01-fwe-last-known-state
FG3.8a — fix C1/C2 (review-g3b-cycle2.md): add per-statement resource-exact
         tests to catch F-8..F-11 (extra resource beside exact ARN).

Mutations that must fail (verified before marking T3.3c [x]):
  1. Resource "*"            — widen any LKS resource to "*"
  2. Extra action PutItem    — add dynamodb:PutItem to lks-vehicle-state stmt
  3. Flag default "true"     — set lks.sync.enabled = "true" (T6.3a: now K2 below)
F-8:  templates statement gains state-templates/index/* extra resource
F-9:  vehicle-state statement gains table/* extra resource
F-10: templates statement gains table/cms-{stage}-* extra resource
F-11: vin-index statement gains state-templates/index/* extra resource
Each mutation was applied and confirmed to break the matching test below.

Run:
  cd deployment && .venv/bin/python -m pytest -q -p no:cacheprovider \\
      stacks/tests/test_fwe_telemetry_stack_lks.py \\
      stacks/tests/test_fwe_telemetry_rule_kafka_key.py
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

aws_cdk = pytest.importorskip("aws_cdk")
from aws_cdk import App, Environment  # noqa: E402
from aws_cdk.assertions import Template  # noqa: E402

from stacks.fwe_telemetry_stack import FweTelemetryStack  # noqa: E402

ACCOUNT = "123456789012"
REGION = "us-west-2"
STAGE = "test"


# ── Fixtures ───────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def template() -> Template:
    app = App()
    stack = FweTelemetryStack(
        app, f"cms-{STAGE}-fwe-telemetry",
        env=Environment(account=ACCOUNT, region=REGION),
    )
    return Template.from_stack(stack)


@pytest.fixture(scope="module")
def policy_statements(template: Template) -> list[dict]:
    policies = template.find_resources("AWS::IAM::ManagedPolicy")
    for r in policies.values():
        name = r.get("Properties", {}).get("ManagedPolicyName", "")
        if "FlinkCampaignSyncAccess" in str(name):
            return r["Properties"]["PolicyDocument"]["Statement"]
    pytest.fail("FlinkCampaignSyncPolicy not found in synthesised template")


@pytest.fixture(scope="module")
def property_map(template: Template) -> dict:
    apps = template.find_resources("AWS::KinesisAnalyticsV2::Application")
    for r in apps.values():
        name = r.get("Properties", {}).get("ApplicationName", "")
        if "campaign-sync" in str(name):
            groups = (
                r["Properties"]["ApplicationConfiguration"]
                ["EnvironmentProperties"]["PropertyGroups"]
            )
            return groups[0]["PropertyMap"]
    pytest.fail("CampaignSyncProcessor KDA application not found in synthesised template")


# ── Helpers ────────────────────────────────────────────────────────────────

def _as_list(value) -> list[str]:
    if isinstance(value, str):
        return [value]
    return list(value or [])


def _resources(statement: dict) -> list[str]:
    r = statement.get("Resource", [])
    if isinstance(r, str):
        return [r]
    return list(r)


# ── IAM: LKS IoT Publish ───────────────────────────────────────────────────

LKS_IOT_TOPIC = (
    f"arn:aws:iot:{REGION}:{ACCOUNT}"
    ":topic/cms/fleetwise/vehicles/*/last_known_states/config"
)


def test_lks_iot_publish_statement_present(policy_statements: list[dict]) -> None:
    """iot:Publish on the LKS config topic must be allowed.
    Mutation caught: Resource "*" — broadens to all IoT topics, test fails.
    """
    matching = [
        s for s in policy_statements
        if s.get("Effect") == "Allow"
        and "iot:Publish" in _as_list(s.get("Action"))
        and LKS_IOT_TOPIC in _resources(s)
    ]
    assert matching, (
        f"No Allow/iot:Publish covering {LKS_IOT_TOPIC!r}.\n"
        f"All statements: {policy_statements}"
    )


def test_lks_iot_publish_resource_is_not_wildcard(policy_statements: list[dict]) -> None:
    """iot:Publish must be scoped to the LKS config topic path, not '*'."""
    for s in policy_statements:
        if s.get("Effect") == "Allow" and "iot:Publish" in _as_list(s.get("Action")):
            assert "*" not in _resources(s), (
                f"iot:Publish must not use Resource '*'; found: {s}"
            )


def test_lks_iot_publish_lks_topic_exact(policy_statements: list[dict]) -> None:
    """The LKS config publish statement has EXACTLY the one LKS topic — no extras.

    Mutation F-7 caught: adding topic/cms/fleetwise/* as an additional resource means
    the resource set for the LKS Publish statement is a superset of {LKS_IOT_TOPIC},
    so this exact-match check fails.
    """
    lks_publish_stmts = [
        s for s in policy_statements
        if s.get("Effect") == "Allow"
        and "iot:Publish" in _as_list(s.get("Action"))
        and LKS_IOT_TOPIC in _resources(s)
    ]
    assert lks_publish_stmts, (
        f"No Allow/iot:Publish statement covering {LKS_IOT_TOPIC!r}."
    )
    # Collect all resources from statements that grant the LKS topic
    all_resources: set[str] = set()
    for s in lks_publish_stmts:
        all_resources.update(_resources(s))
    assert all_resources == {LKS_IOT_TOPIC}, (
        f"LKS iot:Publish resources must be exactly {{{LKS_IOT_TOPIC!r}}}; "
        f"got {sorted(all_resources)}"
    )


# ── IAM: lks-vehicle-state ─────────────────────────────────────────────────

LKS_STATE_TABLE = (
    f"arn:aws:dynamodb:{REGION}:{ACCOUNT}:table/cms-{STAGE}-lks-vehicle-state"
)


def test_lks_vehicle_state_get_item_allowed(policy_statements: list[dict]) -> None:
    """dynamodb:GetItem on cms-test-lks-vehicle-state must be present."""
    matching = [
        s for s in policy_statements
        if s.get("Effect") == "Allow"
        and "dynamodb:GetItem" in _as_list(s.get("Action"))
        and LKS_STATE_TABLE in _resources(s)
    ]
    assert matching, (
        f"No Allow/dynamodb:GetItem for {LKS_STATE_TABLE!r}.\n"
        f"All statements: {policy_statements}"
    )


def test_lks_vehicle_state_update_item_allowed(policy_statements: list[dict]) -> None:
    """dynamodb:UpdateItem on cms-test-lks-vehicle-state must be present."""
    matching = [
        s for s in policy_statements
        if s.get("Effect") == "Allow"
        and "dynamodb:UpdateItem" in _as_list(s.get("Action"))
        and LKS_STATE_TABLE in _resources(s)
    ]
    assert matching, (
        f"No Allow/dynamodb:UpdateItem for {LKS_STATE_TABLE!r}.\n"
        f"All statements: {policy_statements}"
    )


def test_lks_vehicle_state_no_put_item(policy_statements: list[dict]) -> None:
    """dynamodb:PutItem must NOT be granted on lks-vehicle-state.
    Mutation caught: add PutItem to the statement — test fails.
    """
    forbidden = [
        s for s in policy_statements
        if s.get("Effect") == "Allow"
        and "dynamodb:PutItem" in _as_list(s.get("Action"))
        and LKS_STATE_TABLE in _resources(s)
    ]
    assert not forbidden, (
        f"dynamodb:PutItem must NOT be granted on lks-vehicle-state; found: {forbidden}"
    )


def test_lks_vehicle_state_resource_is_not_wildcard(policy_statements: list[dict]) -> None:
    """DynamoDB grants for lks-vehicle-state must be scoped, not '*'.
    Mutation caught: Resource "*" — test fails.
    """
    for s in policy_statements:
        actions = _as_list(s.get("Action"))
        if s.get("Effect") == "Allow" and any(
            a in actions for a in ("dynamodb:GetItem", "dynamodb:UpdateItem")
        ):
            if LKS_STATE_TABLE in _resources(s):
                assert "*" not in _resources(s), (
                    f"lks-vehicle-state grant must not use Resource '*'; found: {s}"
                )


def test_lks_vehicle_state_actions_exact(policy_statements: list[dict]) -> None:
    """lks-vehicle-state has EXACTLY {GetItem, UpdateItem} — no extra actions.

    Mutation F-4 caught: adding DeleteItem to the statement means the collected
    action set is {GetItem, UpdateItem, DeleteItem}, which != expected, so this
    test fails.
    """
    table_actions: set[str] = set()
    for s in policy_statements:
        if s.get("Effect") == "Allow" and LKS_STATE_TABLE in _resources(s):
            table_actions.update(_as_list(s.get("Action", [])))
    expected = {"dynamodb:GetItem", "dynamodb:UpdateItem"}
    assert table_actions == expected, (
        f"lks-vehicle-state actions must be exactly {sorted(expected)}; "
        f"got {sorted(table_actions)}"
    )


LKS_TEMPLATES_TABLE = (
    f"arn:aws:dynamodb:{REGION}:{ACCOUNT}:table/cms-{STAGE}-state-templates"
)
LKS_TEMPLATES_INDEX = (
    f"arn:aws:dynamodb:{REGION}:{ACCOUNT}:table/cms-{STAGE}-state-templates/index/vin-index"
)


def test_state_templates_read_actions_on_table(policy_statements: list[dict]) -> None:
    """GetItem and Scan must be granted on the state-templates base table.

    After splitting statements per resource (B-S1), Query lives on vin-index only.
    """
    table_stmts = [
        s for s in policy_statements
        if s.get("Effect") == "Allow"
        and LKS_TEMPLATES_TABLE in _resources(s)
    ]
    assert table_stmts, (
        f"No statement found for {LKS_TEMPLATES_TABLE!r}.\n"
        f"All statements: {policy_statements}"
    )
    all_actions: set[str] = set()
    for s in table_stmts:
        all_actions.update(_as_list(s.get("Action", [])))
    for required in ("dynamodb:GetItem", "dynamodb:Scan"):
        assert required in all_actions, (
            f"{required} not found in grants for state-templates table. "
            f"Actions seen: {sorted(all_actions)}"
        )


def test_state_templates_table_actions_exact(policy_statements: list[dict]) -> None:
    """state-templates table statement has EXACTLY {Scan, GetItem} — no extras.

    Mutation F-5 caught: adding PutItem makes the collected action set a superset of
    {Scan, GetItem}, so the equality check fails.
    """
    table_actions: set[str] = set()
    for s in policy_statements:
        if s.get("Effect") == "Allow" and LKS_TEMPLATES_TABLE in _resources(s):
            table_actions.update(_as_list(s.get("Action", [])))
    expected = {"dynamodb:Scan", "dynamodb:GetItem"}
    assert table_actions == expected, (
        f"state-templates table actions must be exactly {sorted(expected)}; "
        f"got {sorted(table_actions)}"
    )


def test_state_templates_vin_index_actions_exact(policy_statements: list[dict]) -> None:
    """vin-index statement has EXACTLY {Query} — Scan/GetItem must not be present.

    After splitting, Query is the only action on the index; Scan and GetItem belong
    to the base table statement.
    """
    index_actions: set[str] = set()
    for s in policy_statements:
        if s.get("Effect") == "Allow" and LKS_TEMPLATES_INDEX in _resources(s):
            index_actions.update(_as_list(s.get("Action", [])))
    assert index_actions, (
        f"No Allow statement found for {LKS_TEMPLATES_INDEX!r}.\n"
        f"All statements: {policy_statements}"
    )
    expected = {"dynamodb:Query"}
    assert index_actions == expected, (
        f"vin-index actions must be exactly {sorted(expected)}; "
        f"got {sorted(index_actions)}"
    )


def test_state_templates_no_wildcard_resource(policy_statements: list[dict]) -> None:
    """State-templates grants must not use Resource '*'.

    Mutation F-6 caught: adding '*' to the state-templates or vin-index resource list
    makes this test fail.
    """
    for s in policy_statements:
        actions = _as_list(s.get("Action", []))
        if s.get("Effect") != "Allow":
            continue
        # Check any statement that touches the state-templates table or index
        resources = _resources(s)
        if any(
            LKS_TEMPLATES_TABLE in r or "state-templates" in r
            for r in resources
        ):
            assert "*" not in resources, (
                f"state-templates grant must not use Resource '*'; found: {s}"
            )


def test_state_templates_vin_index_covered(policy_statements: list[dict]) -> None:
    """The vin-index on state-templates must have at least one Allow statement."""
    matching = [
        s for s in policy_statements
        if s.get("Effect") == "Allow"
        and LKS_TEMPLATES_INDEX in _resources(s)
    ]
    assert matching, (
        f"No Allow statement covering {LKS_TEMPLATES_INDEX!r}.\n"
        f"All statements: {policy_statements}"
    )


# ── Property map ───────────────────────────────────────────────────────────

def test_lks_sync_enabled_is_false(property_map: dict) -> None:
    """lks.sync.enabled must be 'false' (feature-flagged off by default).
    Mutation caught: set to 'true' — test fails.
    """
    assert "lks.sync.enabled" in property_map, (
        f"lks.sync.enabled missing from property map.\nKeys present: {sorted(property_map)}"
    )
    assert property_map["lks.sync.enabled"] == "false", (
        f"lks.sync.enabled must be 'false' (feature flag off); "
        f"got {property_map['lks.sync.enabled']!r}"
    )


def test_lks_templates_table_property(property_map: dict) -> None:
    """lks.templates.table must name the state-templates table."""
    assert "lks.templates.table" in property_map, (
        f"lks.templates.table missing from property map.\nKeys present: {sorted(property_map)}"
    )
    expected = f"cms-{STAGE}-state-templates"
    assert property_map["lks.templates.table"] == expected, (
        f"lks.templates.table wrong; expected {expected!r}, "
        f"got {property_map['lks.templates.table']!r}"
    )


def test_lks_vehicle_state_table_property(property_map: dict) -> None:
    """lks.vehicle.state.table must name the lks-vehicle-state table."""
    assert "lks.vehicle.state.table" in property_map, (
        f"lks.vehicle.state.table missing from property map.\nKeys present: {sorted(property_map)}"
    )
    expected = f"cms-{STAGE}-lks-vehicle-state"
    assert property_map["lks.vehicle.state.table"] == expected, (
        f"lks.vehicle.state.table wrong; expected {expected!r}, "
        f"got {property_map['lks.vehicle.state.table']!r}"
    )


# ── Per-statement resource-exact tests (FG3.8a, C1) ──────────────────────
# Each LKS statement is identified by its Sid and asserts BOTH the action
# set AND the resource set exactly.  This catches F-8..F-11, which each
# add a wider resource ARN alongside the correct one (the action-union tests
# above cannot catch these because the correct ARN is still present).

def _stmt_by_sid(statements: list[dict], sid: str) -> dict | None:
    for s in statements:
        if s.get("Sid") == sid:
            return s
    return None


def test_lks_iot_publish_config_exact(policy_statements: list[dict]) -> None:
    """LksIotPublishConfig: actions == {iot:Publish} AND resources == {LKS_IOT_TOPIC}.

    Mutation F-7 (and broader publish widening) caught: any extra resource or
    action widens the IoT publish scope beyond the per-vehicle LKS config topic.
    """
    stmt = _stmt_by_sid(policy_statements, "LksIotPublishConfig")
    assert stmt is not None, "LksIotPublishConfig statement not found in FlinkCampaignSyncAccess policy"
    actions = set(_as_list(stmt.get("Action", [])))
    resources = set(_resources(stmt))
    assert actions == {"iot:Publish"}, (
        f"LksIotPublishConfig actions must be exactly {{'iot:Publish'}}; got {sorted(actions)}"
    )
    assert resources == {LKS_IOT_TOPIC}, (
        f"LksIotPublishConfig resources must be exactly {{{LKS_IOT_TOPIC!r}}}; "
        f"got {sorted(resources)}"
    )


def test_lks_vehicle_state_exact(policy_statements: list[dict]) -> None:
    """LksVehicleStateReadWrite: actions == {GetItem, UpdateItem} AND resources == {LKS_STATE_TABLE}.

    Mutation F-9 caught: adding table/* as an extra resource beside the exact ARN
    makes the resource set a superset of {LKS_STATE_TABLE}, so this exact-equality
    check fails.
    """
    stmt = _stmt_by_sid(policy_statements, "LksVehicleStateReadWrite")
    assert stmt is not None, "LksVehicleStateReadWrite statement not found in FlinkCampaignSyncAccess policy"
    actions = set(_as_list(stmt.get("Action", [])))
    resources = set(_resources(stmt))
    assert actions == {"dynamodb:GetItem", "dynamodb:UpdateItem"}, (
        f"LksVehicleStateReadWrite actions must be exactly "
        f"{{'dynamodb:GetItem', 'dynamodb:UpdateItem'}}; got {sorted(actions)}"
    )
    assert resources == {LKS_STATE_TABLE}, (
        f"LksVehicleStateReadWrite resources must be exactly {{{LKS_STATE_TABLE!r}}}; "
        f"got {sorted(resources)}"
    )


def test_lks_state_templates_exact(policy_statements: list[dict]) -> None:
    """LksStateTemplatesRead: actions == {Scan, GetItem} AND resources == {LKS_TEMPLATES_TABLE}.

    Mutations F-8 and F-10 caught:
      F-8:  adding state-templates/index/* to the templates statement — resource set
            becomes a superset of {LKS_TEMPLATES_TABLE}, so equality fails.
      F-10: adding table/cms-{stage}-* to the templates statement — same failure.
    """
    stmt = _stmt_by_sid(policy_statements, "LksStateTemplatesRead")
    assert stmt is not None, "LksStateTemplatesRead statement not found in FlinkCampaignSyncAccess policy"
    actions = set(_as_list(stmt.get("Action", [])))
    resources = set(_resources(stmt))
    assert actions == {"dynamodb:Scan", "dynamodb:GetItem"}, (
        f"LksStateTemplatesRead actions must be exactly "
        f"{{'dynamodb:Scan', 'dynamodb:GetItem'}}; got {sorted(actions)}"
    )
    assert resources == {LKS_TEMPLATES_TABLE}, (
        f"LksStateTemplatesRead resources must be exactly {{{LKS_TEMPLATES_TABLE!r}}}; "
        f"got {sorted(resources)}"
    )


def test_lks_vin_index_exact(policy_statements: list[dict]) -> None:
    """LksVinIndexQuery: actions == {Query} AND resources == {LKS_TEMPLATES_INDEX}.

    Mutation F-11 caught: adding state-templates/index/* to the vin-index statement
    makes the resource set a superset of {LKS_TEMPLATES_INDEX}, so equality fails.
    """
    stmt = _stmt_by_sid(policy_statements, "LksVinIndexQuery")
    assert stmt is not None, "LksVinIndexQuery statement not found in FlinkCampaignSyncAccess policy"
    actions = set(_as_list(stmt.get("Action", [])))
    resources = set(_resources(stmt))
    assert actions == {"dynamodb:Query"}, (
        f"LksVinIndexQuery actions must be exactly {{'dynamodb:Query'}}; got {sorted(actions)}"
    )
    assert resources == {LKS_TEMPLATES_INDEX}, (
        f"LksVinIndexQuery resources must be exactly {{{LKS_TEMPLATES_INDEX!r}}}; "
        f"got {sorted(resources)}"
    )


# ── lks.sync.enabled from deployment/config/<stage>.env (T6.3) ─────────────
# Mutations caught (T6.3a): K1 property hard-coded "false" (stored-true synth test);
# K2 hard-coded "true" (absent-file tests, test_lks_sync_enabled_is_false); K3 `is not True`
# loosened to `is False` (absent tests); K4 key renamed (stored-true tests); K5 stage
# hard-coded to "staging" (test_flag_reads_its_own_stage_file); K6 staging.env sets the
# flag before § F (test_committed_configs_do_not_store_the_flag_yet); R1 region check
# removed, R2 missing AWS_REGION treated as a match, R3 stack passes its home region
# instead of self.region (the other-region tests); Q3 only the region's first segment
# compared (us-east-1 case); WA synth warning removed, WB warning on the wrong branch
# (the warning tests); R4 substring compare (test_shell_form_region_is_not_a_match).

import stacks._stage_config as stage_config  # noqa: E402
from stacks.fwe_telemetry_stack import (  # noqa: E402
    LKS_SYNC_ENABLED_KEY,
    lks_sync_enabled_property,
)

_REAL_CONFIG_DIR = Path(__file__).resolve().parents[2] / "config"
_HOME = "AWS_REGION=us-west-2\n"


@pytest.fixture
def config_dir(tmp_path, monkeypatch) -> Path:
    monkeypatch.setattr(stage_config, "CONFIG_DIR", tmp_path)
    return tmp_path


def _synth_stack(region: str) -> FweTelemetryStack:
    return FweTelemetryStack(
        App(), f"cms-{STAGE}-fwe-telemetry",
        env=Environment(account=ACCOUNT, region=region),
    )


def _lks_warnings(stack: FweTelemetryStack) -> list:
    from aws_cdk.assertions import Annotations as AssertAnnotations, Match
    return AssertAnnotations.from_stack(stack).find_warning(
        "*", Match.string_like_regexp("LKS_SYNC_ENABLED=true, but lks.sync.enabled is false"))


def _synth_property(region: str) -> str:
    stack = _synth_stack(region)
    apps = Template.from_stack(stack).find_resources("AWS::KinesisAnalyticsV2::Application")
    maps = [
        r["Properties"]["ApplicationConfiguration"]["EnvironmentProperties"]
        ["PropertyGroups"][0]["PropertyMap"]
        for r in apps.values()
        if "campaign-sync" in str(r.get("Properties", {}).get("ApplicationName", ""))
    ]
    assert len(maps) == 1, maps
    return maps[0]["lks.sync.enabled"]


def test_flag_key_name() -> None:
    assert LKS_SYNC_ENABLED_KEY == "LKS_SYNC_ENABLED"


def test_flag_false_without_config_file(config_dir: Path) -> None:
    assert lks_sync_enabled_property("staging", "us-west-2") == "false"


def test_flag_false_without_key(config_dir: Path) -> None:
    (config_dir / "staging.env").write_text(f"DEPLOYMENT_STAGE=staging\n{_HOME}OTHER_FLAG=true\n")
    assert lks_sync_enabled_property("staging", "us-west-2") == "false"


@pytest.mark.parametrize("line", [
    "LKS_SYNC_ENABLED=true",
    "export LKS_SYNC_ENABLED=TRUE",
    'LKS_SYNC_ENABLED="true"',
])
def test_flag_true_when_stored_true_in_home_region(config_dir: Path, line: str) -> None:
    (config_dir / "staging.env").write_text(f"DEPLOYMENT_STAGE=staging\n{_HOME}{line}\n")
    assert lks_sync_enabled_property("staging", "us-west-2") == "true"


def test_flag_false_when_stored_false(config_dir: Path) -> None:
    (config_dir / "staging.env").write_text(f"{_HOME}LKS_SYNC_ENABLED=true\nLKS_SYNC_ENABLED=false\n")
    assert lks_sync_enabled_property("staging", "us-west-2") == "false"  # last assignment wins


def test_flag_false_in_another_region(config_dir: Path) -> None:
    """The clean-deploy harness deploys stage `staging` in ap-northeast-1 without the LKS
    stack; the stored flag must not turn sync on there."""
    (config_dir / "staging.env").write_text(f"{_HOME}LKS_SYNC_ENABLED=true\n")
    assert lks_sync_enabled_property("staging", "ap-northeast-1") == "false"
    assert lks_sync_enabled_property("staging", "us-east-1") == "false"  # same first segment
    assert lks_sync_enabled_property("staging", "us-west-1") == "false"
    assert lks_sync_enabled_property("staging", "us-west-2") == "true"


def test_flag_false_without_home_region(config_dir: Path) -> None:
    (config_dir / "staging.env").write_text("LKS_SYNC_ENABLED=true\n")
    assert lks_sync_enabled_property("staging", "us-west-2") == "false"


def test_flag_reads_its_own_stage_file(config_dir: Path) -> None:
    (config_dir / "staging.env").write_text(f"{_HOME}LKS_SYNC_ENABLED=true\n")
    (config_dir / "prod.env").write_text("AWS_REGION=us-east-1\nLKS_SYNC_ENABLED=false\n")
    assert lks_sync_enabled_property("staging", "us-west-2") == "true"
    assert lks_sync_enabled_property("prod", "us-east-1") == "false"
    assert lks_sync_enabled_property("other", "us-west-2") == "false"


@pytest.mark.parametrize("value", ["yes", "1", "on", ""])
def test_flag_refuses_other_values(config_dir: Path, value: str) -> None:
    (config_dir / "staging.env").write_text(f"{_HOME}LKS_SYNC_ENABLED={value}\n")
    with pytest.raises(ValueError, match="LKS_SYNC_ENABLED must be true or false"):
        lks_sync_enabled_property("staging", "us-west-2")


def test_synth_with_stored_true_sets_property_true(config_dir: Path) -> None:
    """The property map takes the stored value (not a constant) in the home region."""
    (config_dir / f"{STAGE}.env").write_text(f"{_HOME}LKS_SYNC_ENABLED=true\n")
    assert _synth_property("us-west-2") == "true"


def test_synth_in_another_region_keeps_property_false(config_dir: Path) -> None:
    """The stack passes its own region, not the file's."""
    (config_dir / f"{STAGE}.env").write_text(f"{_HOME}LKS_SYNC_ENABLED=true\n")
    assert _synth_property("ap-northeast-1") == "false"


def test_synth_refuses_bad_stored_value(config_dir: Path) -> None:
    (config_dir / f"{STAGE}.env").write_text(f"{_HOME}LKS_SYNC_ENABLED=yes\n")
    with pytest.raises(ValueError, match="LKS_SYNC_ENABLED"):
        FweTelemetryStack(
            App(), f"cms-{STAGE}-fwe-telemetry",
            env=Environment(account=ACCOUNT, region=REGION),
        )


def test_committed_configs_store_the_flag_for_staging_only(monkeypatch) -> None:
    """T6.3b (after spec § F passed, 2026-12-04): deployment/config/staging.env stores
    LKS_SYNC_ENABLED=true, so a later fleetwise deploy keeps LKS sync on; prod stores
    nothing. The stack reads config/<stage>.env for the stage in its construct ID;
    clean-deploy runs use stage `staging` in another region, covered by
    test_flag_false_in_another_region."""
    monkeypatch.setattr(stage_config, "CONFIG_DIR", _REAL_CONFIG_DIR)
    assert stage_config.read_stage_bool("staging", LKS_SYNC_ENABLED_KEY) is True
    assert stage_config.read_stage_setting("prod", LKS_SYNC_ENABLED_KEY) is None
    # The property itself, which also needs staging.env's plain AWS_REGION line (review g6g7 cycle 1 W5:
    # a shell-form or deleted AWS_REGION line left the flag stored but the property "false").
    assert lks_sync_enabled_property("staging", "us-west-2") == "true"


def test_synth_warns_when_stored_flag_is_not_applied(config_dir: Path) -> None:
    """Stored on, synthesized off (another region, or no AWS_REGION) names the reason."""
    (config_dir / f"{STAGE}.env").write_text(f"{_HOME}LKS_SYNC_ENABLED=true\n")
    warnings = _lks_warnings(_synth_stack("ap-northeast-1"))
    assert len(warnings) == 1, warnings
    msg = str(warnings[0].entry.data)
    assert "'us-west-2'" in msg and "'ap-northeast-1'" in msg, msg
    (config_dir / f"{STAGE}.env").write_text("LKS_SYNC_ENABLED=true\n")
    assert len(_lks_warnings(_synth_stack("us-west-2"))) == 1


def test_synth_no_warning_when_applied_or_not_stored(config_dir: Path) -> None:
    (config_dir / f"{STAGE}.env").write_text(f"{_HOME}LKS_SYNC_ENABLED=true\n")
    assert _lks_warnings(_synth_stack("us-west-2")) == []
    (config_dir / f"{STAGE}.env").write_text(f"{_HOME}LKS_SYNC_ENABLED=false\n")
    assert _lks_warnings(_synth_stack("ap-northeast-1")) == []


def test_shell_form_region_is_not_a_match(config_dir: Path) -> None:
    """clean-deploy.env's form: read_stage_setting returns it as written, so it never
    equals a region; the flag stays off and the synth warns (cycle 3 S5, mutant R4)."""
    (config_dir / f"{STAGE}.env").write_text(
        "export AWS_REGION=\"${AWS_REGION:-us-west-2}\"\nLKS_SYNC_ENABLED=true\n")
    assert lks_sync_enabled_property(STAGE, "us-west-2") == "false"
    stack = _synth_stack("us-west-2")
    assert len(_lks_warnings(stack)) == 1
