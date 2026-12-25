"""Any well-formed stage deploys; a malformed one fails closed (prompt 358).

Issue: issues/2026-12-15-fresh-deploy-refuses-stages-other-than-staging-prod/.

Four scripts used to accept only `staging` and `prod`, each pinned to one
Region. They now share demo_stage_config.py:

- stage: full match of `[a-z][a-z0-9]{1,7}` (8 characters fits the longest S3
  name in a 14-character Region); anything else raises before any AWS call;
- secret names: `cms-<stage>-demo-user-password` / `-demo-persona-passwords`
  (what ui_stack.py creates);
- Region: --region, then AWS_REGION, then AWS_DEFAULT_REGION, then the
  staging/prod legacy default; none for another stage -> fail closed.

The built-asset guard also gains a first-deploy path: when every credential
secret is missing it accepts that only if `cms-<stage>-ui` does not exist in
the Region (nothing can have been embedded from secrets that never existed),
and keeps failing closed when the stack exists or CloudFormation can't answer.

Every AWS client is mocked; a test that reaches real boto3 fails.

Run:
    cd deployment && .venv/bin/python -m pytest scripts/test_demo_stage_config.py -v
"""
from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

_SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(_SCRIPTS))


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"_p358_{name}", _SCRIPTS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


CFG = _load("demo_stage_config")
GUARD = _load("assert_no_credential_in_assets")
WRITER = _load("write_demo_passwords")
DEPRIV = _load("deprivilege_demo_personas")
ROTATE = _load("rotate_demo_login")

MALFORMED = [
    "",
    "STAGING",
    "Dev",
    "dev-us-east-1",
    "dev_1",
    "1dev",
    "d",
    "a" * 9,
    "canary123",
    " dev",
    "dev ",
    "dev\n",
    "../prod",
    "dev;rm",
    "dev/x",
    "stagïng",
]
WELL_FORMED = ["dev", "clean", "staging", "prod", "qa2", "canary", "a" * 8]

_ACCOUNT = "123456789012"
_FM_PW = "Solo-p358-value-1"
_MULTI = {
    "agent1@cms-fleet.io": "Agent-p358-value-2",
    "engineer@example.com": "Engineer-p358-value-3",
    "kevin.dispatch@example.com": "Dispatch-p358-value-4",
}


@pytest.fixture(autouse=True)
def _no_ambient_region(monkeypatch):
    """Region resolution must not depend on the operator's shell."""
    monkeypatch.delenv("AWS_REGION", raising=False)
    monkeypatch.delenv("AWS_DEFAULT_REGION", raising=False)


def _not_found(op: str = "GetSecretValue") -> ClientError:
    return ClientError(
        {"Error": {"Code": "ResourceNotFoundException", "Message": "not found"}}, op
    )


def _stack_missing() -> ClientError:
    return ClientError(
        {"Error": {"Code": "ValidationError", "Message": "Stack with id cms-clean-ui does not exist"}},
        "DescribeStacks",
    )


# ---------------------------------------------------------------------------
# Shared module
# ---------------------------------------------------------------------------


