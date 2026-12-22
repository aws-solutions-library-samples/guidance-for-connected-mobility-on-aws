"""Teardown safety: export check before anything destructive, fast fail on a canceled delete, sweep gating, stage rules.

Spec: .kiro/specs/2026-12-16-teardown-safety-and-cdk-lock/spec.md (part A). boto3 is mocked; no AWS call is made.
Run: cd deployment && .venv/bin/python -m pytest scripts/test_teardown_safety.py -q
"""

from __future__ import annotations

import os
import sys
from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import ClientError

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import teardown_region  # noqa: E402
import teardown_region_force as force  # noqa: E402


def _err(message: str, code: str = "ValidationError") -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": message}}, "op")


@pytest.fixture(autouse=True)
def _not_the_owner_region():
    """These tests run as a consumer Region; the owner-Region refusal is tested in test_teardown_owner_scope.py."""
    with patch.object(force, "owner_region_check", return_value=(None, False)):
        yield


def _not_imported(export: str) -> ClientError:
    return _err(f"Export '{export}' is not imported by any stack.")


def _cf(stacks: dict[str, dict], imports: dict[str, object] | None = None) -> MagicMock:
    """A CloudFormation client fake. `stacks`: name -> {"status", "exports"}. `imports`: export -> list of importer
    names, a list of pages (list of lists), or an exception to raise."""
    imports = imports or {}
    cf = MagicMock()
    cf.meta.region_name = "ap-northeast-1"

    def describe_stacks(StackName):
        if StackName not in stacks:
            raise _err(f"Stack with id {StackName} does not exist")
        st = stacks[StackName]
        outputs = [{"OutputKey": f"O{i}", "OutputValue": "v", "ExportName": e} for i, e in enumerate(st.get("exports", []))]
        outputs.append({"OutputKey": "NoExport", "OutputValue": "v"})
        return {"Stacks": [{"StackName": StackName, "StackStatus": st.get("status", "UPDATE_COMPLETE"), "Outputs": outputs}]}

    def list_imports(ExportName, NextToken=None):
        val = imports.get(ExportName, _not_imported(ExportName))
        if isinstance(val, Exception):
            raise val
        pages = val if val and isinstance(val[0], list) else [val]
        idx = int(NextToken) if NextToken else 0
        resp = {"Imports": pages[idx]}
        if idx + 1 < len(pages):
            resp["NextToken"] = str(idx + 1)
        return resp

    cf.describe_stacks.side_effect = describe_stacks
    cf.list_imports.side_effect = list_imports
    return cf


# ---------------------------------------------------------------- stack_importers
def test_importers_none_when_every_export_is_not_imported():
    cf = _cf({"cms-test-iot": {"exports": ["cms-test-iot-a", "cms-test-iot-b"]}})
    assert force.stack_importers(cf, "cms-test-iot") == ([], None)
    assert cf.list_imports.call_count == 2


def test_importers_follow_next_token_across_pages():
    cf = _cf({"cms-test-ui": {"exports": ["cms-test-ui-user-pool-arn"]}},
             {"cms-test-ui-user-pool-arn": [["cms-test-commands"], ["cms-test-data-processing"]]})
    assert force.stack_importers(cf, "cms-test-ui") == (["cms-test-commands", "cms-test-data-processing"], None)


def test_importers_other_error_fails_closed():
    cf = _cf({"cms-test-ui": {"exports": ["x"]}}, {"x": _err("Rate exceeded", "Throttling")})
    importers, error = force.stack_importers(cf, "cms-test-ui")
    assert error and "Rate exceeded" in error


def test_importers_missing_stack_is_no_importers():
    assert force.stack_importers(_cf({}), "cms-test-gone") == ([], None)


# ---------------------------------------------------------------- delete_stack_with_retry
_DESTRUCTIVE = ("empty_buckets_in_stack", "disable_ddb_deletion_protection", "iot_prep", "msk_prep")


def _patched_destructive():
    return [patch.object(force, name) for name in _DESTRUCTIVE]


@pytest.mark.parametrize("imports", [
    {"cms-test-ui-user-pool-arn": ["cms-test-data-processing"]},
    {"cms-test-ui-user-pool-arn": _err("Access denied", "AccessDenied")},
])
def test_imported_or_unchecked_stack_gets_no_preflight_and_no_delete(imports):
    cf = _cf({"cms-test-ui": {"exports": ["cms-test-ui-user-pool-arn"]}}, imports)
    patches = _patched_destructive()
    mocks = [p.start() for p in patches]
    try:
        assert force.delete_stack_with_retry(cf, "ap-northeast-1", "test", "cms-test-ui", dry_run=False) is False
    finally:
        for p in patches:
            p.stop()
    for m in mocks:
        m.assert_not_called()
    cf.delete_stack.assert_not_called()


