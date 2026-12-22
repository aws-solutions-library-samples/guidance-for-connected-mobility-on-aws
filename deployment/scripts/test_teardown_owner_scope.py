"""Teardown: owner-Region refusal and stage-scoped Region-wide steps.

Spec: .kiro/specs/2026-12-16-teardown-owner-region-and-stage-scope/spec.md. boto3 is mocked; no AWS call is made.
Run: cd deployment && .venv/bin/python -m pytest scripts/test_teardown_owner_scope.py -q
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import ClientError

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import teardown_region  # noqa: E402
import teardown_region_force as force  # noqa: E402

SCRIPTS = Path(__file__).resolve().parent
DEPLOYMENT = SCRIPTS.parent


def _err(message: str, code: str = "ValidationError") -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": message}}, "op")


def _lock_cf(owners: dict[str, object]) -> MagicMock:
    """us-east-1 CloudFormation fake. owners: stack -> owner Region, None (stack without lock), or an exception.
    Stacks not in `owners` don't exist."""
    cf = MagicMock()

    def describe_stack_resource(StackName, LogicalResourceId):
        assert LogicalResourceId == force.OWNER_LOCK_ID
        if StackName not in owners:
            raise _err(f"Stack '{StackName}' does not exist")
        val = owners[StackName]
        if isinstance(val, Exception):
            raise val
        if val is None:
            raise _err(f"Resource {LogicalResourceId} does not exist for stack {StackName}")
        return {"StackResourceDetail": {
            "PhysicalResourceId": f"arn:aws:iam::123456789012:policy/cms-stage-owner/{val}/{StackName}-owner-lock"}}

    cf.describe_stack_resource.side_effect = describe_stack_resource
    return cf


def _config(tmp_path: Path, stage: str, text: str) -> str:
    (tmp_path / f"{stage}.env").write_text(text)
    return str(tmp_path)


# ---------------------------------------------------------------- declared owner
def test_declared_owner_reads_env_and_config(tmp_path):
    cfg = _config(tmp_path, "staging", "# c\nexport AWS_REGION=\"us-west-2\"\nCMS_STAGE_OWNER_REGION='us-west-2'\n")
    got = force.declared_owner_regions("staging", {"CMS_STAGE_OWNER_REGION": "eu-west-1"}, cfg)
    assert got == {"env CMS_STAGE_OWNER_REGION": "eu-west-1", "config/staging.env CMS_STAGE_OWNER_REGION": "us-west-2",
                   "config/staging.env AWS_REGION": "us-west-2"}


def test_declared_owner_counts_every_assignment(tmp_path):
    cfg = _config(tmp_path, "staging", "AWS_REGION=us-east-2\nAWS_REGION=us-west-2\n")
    assert set(force.declared_owner_regions("staging", {}, cfg).values()) == {"us-east-2", "us-west-2"}
    assert force.owner_region_refusal("us-west-2", "staging", _lock_cf({}), {}, cfg)


@pytest.mark.parametrize("line,value", [
    ("AWS_REGION = us-west-2", "us-west-2"),            # spaces around =
    ("AWS_REGION=US-WEST-2", "us-west-2"),              # case
    ("AWS_REGION=\"us-west-2\"  # home", "us-west-2"),  # quotes + trailing comment
    ("AWS_REGION=${AWS_REGION:-us-west-2}", None),      # unparsed
    ('AWS_REGION="$X"', None),                          # unparsed
])
def test_declared_owner_values_parse_or_count_as_unparsed(tmp_path, line, value):
    got = force.declared_owner_regions("staging", {}, _config(tmp_path, "staging", line + "\n"))
    (v,) = got.values()
    assert v == value if value else v.startswith(force.UNPARSED)


def test_empty_assignment_is_no_value(tmp_path):
    assert force.declared_owner_regions("staging", {}, _config(tmp_path, "staging", "CMS_STAGE_OWNER_REGION=\n")) == {}


def test_unparsed_value_refuses_even_in_a_consumer_region(tmp_path):
    cfg = _config(tmp_path, "staging", "AWS_REGION=${AWS_REGION:-us-west-2}\n")
    refusal, owner = force.owner_region_check("ap-northeast-1", "staging", _lock_cf({}), {}, cfg)
    assert refusal and "not a Region literal" in refusal and owner is False
    bad_env = force.owner_region_check("ap-northeast-1", "test", _lock_cf({}), {"CMS_STAGE_OWNER_REGION": "$R"}, cfg)
    assert bad_env[0] and bad_env[1] is False