class TestSharedModule:
    @pytest.mark.parametrize("stage", MALFORMED)
    def test_malformed_stage_raises(self, stage):
        with pytest.raises(CFG.StageConfigError):
            CFG.stage_config(stage, "ap-northeast-1")
        with pytest.raises(CFG.StageConfigError):
            CFG.secret_names(stage)

    @pytest.mark.parametrize("bad", [None, 5, b"dev"])
    def test_non_string_stage_raises(self, bad):
        with pytest.raises(CFG.StageConfigError):
            CFG.validate_stage(bad)

    @pytest.mark.parametrize("stage", WELL_FORMED)
    def test_well_formed_stage_names_its_own_secrets(self, stage):
        cfg = CFG.stage_config(stage, "ap-northeast-1")
        assert cfg == {
            "region": "ap-northeast-1",
            "solo_secret": f"cms-{stage}-demo-user-password",
            "multi_secret": f"cms-{stage}-demo-persona-passwords",
        }

    def test_secret_names_match_ui_stack(self):
        """The names must be the ones ui_stack.py creates, by template."""
        src = (_SCRIPTS.parent / "stacks" / "ui_stack.py").read_text(encoding="utf-8")
        assert 'secret_name=f"cms-{stage}-demo-user-password"' in src
        assert 'secret_name=f"cms-{stage}-demo-persona-passwords"' in src

    def test_region_precedence(self, monkeypatch):
        monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-west-1")
        assert CFG.resolve_region("dev") == "eu-west-1"
        monkeypatch.setenv("AWS_REGION", "ap-northeast-1")
        assert CFG.resolve_region("dev") == "ap-northeast-1"
        assert CFG.resolve_region("dev", "us-east-2") == "us-east-2"
        # The environment outranks staging's legacy default (second-Region staging).
        assert CFG.resolve_region("staging") == "ap-northeast-1"

    def test_legacy_defaults_only_for_staging_and_prod(self):
        assert CFG.resolve_region("staging") == "us-west-2"
        assert CFG.resolve_region("prod") == "us-east-1"
        with pytest.raises(CFG.StageConfigError):
            CFG.resolve_region("dev")
        with pytest.raises(CFG.StageConfigError):
            CFG.stage_config("clean")

    def test_stage_length_fits_longest_s3_name(self):
        """Re-derive the 8-character cap from the longest stage-bearing S3 name."""
        # Created in commands_stack.py; simulation_stack.py references it for IAM.
        cmd = (_SCRIPTS.parent / "stacks" / "commands_stack.py").read_text(encoding="utf-8")
        assert "bucket_name=f'{prefix}-storage-sovd-responses-{self.region}-{self.account}'" in cmd
        sim = (_SCRIPTS.parent / "stacks" / "simulation_stack.py").read_text(encoding="utf-8")
        assert 'f"{prefix}-storage-sovd-responses-{self.region}-{self.account}"' in sim
        longest_region = "ap-northeast-1"  # 14 characters, the longest commercial form
        assert CFG.STAGE_PATTERN.pattern.endswith("{1,7}")
        stage = "a" * CFG.MAX_STAGE_LENGTH
        assert CFG.validate_stage(stage) == stage
        name = f"cms-{stage}-storage-sovd-responses-{longest_region}-{'1' * 12}"
        assert len(name) <= 63, len(name)
        with pytest.raises(CFG.StageConfigError):
            CFG.validate_stage("a" * (CFG.MAX_STAGE_LENGTH + 1))

    @pytest.mark.parametrize(
        "region", ["us-west", "US-WEST-2", "us-west-2 ", "x", "../us-west-2", "us_west_2"]
    )
    def test_malformed_region_raises(self, region, monkeypatch):
        with pytest.raises(CFG.StageConfigError):
            CFG.resolve_region("dev", region)
        monkeypatch.setenv("AWS_REGION", region)
        with pytest.raises(CFG.StageConfigError):
            CFG.resolve_region("staging")

    @pytest.mark.parametrize("region", ["us-west-2", "ap-northeast-1", "us-gov-west-1", "cn-north-1", "il-central-1"])
    def test_real_regions_accepted(self, region):
        assert CFG.resolve_region("dev", region) == region


# ---------------------------------------------------------------------------
# Built-asset guard (runs from make deploy-all phase 1)
# ---------------------------------------------------------------------------


class _Clients:
    """Route boto3.client(service, region_name=...) to mocks; record calls."""

    def __init__(self, secrets: dict[str, str] | None, stack: str = "exists"):
        self.calls: list[tuple[str, str | None]] = []
        self.secret_ids: list[str] = []
        self.sm = MagicMock()

        def _get(SecretId, **_):  # noqa: N803
            self.secret_ids.append(SecretId)
            if secrets is not None and SecretId in secrets:
                return {"SecretString": secrets[SecretId]}
            raise _not_found()

        self.sm.get_secret_value.side_effect = _get
        self.cfn = MagicMock()
        if stack == "exists":
            self.cfn.describe_stacks.return_value = {"Stacks": [{"StackName": "x"}]}
        elif stack == "missing":
            self.cfn.describe_stacks.side_effect = _stack_missing()
        else:
            self.cfn.describe_stacks.side_effect = ClientError(
                {"Error": {"Code": "AccessDenied", "Message": "denied"}}, "DescribeStacks"
            )
        self.sts = MagicMock()
        self.sts.get_caller_identity.return_value = {"Account": _ACCOUNT}

    def __call__(self, service, region_name=None, **_):
        self.calls.append((service, region_name))
        return {"secretsmanager": self.sm, "cloudformation": self.cfn, "sts": self.sts}[service]