def test_dry_run_ignores_importers_deleted_earlier_in_the_run_only():
    cf = _cf({"cms-test-ui": {"exports": ["e"]}}, {"e": ["cms-test-data-processing", "cms-test-subscriptions"]})
    with patch.object(force, "empty_buckets_in_stack"), patch.object(force, "disable_ddb_deletion_protection"):
        assert force.delete_stack_with_retry(cf, "r", "test", "cms-test-ui", True,
                                             frozenset({"cms-test-data-processing"})) is False
        assert force.delete_stack_with_retry(cf, "r", "test", "cms-test-ui", True,
                                             frozenset({"cms-test-data-processing", "cms-test-subscriptions"})) is True
    cf.delete_stack.assert_not_called()


def test_unimported_stack_runs_preflight_then_delete():
    cf = _cf({"cms-test-iot": {"exports": ["a"]}})
    order = []
    with patch.object(force, "empty_buckets_in_stack", side_effect=lambda *a, **k: order.append("buckets") or True), \
         patch.object(force, "disable_ddb_deletion_protection", side_effect=lambda *a: order.append("ddb")), \
         patch.object(force, "iot_prep", side_effect=lambda *a: order.append("iot")), \
         patch.object(force, "_wait_for_stack_delete", return_value="deleted"):
        cf.delete_stack.side_effect = lambda **k: order.append("delete")
        assert force.delete_stack_with_retry(cf, "r", "test", "cms-test-iot", dry_run=False) is True
    assert order == ["buckets", "ddb", "iot", "delete"]
    assert cf.list_imports.called


@pytest.mark.parametrize("flag", [False, True])
def test_stack_delete_forwards_the_ota_audit_flag_to_the_bucket_step(flag):
    """PO 2026-12-16 Q2: the OTA audit-trail bucket is kept unless --delete-ota-audit-trail; the flag must reach it."""
    cf = _cf({"cms-test-ota": {"exports": []}})
    with patch.object(force, "empty_buckets_in_stack", return_value=True) as buckets, \
         patch.object(force, "disable_ddb_deletion_protection"), \
         patch.object(force, "_wait_for_stack_delete", return_value="deleted"):
        assert force.delete_stack_with_retry(cf, "r", "test", "cms-test-ota", dry_run=False,
                                             delete_ota_audit=flag) is True
    assert buckets.call_args.kwargs == {"delete_ota_audit": flag}


def test_canceled_delete_fails_without_retain_retry():
    cf = _cf({"cms-test-ui": {"exports": []}})
    cf.describe_stack_events.return_value = {"StackEvents": [
        {"ResourceType": "AWS::CloudFormation::Stack", "ResourceStatus": "UPDATE_COMPLETE",
         "ResourceStatusReason": "Delete canceled. Cannot delete export x as it is in use by y."},
        {"ResourceType": "AWS::S3::Bucket", "ResourceStatus": "DELETE_FAILED", "LogicalResourceId": "Old"},
    ]}
    with patch.object(force, "empty_buckets_in_stack"), patch.object(force, "disable_ddb_deletion_protection"), \
         patch.object(force, "_wait_for_stack_delete", return_value="canceled"):
        assert force.delete_stack_with_retry(cf, "r", "test", "cms-test-ui", dry_run=False) is False
    assert cf.delete_stack.call_count == 1  # no RetainResources retry


# ---------------------------------------------------------------- _wait_for_stack_delete
class _Clock:
    def __init__(self):
        self.t = 1000.0

    def time(self):
        return self.t

    def sleep(self, s):
        self.t += s


def _wait(statuses, timeout=3600):
    clock = _Clock()
    seq = iter(statuses)
    with patch.object(force, "stack_exists", side_effect=lambda cf, n: next(seq)), \
         patch.object(force.time, "time", clock.time), patch.object(force.time, "sleep", clock.sleep):
        out = force._wait_for_stack_delete(MagicMock(), "cms-test-ui", timeout)
    return out, clock.t - 1000.0


def test_wait_canceled_after_in_progress_returns_at_once():
    out, elapsed = _wait(["DELETE_IN_PROGRESS", "UPDATE_COMPLETE"])
    assert out == "canceled" and elapsed <= force.STACK_POLL_SECS


def test_wait_canceled_without_seeing_in_progress_after_grace_not_timeout():
    out, elapsed = _wait(["UPDATE_COMPLETE"] * 1000)
    assert out == "canceled"
    assert force.STACK_CANCEL_GRACE_SECS <= elapsed < force.STACK_CANCEL_GRACE_SECS + 2 * force.STACK_POLL_SECS


def test_wait_brief_old_status_then_progress_then_gone_is_deleted():
    out, _ = _wait(["UPDATE_COMPLETE", "DELETE_IN_PROGRESS", "DELETE_IN_PROGRESS", None])
    assert out == "deleted"