def test_declared_owner_check_refuses_an_unparsed_value(tmp_path):
    cfg = _config(tmp_path, "staging", "AWS_REGION=${AWS_REGION:-us-west-2}\n")
    with patch.object(sys, "argv", ["prog", "--region", "ap-northeast-1", "--stage", "staging", "--declared-owner-check"]), \
         patch.object(force, "_CONFIG_DIR", cfg), patch.dict(os.environ, {}, clear=False):
        os.environ.pop("CMS_STAGE_OWNER_REGION", None)
        assert force.main() == force.EXIT_OWNER_REFUSED


def test_declared_owner_ignores_a_commented_line_and_a_missing_file(tmp_path):
    cfg = _config(tmp_path, "test", "# AWS_REGION=us-west-2\nX_AWS_REGION=us-east-2\n")
    assert force.declared_owner_regions("test", {}, cfg) == {}
    assert force.declared_owner_regions("nope", {}, cfg) == {}


def test_repo_staging_config_declares_us_west_2():
    got = force.declared_owner_regions("staging", {})
    assert set(got.values()) == {"us-west-2"} and len(got) == 2


# ---------------------------------------------------------------- live locks
def test_locks_parse_owner_and_skip_missing_stack_or_lock():
    cf = _lock_cf({"cms-staging-ui-waf": "us-west-2", "cms-staging-ui-analytics": None})
    assert force.locked_owner_regions(cf, "staging") == ({"cms-staging-ui-waf": "us-west-2"}, None)
    assert cf.describe_stack_resource.call_count == 3


@pytest.mark.parametrize("bad", [_err("Access denied", "AccessDenied"), RuntimeError("no credentials"),
                                 _err("User assumed-role/R/does not exist is not authorized", "AccessDenied")])
def test_lock_read_error_is_returned(bad):
    locks, error = force.locked_owner_regions(_lock_cf({"cms-staging-ui-analytics": bad}), "staging")
    assert error and "cms-staging-ui-analytics" in error


def test_lock_with_an_unexpected_physical_id_is_an_error():
    cf = MagicMock()
    cf.describe_stack_resource.return_value = {"StackResourceDetail": {"PhysicalResourceId": "arn:aws:iam::1:policy/x"}}
    assert force.locked_owner_regions(cf, "staging")[1]


# ---------------------------------------------------------------- refusal
@pytest.mark.parametrize("env,config,locks,region,refused", [
    ({}, "", {}, "us-west-2", False),                                           # nothing declares it
    ({"CMS_STAGE_OWNER_REGION": "us-west-2"}, "", {}, "us-west-2", True),       # env
    ({}, "AWS_REGION=us-west-2\n", {}, "us-west-2", True),                      # config home Region
    ({}, "CMS_STAGE_OWNER_REGION=us-west-2\nAWS_REGION=us-east-2\n", {}, "us-west-2", True),
    ({}, "", {"cms-staging-ota-detection-global": "us-west-2"}, "us-west-2", True),  # live lock
    ({"CMS_STAGE_OWNER_REGION": "us-west-2"}, "AWS_REGION=us-west-2\n",
     {"cms-staging-ui-waf": "us-west-2"}, "ap-northeast-1", False),             # consumer Region
    ({}, "", {"cms-staging-ui-waf": _err("Rate exceeded", "Throttling")}, "ap-northeast-1", True),  # fail closed
])
def test_owner_region_refusal(tmp_path, env, config, locks, region, refused):
    cfg = _config(tmp_path, "staging", config)
    got = force.owner_region_refusal(region, "staging", _lock_cf(locks), env, cfg)
    assert (got is not None) is refused


# ---------------------------------------------------------------- force main()
def _run_force(argv, locks, env=None):
    lock_cf = _lock_cf(locks)

    def client(service, region_name=None):
        if service == "cloudformation" and region_name == force.OWNER_LOCK_REGION:
            return lock_cf
        return MagicMock()

    with patch.object(sys, "argv", ["prog", *argv]), patch.dict(os.environ, env or {}, clear=False), \
         patch.object(force.boto3, "client", side_effect=client), \
         patch.object(force, "_CONFIG_DIR", "/nonexistent"), \
         patch.object(force, "unlisted_stacks", return_value=[]), \
         patch.object(force, "unlisted_stacks_checked", return_value=([], None)), \
         patch.object(force, "delete_bedrock_agents") as bedrock, \
         patch.object(force, "delete_tier", return_value=True) as tier, \
         patch.object(force, "delete_orphaned_log_groups"), patch.object(force, "delete_orphaned_ddb_tables"), \
         patch.object(force, "delete_legacy_bedrock_role") as role:
        os.environ.pop("CMS_STAGE_OWNER_REGION", None) if not env else None
        rc = force.main()
    _LAST_ROLE[:] = [role]
    return rc, bedrock, tier