def _tree(tmp_path: Path, files: dict[str, str]) -> Path:
    for rel, body in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")
    return tmp_path


def _secrets_for(stage: str, region: str) -> dict[str, str]:
    return {
        f"cms-{stage}-demo-user-password": _FM_PW,
        f"cms-{stage}-demo-persona-passwords": json.dumps(_MULTI),
        f"cms-{stage}-connected-services-subscriber-{region}-{_ACCOUNT}": "Subscriber-p358-5",
    }


class TestGuard:
    @pytest.mark.parametrize("stage", MALFORMED)
    def test_malformed_stage_fails_before_any_aws_call(self, tmp_path, stage):
        root = _tree(tmp_path, {"assets/index.js": "ok"})
        clients = _Clients(_secrets_for("dev", "ap-northeast-1"))
        with patch("boto3.client", side_effect=clients):
            with pytest.raises(ValueError):
                GUARD.scan_asset_tree(root, stage, "ap-northeast-1")
        assert clients.calls == []

    @pytest.mark.parametrize("stage", MALFORMED)
    def test_main_exits_1_on_malformed_stage(self, tmp_path, stage, capsys):
        root = _tree(tmp_path, {"assets/index.js": "ok"})
        clients = _Clients(_secrets_for("dev", "ap-northeast-1"))
        with patch("boto3.client", side_effect=clients):
            rc = GUARD.main(["--asset-root", str(root), "--stage", stage or "x!", "--region", "ap-northeast-1"])
        assert rc == 1
        assert clients.calls == []

    @pytest.mark.parametrize("stage", ["dev", "clean", "canary"])
    def test_new_stage_reads_its_own_secrets_in_the_deploy_region(self, tmp_path, stage):
        region = "ap-northeast-1"
        root = _tree(tmp_path, {"assets/index.js": "console.log('clean')"})
        clients = _Clients(_secrets_for(stage, region))
        with patch("boto3.client", side_effect=clients):
            GUARD.scan_asset_tree(root, stage, region)
        assert ("secretsmanager", region) in clients.calls
        assert all(r == region for s, r in clients.calls if s == "secretsmanager")
        assert set(clients.secret_ids) == set(_secrets_for(stage, region))

    @pytest.mark.parametrize("leak", [_FM_PW, _MULTI["engineer@example.com"], "Subscriber-p358-5"])
    def test_new_stage_secret_leak_is_caught(self, tmp_path, leak):
        root = _tree(tmp_path, {"assets/index.js": f"var x='{leak}';"})
        clients = _Clients(_secrets_for("clean", "ap-northeast-1"))
        with patch("boto3.client", side_effect=clients):
            with pytest.raises(ValueError, match="CREDENTIAL FOUND"):
                GUARD.scan_asset_tree(root, "clean", "ap-northeast-1")

    def test_region_comes_from_aws_region_when_no_flag(self, tmp_path, monkeypatch):
        monkeypatch.setenv("AWS_REGION", "ap-northeast-1")
        root = _tree(tmp_path, {"assets/index.js": "ok"})
        clients = _Clients(_secrets_for("staging", "ap-northeast-1"))
        with patch("boto3.client", side_effect=clients):
            GUARD.scan_asset_tree(root, "staging")
        assert {r for s, r in clients.calls if s == "secretsmanager"} == {"ap-northeast-1"}

    def test_no_region_for_new_stage_fails_closed(self, tmp_path):
        root = _tree(tmp_path, {"assets/index.js": "ok"})
        clients = _Clients(_secrets_for("dev", "ap-northeast-1"))
        with patch("boto3.client", side_effect=clients):
            with pytest.raises(ValueError, match="No Region"):
                GUARD.scan_asset_tree(root, "dev")
        assert clients.calls == []

    def test_first_deploy_passes_and_still_scans_runtime_config(self, tmp_path, capsys):
        rc_value = "Prefill-p358-value-9"
        root = _tree(tmp_path, {
            "runtimeConfig.json": json.dumps({"demoPrefillPassword": rc_value}),
            "assets/index.js": "ok",
        })
        clients = _Clients(secrets=None, stack="missing")
        with patch("boto3.client", side_effect=clients):
            GUARD.scan_asset_tree(root, "clean", "ap-northeast-1")
        out = capsys.readouterr().out
        assert "first deploy of stage 'clean' in 'ap-northeast-1'" in out
        assert ("cloudformation", "ap-northeast-1") in clients.calls
        clients.cfn.describe_stacks.assert_called_once_with(StackName="cms-clean-ui")

        # Same first-deploy state, but the runtimeConfig value leaked into a bundle.
        _tree(tmp_path, {"assets/index.js": f"x='{rc_value}'"})
        clients = _Clients(secrets=None, stack="missing")
        with patch("boto3.client", side_effect=clients):
            with pytest.raises(ValueError, match="CREDENTIAL FOUND"):
                GUARD.scan_asset_tree(root, "clean", "ap-northeast-1")

    def test_first_deploy_still_scans_account_id(self, tmp_path):
        root = _tree(tmp_path, {"error/403.html": f"<p>{_ACCOUNT}</p>"})
        clients = _Clients(secrets=None, stack="missing")
        with patch("boto3.client", side_effect=clients):
            with pytest.raises(ValueError, match="ACCOUNT-ID FOUND"):
                GUARD.scan_asset_tree(root, "clean", "ap-northeast-1")

    def test_all_secrets_missing_with_ui_stack_present_fails_closed(self, tmp_path):
        root = _tree(tmp_path, {"assets/index.js": "ok"})
        clients = _Clients(secrets=None, stack="exists")
        with patch("boto3.client", side_effect=clients):
            with pytest.raises(SystemExit) as exc:
                GUARD.scan_asset_tree(root, "clean", "ap-northeast-1")
        assert exc.value.code == 1

    def test_all_secrets_missing_with_unreadable_stack_fails_closed(self, tmp_path):
        root = _tree(tmp_path, {"assets/index.js": "ok"})
        clients = _Clients(secrets=None, stack="denied")
        with patch("boto3.client", side_effect=clients):
            with pytest.raises(SystemExit) as exc:
                GUARD.scan_asset_tree(root, "clean", "ap-northeast-1")
        assert exc.value.code == 1

    def test_unreachable_cloudformation_fails_closed(self, tmp_path):
        """A network/credential error must not be read as "first deploy"."""
        root = _tree(tmp_path, {"assets/index.js": "ok"})
        clients = _Clients(secrets=None, stack="exists")
        clients.cfn.describe_stacks.side_effect = EndpointConnectionError(
            endpoint_url="https://cloudformation.ap-northeast-1.amazonaws.com"
        )
        with patch("boto3.client", side_effect=clients):
            with pytest.raises(SystemExit) as exc:
                GUARD.scan_asset_tree(root, "clean", "ap-northeast-1")
        assert exc.value.code == 1

    def test_other_validation_error_is_not_first_deploy(self, tmp_path):
        root = _tree(tmp_path, {"assets/index.js": "ok"})
        clients = _Clients(secrets=None, stack="exists")
        clients.cfn.describe_stacks.side_effect = ClientError(
            {"Error": {"Code": "ValidationError", "Message": "Rate exceeded"}}, "DescribeStacks"
        )
        with patch("boto3.client", side_effect=clients):
            with pytest.raises(SystemExit):
                GUARD.scan_asset_tree(root, "clean", "ap-northeast-1")

    def test_some_secrets_present_does_not_ask_cloudformation(self, tmp_path):
        root = _tree(tmp_path, {"assets/index.js": "ok"})
        secrets = {"cms-clean-demo-user-password": _FM_PW}
        clients = _Clients(secrets=secrets, stack="missing")
        with patch("boto3.client", side_effect=clients):
            GUARD.scan_asset_tree(root, "clean", "ap-northeast-1")
        assert not any(s == "cloudformation" for s, _ in clients.calls)

    def test_profile_routes_every_client_through_the_session(self, tmp_path):
        """With --profile the guard must not touch the default credential chain."""
        root = _tree(tmp_path, {"assets/index.js": "ok"})
        clients = _Clients(_secrets_for("clean", "ap-northeast-1"))
        session = MagicMock()
        session.client.side_effect = clients
        with patch("boto3.client", side_effect=AssertionError("default chain used")), \
                patch("boto3.Session", return_value=session) as sess:
            assert GUARD.scan_asset_tree(root, "clean", "ap-northeast-1", profile="p358") is True
        assert {c.kwargs.get("profile_name") for c in sess.call_args_list} == {"p358"}
        assert {s for s, _ in clients.calls} == {"secretsmanager", "sts"}

    def test_profile_on_first_deploy_path_too(self, tmp_path):
        root = _tree(tmp_path, {"assets/index.js": "ok"})
        clients = _Clients(secrets=None, stack="missing")
        session = MagicMock()
        session.client.side_effect = clients
        with patch("boto3.client", side_effect=AssertionError("default chain used")), \
                patch("boto3.Session", return_value=session):
            assert GUARD.scan_asset_tree(root, "clean", "ap-northeast-1", profile="p358") is False
        assert ("cloudformation", "ap-northeast-1") in clients.calls

    def test_cli_passes_profile(self, tmp_path):
        root = _tree(tmp_path, {"assets/index.js": "ok"})
        clients = _Clients(_secrets_for("clean", "ap-northeast-1"))
        session = MagicMock()
        session.client.side_effect = clients
        with patch("boto3.client", side_effect=AssertionError("default chain used")), \
                patch("boto3.Session", return_value=session) as sess:
            rc = GUARD.main(["--asset-root", str(root), "--stage", "clean",
                             "--region", "ap-northeast-1", "--profile", "p358"])
        assert rc == 0
        sess.assert_called_with(profile_name="p358")

    def test_empty_profile_fails_closed(self, tmp_path):
        root = _tree(tmp_path, {"assets/index.js": "ok"})
        with patch("boto3.client", side_effect=AssertionError("no AWS")):
            rc = GUARD.main(["--asset-root", str(root), "--stage", "clean",
                             "--region", "ap-northeast-1", "--profile", ""])
        assert rc == 1

    def test_require_ui_stack_disables_first_deploy(self, tmp_path):
        root = _tree(tmp_path, {"assets/index.js": "ok"})
        clients = _Clients(secrets=None, stack="missing")
        with patch("boto3.client", side_effect=clients):
            with pytest.raises(SystemExit) as exc:
                GUARD.scan_asset_tree(root, "clean", "ap-northeast-1", require_ui_stack=True)
        assert exc.value.code == 1

    def test_first_deploy_pass_says_so(self, tmp_path, capsys):
        root = _tree(tmp_path, {"assets/index.js": "ok"})
        clients = _Clients(secrets=None, stack="missing")
        with patch("boto3.client", side_effect=clients):
            rc = GUARD.main(["--asset-root", str(root), "--stage", "clean", "--region", "ap-northeast-1"])
        assert rc == 0
        out = capsys.readouterr().out
        assert "PASSED, FIRST DEPLOY" in out
        assert "no demo credentials found" not in out

    def test_makefile_guard_calls_use_the_deploy_profile(self):
        mk = (_SCRIPTS.parent / "Makefile").read_text(encoding="utf-8")
        calls = re.findall(
            r"assert_no_credential_in_assets\.py\s*\\\n(?:[^\n]*\\\n){1,3}", mk
        )
        assert len(calls) == 2, calls
        for call in calls:
            assert '--profile "$(AWS_PROFILE)"' in call, call
        quick = mk[mk.index("\nui-quick-deploy:"):]
        quick = quick[: quick.index("\nphase1:")] if "\nphase1:" in quick else quick
        phase1 = mk[mk.index("\nphase1:"):]
        assert "--require-ui-stack" in quick.split("assert_no_credential_in_assets.py", 1)[1].split("||", 1)[0]
        assert "--require-ui-stack" not in phase1.split("assert_no_credential_in_assets.py", 1)[1].split("||", 1)[0]

    def test_makefile_passes_the_deploy_region_at_every_call(self):
        mk = (_SCRIPTS.parent / "Makefile").read_text(encoding="utf-8")
        calls = re.findall(
            r"assert_no_credential_in_assets\.py\s*\\\n(?:[^\n]*\\\n){1,3}", mk
        )
        assert len(calls) == 2, calls
        for call in calls:
            assert '--region "$(AWS_REGION)"' in call, call