def test_wait_stale_delete_failed_right_after_retry_keeps_waiting():
    out, _ = _wait(["DELETE_FAILED", "DELETE_IN_PROGRESS", None])
    assert out == "deleted"


def test_wait_survives_a_throttled_describe():
    clock = _Clock()
    seq = iter([_err("Rate exceeded", "Throttling"), "DELETE_IN_PROGRESS", None])

    def fake(cf, n):
        v = next(seq)
        if isinstance(v, Exception):
            raise v
        return v

    with patch.object(force, "stack_exists", side_effect=fake), \
         patch.object(force.time, "time", clock.time), patch.object(force.time, "sleep", clock.sleep):
        assert force._wait_for_stack_delete(MagicMock(), "cms-test-ui", 3600) == "deleted"


def test_wait_delete_failed_and_timeout():
    assert _wait(["DELETE_IN_PROGRESS", "DELETE_FAILED"])[0] == "failed"
    assert _wait(["DELETE_IN_PROGRESS"] * 1000, timeout=100)[0] == "timeout"


# ---------------------------------------------------------------- stage rules
@pytest.mark.parametrize("argv", [
    ["--region", "ap-northeast-1"],
    ["--region", "ap-northeast-1", "--stage", "prod"],
    ["--region", "ap-northeast-1", "--stage", "staging-x"],
    ["--region", "ap-northeast-1", "--stage", ""],
])
@pytest.mark.parametrize("module", [force, teardown_region])
def test_stage_required_and_prod_refused_before_any_aws_call(module, argv, capsys):
    # The patches only make a broken guard fail fast instead of polling; the assertion is on boto3.client.
    with patch.object(sys, "argv", ["prog", *argv]), patch.object(module.boto3, "client") as client, \
         patch.object(force, "delete_bedrock_agents"), patch.object(force, "stop_flink_apps"), \
         patch.object(force, "delete_tier", return_value=False), patch("builtins.input", return_value="no"), \
         pytest.raises(SystemExit) as exc:
        module.main()
        raise SystemExit("main returned")  # a broken guard returns normally
    assert exc.value.code == 2
    client.assert_not_called()
    if "--stage" not in argv:
        assert "--stage is required" in capsys.readouterr().err


@pytest.mark.parametrize("stage", ["test", "dev", "staging", "local"])
def test_known_non_prod_stages_pass(stage):
    assert force.validate_stage(stage) is None


# ---------------------------------------------------------------- sweep gating (force)
@pytest.mark.parametrize("tier_ok,unlisted,swept", [
    (True, [], True),
    (False, [], False),
    (True, ["cms-test-lks"], False),  # a stack no tier covers still owns cms-test-* tables / log groups
])
def test_sweeps_only_after_every_tier_succeeded_and_no_unlisted_stack(tier_ok, unlisted, swept, capsys):
    argv = ["prog", "--region", "ap-northeast-1", "--stage", "test", "--skip-bedrock", "--skip-iam-role"]
    with patch.object(sys, "argv", argv), patch.object(force.boto3, "client"), \
         patch.object(force, "unlisted_stacks", return_value=unlisted), patch.object(force, "stop_flink_apps"), \
         patch.object(force, "unlisted_stacks_checked", return_value=(unlisted, None)), \
         patch.object(force, "delete_tier", return_value=tier_ok), \
         patch.object(force, "delete_orphaned_log_groups") as logs, \
         patch.object(force, "delete_orphaned_ddb_tables") as sweep:
        rc = force.main()
    assert rc == (0 if tier_ok else 1)
    assert sweep.called is swept and logs.called is swept
    out = capsys.readouterr().out
    if unlisted:
        assert "Not deleted by this script (no tier): ['cms-test-lks']" in out


def test_main_does_not_stop_flink_apps_up_front():
    argv = ["prog", "--region", "ap-northeast-1", "--stage", "test", "--skip-bedrock", "--skip-iam-role"]
    with patch.object(sys, "argv", argv), patch.object(force.boto3, "client"), \
         patch.object(force, "unlisted_stacks", return_value=[]), \
         patch.object(force, "stop_flink_apps") as stop, patch.object(force, "delete_tier", return_value=False):
        force.main()
    stop.assert_not_called()


def _with_apps(cf, apps_by_stack):
    def paginate(StackName):
        return [{"StackResourceSummaries": [
            {"ResourceType": "AWS::KinesisAnalyticsV2::Application", "PhysicalResourceId": n}
            for n in apps_by_stack.get(StackName, [])] + [{"ResourceType": "AWS::S3::Bucket", "PhysicalResourceId": "b"}]}]
    cf.get_paginator.return_value.paginate.side_effect = paginate
    return cf