_LAST_ROLE: list = []


OWNED = {"cms-staging-ui-waf": "us-west-2"}


def test_force_refuses_the_owner_region_before_anything_destructive(capsys):
    rc, bedrock, tier = _run_force(["--region", "us-west-2", "--stage", "staging"], OWNED)
    assert rc == force.EXIT_OWNER_REFUSED
    bedrock.assert_not_called()
    tier.assert_not_called()
    assert "--allow-owner-region" in capsys.readouterr().out


def test_force_owner_region_with_the_flag_runs():
    rc, bedrock, tier = _run_force(["--region", "us-west-2", "--stage", "staging", "--allow-owner-region"], OWNED)
    assert rc == 0 and tier.called
    bedrock.assert_called_once_with("us-west-2", "staging", False)


def test_force_dry_run_in_the_owner_region_continues_and_says_so(capsys):
    rc, _, tier = _run_force(["--region", "us-west-2", "--stage", "staging", "--dry-run"], OWNED)
    assert rc == 0 and tier.called
    assert all(c.args[4] is True for c in tier.call_args_list)  # dry_run passed through
    assert "A real run is refused" in capsys.readouterr().out


def test_force_consumer_region_runs_without_the_flag():
    rc, _, tier = _run_force(["--region", "ap-northeast-1", "--stage", "staging"], OWNED)
    assert rc == 0 and tier.called


def test_force_refuses_by_env_owner_too():
    rc, _, tier = _run_force(["--region", "eu-west-1", "--stage", "test"], {}, {"CMS_STAGE_OWNER_REGION": "eu-west-1"})
    assert rc == force.EXIT_OWNER_REFUSED and not tier.called


# ---------------------------------------------------------------- --declared-owner-check
@pytest.mark.parametrize("region,rc", [("us-west-2", 2), ("ap-northeast-1", 0)])
def test_declared_owner_check_uses_no_aws(region, rc):
    with patch.object(sys, "argv", ["prog", "--region", region, "--stage", "staging", "--declared-owner-check"]), \
         patch.dict(os.environ, {}, clear=False), patch.object(force.boto3, "client") as client:
        os.environ.pop("CMS_STAGE_OWNER_REGION", None)
        assert force.main() == rc
    client.assert_not_called()


# ---------------------------------------------------------------- teardown_region main()
def _run_region(argv, locks):
    lock_cf = _lock_cf(locks)

    def client(service, region_name=None):
        return lock_cf if region_name == force.OWNER_LOCK_REGION else MagicMock()

    with patch.object(sys, "argv", ["prog", *argv]), patch.object(force, "_CONFIG_DIR", "/nonexistent"), \
         patch.dict(os.environ, {}, clear=False), patch.object(teardown_region.boto3, "client", side_effect=client), \
         patch.object(force, "unlisted_stacks", return_value=[]), \
         patch.object(force, "stack_exists", return_value=None), \
         patch("builtins.input", return_value="no") as ask, patch.object(teardown_region, "delete_tier") as tier:
        os.environ.pop("CMS_STAGE_OWNER_REGION", None)
        try:
            teardown_region.main()
            code = 0
        except SystemExit as e:
            code = e.code
    return code, ask, tier


def test_region_refuses_the_owner_region_before_asking():
    code, ask, tier = _run_region(["--region", "us-west-2", "--stage", "staging"], OWNED)
    assert code == force.EXIT_OWNER_REFUSED
    ask.assert_not_called()
    tier.assert_not_called()


def test_region_owner_region_with_the_flag_asks():
    code, ask, _ = _run_region(["--region", "us-west-2", "--stage", "staging", "--allow-owner-region"], OWNED)
    assert code == 0 and ask.called


def test_region_dry_run_in_the_owner_region_lists(capsys):
    code, ask, tier = _run_region(["--region", "us-west-2", "--stage", "staging", "--dry-run"], OWNED)
    assert code == 0 and not ask.called and not tier.called
    assert "A real run is refused" in capsys.readouterr().out