# ---------------------------------------------------------------------------
# write_demo_passwords.py
# ---------------------------------------------------------------------------


def _writer_sm(stage: str) -> MagicMock:
    sm = MagicMock()
    vals = {
        f"cms-{stage}-demo-user-password": _FM_PW,
        f"cms-{stage}-demo-persona-passwords": json.dumps(_MULTI),
    }

    def _get(SecretId, **_):  # noqa: N803
        if SecretId in vals:
            return {"SecretString": vals[SecretId]}
        raise _not_found()

    sm.get_secret_value.side_effect = _get
    return sm


class TestWriter:
    @pytest.mark.parametrize("stage", MALFORMED)
    def test_malformed_stage_exits_without_aws(self, tmp_path, stage):
        rc = tmp_path / "runtimeConfig.json"
        rc.write_text("{}", encoding="utf-8")
        with patch.object(WRITER.boto3, "client") as client:
            with pytest.raises(SystemExit):
                WRITER.inject_demo_passwords(rc, stage, "ap-northeast-1")
        client.assert_not_called()
        assert rc.read_text() == "{}"

    def test_new_stage_injects_from_its_own_secrets_in_its_region(self, tmp_path):
        rc = tmp_path / "runtimeConfig.json"
        rc.write_text("{}", encoding="utf-8")
        sm = _writer_sm("dev")
        with patch.object(WRITER.boto3, "client", return_value=sm) as client:
            WRITER.inject_demo_passwords(rc, "dev", "ap-northeast-1")
        client.assert_called_once_with("secretsmanager", region_name="ap-northeast-1")
        got = json.loads(rc.read_text())["demoPasswords"]
        assert got["FleetManager@example.com"] == _FM_PW
        assert len(got) == 4

    def test_new_stage_missing_secret_is_a_hard_error(self, tmp_path, capsys):
        rc = tmp_path / "runtimeConfig.json"
        rc.write_text("{}", encoding="utf-8")
        sm = MagicMock()
        sm.get_secret_value.side_effect = _not_found()
        with patch.object(WRITER.boto3, "client", return_value=sm):
            with pytest.raises(SystemExit):
                WRITER.inject_demo_passwords(rc, "dev", "ap-northeast-1")
        assert "rotate_demo_login.py --stage dev" in capsys.readouterr().err

    def test_prod_strip_survives_a_malformed_region(self, tmp_path, monkeypatch):
        monkeypatch.setenv("AWS_REGION", "not a region")
        rc = tmp_path / "runtimeConfig.json"
        rc.write_text(json.dumps({"demoPasswords": {"a": "b"}}), encoding="utf-8")
        with patch.object(WRITER.boto3, "client") as client:
            WRITER.inject_demo_passwords(rc, "prod")
        client.assert_not_called()
        assert "demoPasswords" not in json.loads(rc.read_text())

    def test_cli_accepts_new_stage_and_region(self, tmp_path):
        rc = tmp_path / "runtimeConfig.json"
        rc.write_text("{}", encoding="utf-8")
        with patch.object(WRITER.boto3, "client", return_value=_writer_sm("clean")) as client:
            assert WRITER.main(["--stage", "clean", "--region", "eu-west-1", "--runtime-config", str(rc)]) == 0
        client.assert_called_once_with("secretsmanager", region_name="eu-west-1")