@pytest.mark.parametrize("stack,apps", [
    ("cms-test-flink", ["cms-test-flink-trip"]),
    ("cms-test-fleetwise", ["cms-test-flink-campaign-sync-processor"]),  # owned by fleetwise, not flink
    ("cms-test-ota", ["cms-test-ota-status", "cms-test-ota-sync"]),
])
def test_a_stacks_own_flink_apps_stopped_only_after_it_passes_its_check(stack, apps):
    for imported in (True, False):
        cf = _with_apps(_cf({stack: {"exports": ["e"]}}, {"e": ["cms-test-x"]} if imported else {}), {stack: apps})
        with patch.object(force, "stop_flink_apps") as stop, patch.object(force, "empty_buckets_in_stack"), \
             patch.object(force, "disable_ddb_deletion_protection"), \
             patch.object(force, "_wait_for_stack_delete", return_value="deleted"):
            force.delete_stack_with_retry(cf, "r", "test", stack, dry_run=False)
        if imported:
            stop.assert_not_called()
        else:
            stop.assert_called_once_with("r", set(apps), False)


def test_dry_run_tier_chain_passes_earlier_successes_forward():
    seen = []

    def fake_delete(cf, region, stage, name, dry_run, planned_before, **kw):
        seen.append((name, set(planned_before)))
        return True

    cf = MagicMock()
    with patch.object(force, "stack_exists", return_value="UPDATE_COMPLETE"), \
         patch.object(force, "delete_stack_with_retry", side_effect=fake_delete):
        deleted: set[str] = set()
        force.delete_tier(cf, "r", "test", ["iot", "data-processing"], True, deleted)
        force.delete_tier(cf, "r", "test", ["ui"], True, deleted)
    assert seen[-1] == ("cms-test-ui", {"cms-test-iot", "cms-test-data-processing"})


# ---------------------------------------------------------------- OTA + Flink + unlisted
def test_stop_flink_apps_stops_only_the_named_running_apps():
    ka = MagicMock()
    ka.list_applications.return_value = {"ApplicationSummaries": [
        {"ApplicationName": "cms-test-flink-trip", "ApplicationStatus": "RUNNING"},
        {"ApplicationName": "cms-test-ota-sync", "ApplicationStatus": "STARTING"},
        {"ApplicationName": "cms-test-flink-safety", "ApplicationStatus": "READY"},
        {"ApplicationName": "cms-test2-ota-sync", "ApplicationStatus": "RUNNING"},
    ]}
    with patch.object(force.boto3, "client", return_value=ka), patch.object(force.time, "sleep"):
        force.stop_flink_apps("r", {"cms-test-flink-trip", "cms-test-ota-sync", "cms-test-flink-safety"}, False)
        force.stop_flink_apps("r", set(), False)
    assert sorted(c.kwargs["ApplicationName"] for c in ka.stop_application.call_args_list) == [
        "cms-test-flink-trip", "cms-test-ota-sync"]
    assert ka.list_applications.call_count == 1  # empty set: no call


def test_stack_flink_app_names_reads_the_stacks_resources():
    cf = _with_apps(MagicMock(), {"cms-test-fleetwise": ["cms-test-flink-campaign-sync-processor"]})
    assert force.stack_flink_app_names(cf, "cms-test-fleetwise") == {"cms-test-flink-campaign-sync-processor"}


def test_unlisted_stacks_skip_nested_deleted_and_covered():
    cf = MagicMock()
    cf.get_paginator.return_value.paginate.return_value = [{"StackSummaries": [
        {"StackName": "cms-test-ui", "StackStatus": "UPDATE_COMPLETE"},
        {"StackName": "cms-test-ota", "StackStatus": "UPDATE_COMPLETE"},
        {"StackName": "cms-test-ota-AuditNested", "StackStatus": "UPDATE_COMPLETE", "ParentId": "arn:p"},
        {"StackName": "cms-test-subscriptions", "StackStatus": "CREATE_COMPLETE"},
        {"StackName": "cms-test-lks", "StackStatus": "DELETE_COMPLETE"},
        {"StackName": "cms-staging-cmp", "StackStatus": "CREATE_COMPLETE"},
    ]}]
    assert force.unlisted_stacks(cf, "test") == ["cms-test-subscriptions"]


# ---------------------------------------------------------------- teardown_region.py
def test_teardown_region_uses_the_force_tiers():
    seen = []
    argv = ["prog", "--region", "ap-northeast-1", "--stage", "test"]
    with patch.object(sys, "argv", argv), patch.object(teardown_region.boto3, "client"), \
         patch("builtins.input", return_value="ap-northeast-1"), \
         patch.object(force, "unlisted_stacks", return_value=[]), patch.object(force, "stop_flink_apps"), \
         patch.object(teardown_region, "delete_tier", side_effect=lambda cf, t, stage, **kw: seen.append(t) or True), \
         patch.object(teardown_region, "delete_orphaned_log_groups"), \
         patch.object(teardown_region, "delete_orphaned_tables"), \
         patch.object(teardown_region, "delete_orphaned_secrets"):
        teardown_region.main()
    assert seen == [[f"cms-test-{s}" for s in tier] for tier in force.TIERS]