# ---------------------------------------------------------------- lock constants pinned
def test_lock_constants_match_stage_owner():
    sys.path.insert(0, str(DEPLOYMENT))
    from stacks import _stage_owner
    import stage_owner

    assert force.OWNER_LOCK_ID == _stage_owner.LOCK_ID
    assert force.OWNER_LOCK_PATH_ROOT == _stage_owner.LOCK_PATH_ROOT
    assert force.OWNER_ENV_VAR == _stage_owner.ENV_VAR
    assert force.OWNER_LOCK_REGION == stage_owner.STACK_REGION
    assert force.OWNER_LOCK_STACK_SUFFIXES == stage_owner.STACK_SUFFIXES


# ---------------------------------------------------------------- harness entry + trap
def _harness_head(tmp_path: Path) -> Path:
    """The harness up to just after its owner check, then `exit 0` (nothing past the check can run)."""
    text = (SCRIPTS / "run_clean_deploy_test.sh").read_text()
    cut = text.index("export AWS_REGION\nexport DEPLOYMENT_STAGE\n")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "config").mkdir()
    head = tmp_path / "scripts" / "run_clean_deploy_test.sh"
    head.write_text(text[:cut] + "echo PASSED_OWNER_CHECK\nexit 0\n")
    shutil.copy(SCRIPTS / "teardown_region_force.py", tmp_path / "scripts")
    shutil.copy(SCRIPTS / "teardown_residue.py", tmp_path / "scripts")  # imported by teardown_region_force
    shutil.copy(DEPLOYMENT / "config" / "clean-deploy.env", tmp_path / "config")
    shutil.copy(DEPLOYMENT / "config" / "staging.env", tmp_path / "config")
    return head


@pytest.mark.parametrize("region,stage,passes", [
    ("us-west-2", "staging", False),      # the live demo's home
    ("ap-northeast-1", "staging", True),  # consumer
    ("ap-northeast-1", "test", True),     # a stage that owns itself here: no declared owner
])
def test_harness_entry_refuses_a_declared_owner_region(tmp_path, region, stage, passes):
    head = _harness_head(tmp_path)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CMS_", "AWS_", "DEPLOYMENT_"))}
    env.update(AWS_REGION=region, DEPLOYMENT_STAGE=stage, _CAFFEINATE_REEXEC="1",
               PATH=f"{Path(sys.executable).parent}:{env.get('PATH', '')}")
    res = subprocess.run(["bash", str(head)], env=env, capture_output=True, text=True, timeout=60)
    assert ("PASSED_OWNER_CHECK" in res.stdout) is passes, res.stderr
    assert (res.returncode == 0) is passes


def test_harness_trap_teardown_passes_allow_owner_region_and_check_precedes_run_dir():
    text = (SCRIPTS / "run_clean_deploy_test.sh").read_text()
    call = text[text.index('python3 "${SCRIPT_DIR}/teardown_region_force.py" \\\n          --region'):]
    assert "--allow-owner-region" in call.split(">\"${td_log}\"")[0]
    assert text.index("--declared-owner-check") < text.index('RUN_DIR="${RUN_LOG_ROOT}')


# ================================================================= part B: stage scope
def _resources_cf(by_stack: dict[str, list[dict]]) -> MagicMock:
    cf = MagicMock()
    cf.get_paginator.return_value.paginate.side_effect = lambda StackName: [
        {"StackResourceSummaries": by_stack.get(StackName, [])}]
    cf.list_stack_resources.side_effect = lambda StackName: {"StackResourceSummaries": by_stack.get(StackName, [])}
    return cf


def _res(rtype, pid, status="CREATE_COMPLETE", lid="L"):
    return {"ResourceType": rtype, "PhysicalResourceId": pid, "ResourceStatus": status, "LogicalResourceId": lid}


# ---------------------------------------------------------------- Bedrock
def _bedrock(pages):
    b = MagicMock()

    def list_agents(nextToken=None):
        i = int(nextToken) if nextToken else 0
        resp = {"agentSummaries": pages[i]}
        if i + 1 < len(pages):
            resp["nextToken"] = str(i + 1)
        return resp

    b.list_agents.side_effect = list_agents
    b.list_agent_collaborators.return_value = {"agentCollaboratorSummaries": [{"collaboratorId": "c1"}]}
    return b


AGENT_PAGES = [[{"agentId": "a1", "agentName": "vsa-staging-supervisor"},
                {"agentId": "a2", "agentName": "cms-staging-vfo"}],
               [{"agentId": "a3", "agentName": "cms-staging2-x"}, {"agentId": "a4", "agentName": "cms-stagingx"},
                {"agentId": "a5", "agentName": "cms-staging-tire"}]]