# ---------------------------------------------------------------------------
# deprivilege_demo_personas.py
# ---------------------------------------------------------------------------


def _depriv_run(argv):
    cfn = MagicMock()
    cfn.describe_stacks.return_value = {
        "Stacks": [{"Outputs": [{"OutputKey": "UserPoolId", "OutputValue": "ap-northeast-1_EXAMPLE"}]}]
    }
    cog = MagicMock()
    cog.admin_list_groups_for_user.return_value = {"Groups": [{"GroupName": "platform-admin"}]}
    cog.admin_get_user.return_value = {"UserAttributes": []}
    with patch.object(DEPRIV, "boto3") as b3:
        session = MagicMock()
        b3.Session.return_value = session
        session.client.side_effect = lambda svc: cfn if svc == "cloudformation" else cog
        try:
            rc = DEPRIV.main(argv)
        except SystemExit as exc:  # argparse
            rc = exc.code
    return rc, b3, cfn, cog


class TestDeprivilege:
    @pytest.mark.parametrize("stage", [s for s in MALFORMED if s])
    def test_malformed_stage_refused_without_aws(self, stage):
        rc, b3, _, _ = _depriv_run(["--stage", stage, "--region", "ap-northeast-1"])
        assert rc != 0
        b3.Session.assert_not_called()

    def test_new_stage_uses_its_region_and_staging_scope(self):
        rc, b3, cfn, cog = _depriv_run(["--stage", "dev", "--region", "ap-northeast-1"])
        assert rc == 0
        b3.Session.assert_called_once_with(profile_name=None, region_name="ap-northeast-1")
        cfn.describe_stacks.assert_called_with(StackName="cms-dev-ui")
        users = {c.kwargs["Username"] for c in cog.admin_list_groups_for_user.call_args_list}
        # FleetManager's scope is staging+prod; a demo stage must not skip it.
        assert "FleetManager@example.com" in users
        assert "agent1@cms-fleet.io" in users

    def test_new_stage_only_fleet_manager_is_in_scope(self):
        rc, _, _, cog = _depriv_run(
            ["--stage", "dev", "--region", "ap-northeast-1", "--only", "fleet-manager"]
        )
        assert rc == 0
        users = {c.kwargs["Username"] for c in cog.admin_list_groups_for_user.call_args_list}
        assert users == {"FleetManager@example.com"}

    def test_new_stage_without_region_fails_closed(self):
        rc, b3, _, _ = _depriv_run(["--stage", "dev"])
        assert rc == 1
        b3.Session.assert_not_called()

    def test_persona_scope(self):
        assert DEPRIV._persona_scope("prod") == "prod"
        for s in ("staging", "dev", "clean"):
            assert DEPRIV._persona_scope(s) == "staging"