def test_teardown_region_sweeps_nothing_when_a_tier_fails():
    argv = ["prog", "--region", "ap-northeast-1", "--stage", "test"]
    with patch.object(sys, "argv", argv), patch.object(teardown_region.boto3, "client"), \
         patch("builtins.input", return_value="ap-northeast-1"), \
         patch.object(force, "unlisted_stacks", return_value=[]), patch.object(force, "stop_flink_apps"), \
         patch.object(teardown_region, "delete_tier", return_value=False), \
         patch.object(teardown_region, "delete_orphaned_log_groups") as logs, \
         patch.object(teardown_region, "delete_orphaned_tables") as tables, \
         patch.object(teardown_region, "delete_orphaned_secrets") as secrets, \
         pytest.raises(SystemExit):
        teardown_region.main()
    logs.assert_not_called(); tables.assert_not_called(); secrets.assert_not_called()


def test_teardown_region_tier_checks_imports_before_emptying_buckets():
    cf = _cf({"cms-test-ui": {"exports": ["e"]}, "cms-test-iot": {"exports": []}},
             {"e": ["cms-test-data-processing"]})
    with patch.object(force, "empty_buckets_in_stack") as empty:
        assert teardown_region.delete_tier(cf, ["cms-test-ui", "cms-test-iot"]) is False
    empty.assert_not_called()
    cf.delete_stack.assert_not_called()


def test_teardown_region_dry_run_changes_nothing_and_names_importers(capsys):
    cf = _cf({"cms-test-ui": {"exports": ["e"]}, "cms-test-iot": {"exports": []}}, {"e": ["cms-test-subscriptions"]})
    argv = ["prog", "--region", "ap-northeast-1", "--stage", "test", "--dry-run"]
    with patch.object(sys, "argv", argv), patch.object(teardown_region.boto3, "client", return_value=cf), \
         patch.object(force, "unlisted_stacks", return_value=["cms-test-subscriptions"]), \
         patch("builtins.input") as ask, patch.object(force, "stop_flink_apps") as stop, \
         patch.object(teardown_region, "delete_tier") as tier, patch.object(force, "empty_buckets_in_stack") as empty, \
         patch.object(teardown_region, "delete_orphaned_log_groups") as logs, \
         patch.object(teardown_region, "delete_orphaned_tables") as tables, \
         patch.object(teardown_region, "delete_orphaned_secrets") as secrets:
        teardown_region.main()
    for m in (ask, stop, tier, empty, logs, tables, secrets, cf.delete_stack):
        m.assert_not_called()
    out = capsys.readouterr().out
    assert "cms-test-ui: UPDATE_COMPLETE; imported by ['cms-test-subscriptions']" in out
    assert "Not deleted by this script (no tier): ['cms-test-subscriptions']" in out


def test_teardown_region_sweeps_nothing_while_an_unlisted_stack_is_up():
    argv = ["prog", "--region", "ap-northeast-1", "--stage", "test"]
    with patch.object(sys, "argv", argv), patch.object(teardown_region.boto3, "client"), \
         patch("builtins.input", return_value="ap-northeast-1"), \
         patch.object(force, "unlisted_stacks", return_value=["cms-test-lks"]), \
         patch.object(force, "unlisted_stacks_checked", return_value=(["cms-test-lks"], None)), \
         patch.object(teardown_region, "delete_tier", return_value=True), \
         patch.object(teardown_region, "delete_orphaned_log_groups") as logs, \
         patch.object(teardown_region, "delete_orphaned_tables") as tables, \
         patch.object(teardown_region, "delete_orphaned_secrets") as secrets, \
         pytest.raises(SystemExit):
        teardown_region.main()
    logs.assert_not_called(); tables.assert_not_called(); secrets.assert_not_called()


def test_teardown_region_tier_stops_flink_apps_only_after_the_check():
    cf = _with_apps(_cf({"cms-test-flink": {"exports": ["e"]}}, {"e": ["cms-test-fleetwise"]}),
                    {"cms-test-flink": ["cms-test-flink-trip"]})
    with patch.object(force, "stop_flink_apps") as stop, patch.object(force, "empty_buckets_in_stack"):
        assert teardown_region.delete_tier(cf, ["cms-test-flink"], "test") is False
    stop.assert_not_called()
    cf = _with_apps(_cf({"cms-test-flink": {"exports": []}}), {"cms-test-flink": ["cms-test-flink-trip"]})
    with patch.object(force, "stop_flink_apps") as stop, patch.object(force, "empty_buckets_in_stack"), \
         patch.object(force, "_wait_for_stack_delete", return_value="deleted"):
        assert teardown_region.delete_tier(cf, ["cms-test-flink"], "test") is True
    stop.assert_called_once_with("ap-northeast-1", {"cms-test-flink-trip"}, False)