def test_stage_bedrock_agents_are_name_scoped_across_pages():
    got = force.stage_bedrock_agents(_bedrock(AGENT_PAGES), "staging")
    assert [a["agentId"] for a in got] == ["a2", "a5"]


def test_delete_bedrock_agents_touches_only_the_stage(monkeypatch):
    b = _bedrock(AGENT_PAGES)
    monkeypatch.setattr(force.boto3, "client", lambda *a, **k: b)
    # after the deletes, the other agents are still there: the wait must not wait for them
    b.list_agents.side_effect = [{"agentSummaries": AGENT_PAGES[0], "nextToken": "1"},
                                 {"agentSummaries": AGENT_PAGES[1]},
                                 {"agentSummaries": [AGENT_PAGES[0][0], AGENT_PAGES[1][0]]}]
    monkeypatch.setattr(force.time, "sleep", lambda s: (_ for _ in ()).throw(AssertionError("waited")))
    force.delete_bedrock_agents("us-west-2", "staging", dry_run=False)
    assert sorted(c.kwargs["agentId"] for c in b.delete_agent.call_args_list) == ["a2", "a5"]
    assert sorted(c.kwargs["agentId"] for c in b.disassociate_agent_collaborator.call_args_list) == ["a2", "a5"]


# ---------------------------------------------------------------- custom-resource Lambdas
def test_custom_resource_lambdas_are_the_stacks_own_stage_named_functions(monkeypatch):
    stack = "cms-staging-telemetry-integration"
    cf = _resources_cf({stack: [
        _res("Custom::MskTopics", "x", lid="ProviderframeworkTopics"),
        _res("AWS::Lambda::Function", "cms-staging-telemetry-in-ProviderframeworkonEv-abc"),
        _res("AWS::Lambda::Function", "cms-staging-telemetry-in-Gone-def", status="DELETE_COMPLETE"),
        _res("AWS::Lambda::Function", "vsa-staging-shared-provider"),  # owned but not the stage's name
        _res("AWS::IAM::Role", "cms-staging-telemetry-in-ProviderRole-ghi"),  # stage-named, not a function
        _res("AWS::Lambda::Function", "cms-staging2-telemetry-in-Provider-jkl"),  # another stage's prefix
    ]})
    lam = MagicMock()
    lam.get_paginator.return_value.paginate.return_value = [{"Functions": [
        {"FunctionName": "cms-staging-ota-Providerframework-zzz"},
        {"FunctionName": "vsa-staging-Providerframework-yyy"}]}]
    monkeypatch.setattr(force.boto3, "client", lambda svc, **k: cf if svc == "cloudformation" else lam)
    force.delete_custom_resource_lambdas(stack, "us-west-2", "staging", dry_run=False)
    assert [c.kwargs["FunctionName"] for c in lam.delete_function.call_args_list] == [
        "cms-staging-telemetry-in-ProviderframeworkonEv-abc"]


def test_custom_resource_lambdas_nothing_without_a_custom_resource(monkeypatch):
    stack = "cms-staging-ui"
    cf = _resources_cf({stack: [_res("AWS::Lambda::Function", "cms-staging-ui-fn")]})
    lam = MagicMock()
    monkeypatch.setattr(force.boto3, "client", lambda svc, **k: cf if svc == "cloudformation" else lam)
    force.delete_custom_resource_lambdas(stack, "us-west-2", "staging", dry_run=False)
    lam.delete_function.assert_not_called()


# ---------------------------------------------------------------- msk_prep
def test_msk_prep_scopes_enis_to_the_msk_stacks_sgs_and_caches_to_the_stage(monkeypatch):
    stack = "cms-test-msk"
    cf = _resources_cf({stack: [_res("AWS::EC2::SecurityGroup", "sg-ours"), _res("AWS::MSK::Cluster", "arn"),
                                _res("AWS::EC2::SecurityGroup", "sg-gone", status="DELETE_COMPLETE")]})
    ec = MagicMock()
    ec.get_paginator.return_value.paginate.return_value = [{"CacheClusters": [
        {"CacheClusterId": "cms-test-redis-001"}, {"CacheClusterId": "cms-test2-redis-001"},
        {"CacheClusterId": "cms-ve-redis"}, {"CacheClusterId": "cms-testredis"}]}]
    ec2 = MagicMock()
    ec2.describe_network_interfaces.return_value = {"NetworkInterfaces": [{"NetworkInterfaceId": "eni-1"}]}
    monkeypatch.setattr(force.boto3, "client", lambda svc, **k: {"elasticache": ec, "ec2": ec2}[svc])
    force.msk_prep(cf, "ap-northeast-1", "test", stack, dry_run=False)
    groups = [c.kwargs["Filters"][0]["Values"] for c in ec2.describe_network_interfaces.call_args_list]
    assert groups == [["sg-ours"]]
    ec2.describe_security_groups.assert_not_called()
    assert [c.kwargs["CacheClusterId"] for c in ec.delete_cache_cluster.call_args_list] == ["cms-test-redis-001"]