# ---------------------------------------------------------------------------
# rotate_demo_login.py
# ---------------------------------------------------------------------------


class TestRotate:
    @pytest.mark.parametrize("stage", [s for s in MALFORMED if s])
    def test_malformed_stage_refused_without_aws(self, stage):
        with patch.object(ROTATE, "boto3") as b3:
            try:
                rc = ROTATE.main(["--stage", stage, "--region", "ap-northeast-1"])
            except SystemExit as exc:
                rc = exc.code
        assert rc != 0
        b3.Session.assert_not_called()

    def test_new_stage_secret_names(self):
        assert ROTATE._secret_name_for_user("dev", "FleetManager@example.com") == "cms-dev-demo-user-password"
        assert ROTATE._secret_name_for_user("dev", "agent1@cms-fleet.io") == "cms-dev-demo-persona-passwords"

    def test_new_stage_dry_run_uses_its_region(self):
        cfn = MagicMock()
        cfn.describe_stacks.return_value = {
            "Stacks": [{"Outputs": [{"OutputKey": "UserPoolId", "OutputValue": "ap-northeast-1_EXAMPLE"}]}]
        }
        with patch.object(ROTATE, "boto3") as b3:
            session = MagicMock()
            b3.Session.return_value = session
            session.client.side_effect = lambda svc: cfn if svc == "cloudformation" else MagicMock()
            ROTATE.main(["--stage", "clean", "--region", "ap-northeast-1", "--user", "FleetManager@example.com"])
        b3.Session.assert_called_once_with(profile_name=None, region_name="ap-northeast-1")
        cfn.describe_stacks.assert_called_with(StackName="cms-clean-ui")