def test_unlisted_listing_error_is_an_error_not_an_empty_list():
    cf = MagicMock()
    cf.get_paginator.return_value.paginate.side_effect = _err("Rate exceeded", "Throttling")
    found, error = force.unlisted_stacks_checked(cf, "test")
    assert found == [] and error and "Rate exceeded" in error


def test_sweeps_skipped_when_the_stage_stacks_cannot_be_listed():
    """review c2 C1: a throttled or denied ListStacks must close the sweep gate in both scripts."""
    cf = MagicMock()
    cf.get_paginator.return_value.paginate.side_effect = _err("denied", "AccessDenied")
    argv = ["prog", "--region", "ap-northeast-1", "--stage", "test", "--skip-bedrock", "--skip-iam-role"]
    with patch.object(sys, "argv", argv), patch.object(force.boto3, "client", return_value=cf), \
         patch.object(force, "delete_tier", return_value=True), \
         patch.object(force, "delete_orphaned_log_groups") as logs, \
         patch.object(force, "delete_orphaned_ddb_tables") as tables, \
         patch.object(force, "delete_legacy_bedrock_role") as role:
        assert force.main() == 1
    logs.assert_not_called(); tables.assert_not_called(); role.assert_not_called()
    argv = ["prog", "--region", "ap-northeast-1", "--stage", "test"]
    with patch.object(sys, "argv", argv), patch.object(teardown_region.boto3, "client", return_value=cf), \
         patch("builtins.input", return_value="ap-northeast-1"), \
         patch.object(teardown_region, "delete_tier", return_value=True), \
         patch.object(teardown_region, "delete_orphaned_log_groups") as logs, \
         patch.object(teardown_region, "delete_orphaned_tables") as tables, \
         patch.object(teardown_region, "delete_orphaned_secrets") as secrets, \
         pytest.raises(SystemExit):
        teardown_region.main()
    logs.assert_not_called(); tables.assert_not_called(); secrets.assert_not_called()


# ---------------------------------------------------------------- ECS tasks (issue 2026-12-16-teardown-leaves-sim-cluster-with-running-tasks)
def _with_clusters(cf, clusters_by_stack, list_error=None):
    def paginate(StackName):
        if list_error:
            raise list_error
        return [{"StackResourceSummaries": [
            {"ResourceType": "AWS::ECS::Cluster", "LogicalResourceId": f"L{n}", "PhysicalResourceId": n}
            for n in clusters_by_stack.get(StackName, [])]
            + [{"ResourceType": "AWS::ECS::TaskDefinition", "LogicalResourceId": "TD", "PhysicalResourceId": "td"}]}]
    cf.get_paginator.return_value.paginate.side_effect = paginate
    return cf


def _ecs(running, stopping=None, list_error=None, stop_error=None, wait_error=None):
    """running/stopping: cluster -> task ARNs by desired status (each served in two pages)."""
    stopping = stopping or {}
    ecs = MagicMock()

    def get_paginator(op):
        assert op == "list_tasks"
        pag = MagicMock()

        def paginate(cluster, desiredStatus):
            if list_error:
                raise list_error
            arns = {"RUNNING": running, "STOPPED": stopping}[desiredStatus].get(cluster, [])
            return [{"taskArns": arns[:2]}, {"taskArns": arns[2:]}]
        pag.paginate.side_effect = paginate
        return pag

    ecs.get_paginator.side_effect = get_paginator
    if stop_error:
        ecs.stop_task.side_effect = stop_error
    waiter = MagicMock()
    if wait_error:
        waiter.wait.side_effect = wait_error
    ecs.get_waiter.return_value = waiter
    return ecs


def test_stack_ecs_cluster_names_reads_the_stacks_resources():
    cf = _with_clusters(MagicMock(), {"cms-test-simulation": ["cms-test-simulation"]})
    assert force.stack_ecs_cluster_names(cf, "cms-test-simulation") == {"cms-test-simulation"}
    assert force.stack_ecs_cluster_names(cf, "cms-test-ui") == set()


def test_cluster_discovery_error_is_none_and_stop_fails_closed():
    cf = _with_clusters(MagicMock(), {}, list_error=_err("denied", "AccessDenied"))
    assert force.stack_ecs_cluster_names(cf, "cms-test-simulation") is None
    with patch.object(force.boto3, "client") as client:
        assert force.stop_ecs_tasks("r", None, False) is False
    client.assert_not_called()