# ---------------------------------------------------------------- iot_prep
def test_iot_prep_detaches_only_the_iot_stacks_own_policies(monkeypatch):
    stack = "cms-test-iot"
    cf = _resources_cf({stack: [_res("AWS::IoT::Policy", "cms-test-device-policy"), _res("AWS::IoT::Thing", "t")]})
    seen = []
    monkeypatch.setattr(force, "detach_iot_policy_principals", lambda region, p, dry: seen.append(p) or 0)
    force.iot_prep(cf, "ap-northeast-1", stack, dry_run=False)
    assert seen == ["cms-test-device-policy"]


def test_preflight_passes_the_stack_to_iot_and_msk_prep():
    for short in ("iot", "msk"):
        name = f"cms-test-{short}"
        cf = MagicMock()
        cf.describe_stacks.return_value = {"Stacks": [{"StackStatus": "UPDATE_COMPLETE", "Outputs": []}]}
        with patch.object(force, "stop_flink_apps"), patch.object(force, "empty_buckets_in_stack"), \
             patch.object(force, "disable_ddb_deletion_protection"), \
             patch.object(force, "iot_prep") as iot, patch.object(force, "msk_prep") as msk:
            force.delete_stack_with_retry(cf, "r", "test", name, dry_run=True)
        prep = iot if short == "iot" else msk
        assert name in prep.call_args.args


def test_bedrock_wait_keeps_waiting_when_list_agents_fails(monkeypatch):
    b = _bedrock(AGENT_PAGES)
    monkeypatch.setattr(force.boto3, "client", lambda *a, **k: b)
    b.list_agents.side_effect = [{"agentSummaries": AGENT_PAGES[0], "nextToken": "1"},
                                 {"agentSummaries": AGENT_PAGES[1]},
                                 _err("Rate exceeded", "ThrottlingException"),
                                 {"agentSummaries": []}]
    sleeps = []
    monkeypatch.setattr(force.time, "sleep", sleeps.append)
    force.delete_bedrock_agents("us-west-2", "staging", dry_run=False)
    assert sleeps == [15]  # one wait after the failed listing, then the next listing is empty


# ---------------------------------------------------------------- legacy IAM role (account-global)
@pytest.mark.parametrize("argv,locks,deleted", [
    (["--region", "us-west-2", "--stage", "staging", "--allow-owner-region"], OWNED, True),     # owner
    (["--region", "ap-northeast-1", "--stage", "staging"], OWNED, False),                        # consumer
    (["--region", "ap-northeast-1", "--stage", "staging", "--allow-owner-region"],
     {"cms-staging-ui-waf": _err("denied", "AccessDenied")}, False),                             # unknown owner
])
def test_legacy_role_deleted_only_from_the_owner_region(argv, locks, deleted):
    rc, _, _ = _run_force(argv, locks)
    assert rc == 0 and _LAST_ROLE[0].called is deleted


def test_harness_trap_rechecks_the_declared_owner_after_restoring_config():
    text = (SCRIPTS / "run_clean_deploy_test.sh").read_text()
    trap = text[text.index("teardown_and_audit() {"):]
    restore = trap.index("  restore_stage_env\n")
    recheck = trap.index("--declared-owner-check")
    teardown = trap.index("--allow-owner-region \\")
    assert restore < recheck < teardown
    assert "elif ! python3" in trap[recheck - 200:recheck]


@pytest.mark.parametrize("module", [force, teardown_region])
@pytest.mark.parametrize("region", ["US-WEST-2", "us-west-2;x", "uswest2"])
def test_region_must_be_a_lower_case_region_name(module, region):
    with patch.object(sys, "argv", ["prog", "--region", region, "--stage", "staging"]), \
         patch.object(module.boto3, "client") as client, patch("builtins.input", return_value="no"), \
         pytest.raises(SystemExit) as exc:
        module.main()
    assert exc.value.code == 2
    client.assert_not_called()