def test_stop_ecs_tasks_stops_every_running_task_on_every_page_and_waits_in_that_cluster():
    arns = [f"arn:task/{i}" for i in range(3)]
    ecs = _ecs({"cms-test-simulation": arns, "other": ["arn:task/x"]})
    with patch.object(force.boto3, "client", return_value=ecs):
        assert force.stop_ecs_tasks("r", {"cms-test-simulation"}, False) is True
    assert [c.kwargs["task"] for c in ecs.stop_task.call_args_list] == arns
    assert all(c.kwargs["cluster"] == "cms-test-simulation" for c in ecs.stop_task.call_args_list)
    ecs.get_waiter.assert_called_once_with("tasks_stopped")
    wait = ecs.get_waiter.return_value.wait.call_args.kwargs
    assert wait["tasks"] == arns and wait["cluster"] == "cms-test-simulation"


def test_tasks_already_stopping_are_waited_for_not_stopped_again():
    ecs = _ecs({"c": ["arn:task/1"]}, {"c": ["arn:task/2", "arn:task/3"]})
    with patch.object(force.boto3, "client", return_value=ecs):
        assert force.stop_ecs_tasks("r", {"c"}, False) is True
    assert [c.kwargs["task"] for c in ecs.stop_task.call_args_list] == ["arn:task/1"]
    assert ecs.get_waiter.return_value.wait.call_args.kwargs["tasks"] == ["arn:task/1", "arn:task/2", "arn:task/3"]


def test_stop_ecs_tasks_waits_in_batches_of_100():
    arns = [f"arn:task/{i}" for i in range(150)]
    ecs = _ecs({"c": arns})
    with patch.object(force.boto3, "client", return_value=ecs):
        assert force.stop_ecs_tasks("r", {"c"}, False) is True
    batches = [c.kwargs["tasks"] for c in ecs.get_waiter.return_value.wait.call_args_list]
    assert batches == [arns[:100], arns[100:]]


def test_stop_ecs_tasks_dry_run_and_no_clusters_stop_nothing():
    ecs = _ecs({"c": ["arn:task/1"]})
    with patch.object(force.boto3, "client", return_value=ecs) as client:
        assert force.stop_ecs_tasks("r", {"c"}, True) is True
        assert force.stop_ecs_tasks("r", set(), False) is True
    ecs.stop_task.assert_not_called()
    ecs.get_waiter.assert_not_called()
    assert client.call_count == 1  # the empty set makes no client


@pytest.mark.parametrize("kw", [{"list_error": _err("boom", "AccessDeniedException")},
                                {"stop_error": _err("boom", "AccessDeniedException")},
                                {"wait_error": RuntimeError("Waiter TasksStopped failed: Max attempts exceeded")}])
def test_stop_ecs_tasks_reports_failure(kw):
    ecs = _ecs({"c": ["arn:task/1"]}, **kw)
    with patch.object(force.boto3, "client", return_value=ecs):
        assert force.stop_ecs_tasks("r", {"c"}, False) is False


def test_a_failed_stop_skips_the_wait():
    ecs = _ecs({"c": ["arn:task/1"]}, stop_error=_err("boom", "AccessDeniedException"))
    with patch.object(force.boto3, "client", return_value=ecs):
        assert force.stop_ecs_tasks("r", {"c"}, False) is False
    ecs.get_waiter.assert_not_called()


@pytest.mark.parametrize("discovery_fails", [False, True])
def test_stack_with_tasks_that_wont_stop_is_not_deleted_and_keeps_its_data(discovery_fails):
    cf = _with_clusters(_cf({"cms-test-simulation": {}}), {"cms-test-simulation": ["cms-test-simulation"]},
                        list_error=_err("denied", "AccessDenied") if discovery_fails else None)
    with patch.object(force, "stop_ecs_tasks", wraps=force.stop_ecs_tasks if discovery_fails else None,
                      return_value=None if discovery_fails else False) as stop, \
         patch.object(force, "stop_flink_apps"), \
         patch.object(force, "empty_buckets_in_stack") as buckets, \
         patch.object(force, "disable_ddb_deletion_protection") as ddb:
        assert force.delete_stack_with_retry(cf, "r", "test", "cms-test-simulation", dry_run=False) is False
    stop.assert_called_once_with("r", None if discovery_fails else {"cms-test-simulation"}, False)
    buckets.assert_not_called()
    ddb.assert_not_called()
    cf.delete_stack.assert_not_called()


def test_stack_tasks_stopped_before_delete_only_after_the_export_check():
    for imported in (True, False):
        cf = _with_clusters(_cf({"cms-test-simulation": {"exports": ["e"]}}, {"e": ["cms-test-x"]} if imported else {}),
                            {"cms-test-simulation": ["cms-test-simulation"]})
        order = []
        with patch.object(force, "stop_ecs_tasks", side_effect=lambda *a: order.append("stop") or True) as stop, \
             patch.object(force, "empty_buckets_in_stack"), patch.object(force, "disable_ddb_deletion_protection"), \
             patch.object(force, "_wait_for_stack_delete", return_value="deleted"):
            cf.delete_stack.side_effect = lambda **k: order.append("delete")
            force.delete_stack_with_retry(cf, "r", "test", "cms-test-simulation", dry_run=False)
        if imported:
            stop.assert_not_called()
        else:
            assert order == ["stop", "delete"]


def _failed_delete(cf, failed_ids):
    cf.describe_stack_events.return_value = {"StackEvents": [
        {"ResourceStatus": "DELETE_FAILED", "ResourceType": "AWS::ECS::Cluster" if lid.startswith("L") else "Custom::X",
         "LogicalResourceId": lid} for lid in failed_ids]}


@pytest.mark.parametrize("restop_ok", [True, False])
def test_a_cluster_that_fails_to_delete_is_never_retained(restop_ok):
    cf = _with_clusters(_cf({"cms-test-simulation": {}}), {"cms-test-simulation": ["cms-test-simulation"]})
    _failed_delete(cf, ["Lcms-test-simulation", "StuckCustom"])
    stops = []
    with patch.object(force, "stop_ecs_tasks", side_effect=lambda r, c, d: stops.append(c) or (len(stops) == 1 or restop_ok)), \
         patch.object(force, "stop_flink_apps"), patch.object(force, "empty_buckets_in_stack"), \
         patch.object(force, "disable_ddb_deletion_protection"), patch.object(force, "delete_custom_resource_lambdas"), \
         patch.object(force, "_wait_for_stack_delete", side_effect=["failed", "deleted"]):
        ok = force.delete_stack_with_retry(cf, "r", "test", "cms-test-simulation", dry_run=False)
    assert stops == [{"cms-test-simulation"}, {"cms-test-simulation"}]
    retries = [c.kwargs for c in cf.delete_stack.call_args_list[1:]]
    if restop_ok:
        assert ok is True
        assert retries == [{"StackName": "cms-test-simulation", "RetainResources": ["StuckCustom"]}]
    else:
        assert ok is False
        assert retries == []


def test_only_a_cluster_failed_retries_a_plain_delete():
    cf = _with_clusters(_cf({"cms-test-simulation": {}}), {"cms-test-simulation": ["cms-test-simulation"]})
    _failed_delete(cf, ["Lcms-test-simulation"])
    with patch.object(force, "stop_ecs_tasks", return_value=True), patch.object(force, "stop_flink_apps"), \
         patch.object(force, "empty_buckets_in_stack"), patch.object(force, "disable_ddb_deletion_protection"), \
         patch.object(force, "delete_custom_resource_lambdas"), \
         patch.object(force, "_wait_for_stack_delete", side_effect=["failed", "deleted"]):
        assert force.delete_stack_with_retry(cf, "r", "test", "cms-test-simulation", dry_run=False) is True
    assert cf.delete_stack.call_args_list[1].kwargs == {"StackName": "cms-test-simulation"}


def test_teardown_region_stops_tasks_before_emptying_buckets_and_fails_closed():
    for ok in (True, False):
        cf = _with_clusters(_cf({"cms-test-simulation": {}}), {"cms-test-simulation": ["cms-test-simulation"]})
        order = []
        with patch.object(force, "stop_ecs_tasks", side_effect=lambda *a: order.append("stop") or ok) as stop, \
             patch.object(force, "stop_flink_apps"), \
             patch.object(force, "empty_buckets_in_stack", side_effect=lambda *a, **k: order.append("empty") or True), \
             patch.object(force, "_wait_for_stack_delete", return_value="deleted"):
            assert teardown_region.delete_tier(cf, ["cms-test-simulation"], "test") is ok
        stop.assert_called_once_with("ap-northeast-1", {"cms-test-simulation"}, False)
        assert order == (["stop", "empty"] if ok else ["stop"])
        if not ok:
            cf.delete_stack.assert_not_called()


@pytest.mark.parametrize("imports", [{"e": ["cms-test-x"]}, {"e": _err("Rate exceeded", "Throttling")}])
def test_neither_script_stops_ecs_tasks_on_a_stack_the_export_check_keeps(imports):
    """Security c1 S1: an imported stack, or one whose check errors, keeps its tasks running."""
    for run in ("force", "teardown_region"):
        cf = _with_clusters(_cf({"cms-test-simulation": {"exports": ["e"]}}, imports),
                            {"cms-test-simulation": ["cms-test-simulation"]})
        with patch.object(force, "stop_ecs_tasks") as stop, patch.object(force, "stop_flink_apps"), \
             patch.object(force, "empty_buckets_in_stack"), patch.object(force, "disable_ddb_deletion_protection"), \
             patch.object(force, "empty_buckets_in_stack"):
            if run == "force":
                assert force.delete_stack_with_retry(cf, "r", "test", "cms-test-simulation", dry_run=False) is False
            else:
                assert teardown_region.delete_tier(cf, ["cms-test-simulation"], "test") is False
        stop.assert_not_called()
