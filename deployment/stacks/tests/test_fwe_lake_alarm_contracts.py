# SPDX-License-Identifier: Apache-2.0
"""Alarm name ↔ KMS key policy ↔ retention job dimension contracts — fix F8.2.

Spec: 2026-12-01-fwe-every-sample-stored

Run from deployment/:

    ~/connected-mobility-guidance-on-aws/deployment/.venv/bin/python \\
        -m pytest stacks/tests/test_fwe_lake_alarm_contracts.py -v

Three contract invariants:

1. ALARM-ARN-DRIFT: the KMS alarm key's aws:SourceArn ARN suffixes equal both
   alarm names as reported by the alarms' AlarmName properties and the
   _failed_runs_alarm_name / _missing_run_alarm_name helper functions.

2. KMS-NO-SRCARN: the CloudWatch statement on the alarm key carries an ArnLike
   condition (not just StringEquals with aws:SourceAccount).

3. JOB-DIM: the RunSucceeded metric emitted by run_retention uses exactly the
   same dimensions as the missing-run alarm's Dimensions in the CDK template.

Mutation log:

  ALARM-ARN-DRIFT:
    In fwe_lake_retention.py, rename the failed-runs alarm's resource_name to
    'cms-{stage}-fwe-lake-retention-failed-runs-alarm' (extra suffix) while
    leaving the KMS key policy ARN unchanged.
    → test_key_source_arns_match_alarm_names FAILS ✓ caught.

  KMS-NO-SRCARN:
    In fwe_lake_retention.py, remove the ArnLike condition block from the alarm
    key's CloudWatch statement (keep only StringEquals with aws:SourceAccount).
    → test_key_cloudwatch_statement_has_arnlike_condition FAILS ✓ caught.

  JOB-DIM:
    In retention_job.run_retention, add {"Name": "Job", "Value": "retention"} to
    run_succeeded_dimensions.
    → test_run_retention_dimensions_match_alarm FAILS ✓ caught.

  hyphen-stage-allowed:
    In fwe_lake_stack.py, remove the _STAGE_RE.match(stage) guard.
    → test_hyphen_stage_raises_at_synth FAILS ✓ caught.
    → test_stage_regex_rejects_hyphens FAILS ✓ caught.

Design note:  the template fixture uses a minimal helper stack that instantiates
FweLakeRetention directly (without FweLakeTables).  This avoids the Lambda Docker
bundling that wipes and re-creates .build/fwe_lake_table_creator; running that
bundling a second time in the same session causes ENOENT races in CDK's copyDirectory
when test_fwe_lake_stack.py runs first.  The retention construct is what owns the
alarm key and alarms, so the minimal stack is sufficient for all three contract tests.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

# ── Path bootstrap ────────────────────────────────────────────────────────────
_HERE = Path(__file__).resolve().parent    # deployment/stacks/tests/
_STACKS = _HERE.parent                     # deployment/stacks/
_DEPLOYMENT = _STACKS.parent               # deployment/
_REPO_ROOT = _DEPLOYMENT.parent            # cms-wt-fwe-samples/
_RETENTION_DIR = _REPO_ROOT / "services" / "fwe_lake" / "retention"
_CONFIG_DIR = _DEPLOYMENT / "config"

for _p in (str(_DEPLOYMENT), str(_STACKS)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

# Insert retention_job path so we can import it.
_RET_STR = str(_RETENTION_DIR)
if _RET_STR not in sys.path:
    sys.path.insert(0, _RET_STR)

_STAGE = "staging"
_ACCOUNT = "123456789012"
_REGION = "us-west-2"
_ALARM_EMAIL = "ops-test@example.com"


# ── Fixtures ──────────────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def template() -> dict:
    """Synth a minimal stack containing only FweLakeRetention (no Lambda bundling).

    FweLakeTables bundles a Python Lambda via Docker, which wipes and rebuilds
    .build/fwe_lake_table_creator; running that a second time in the same pytest
    session (after test_fwe_lake_stack.py has already done it) causes ENOENT races
    in CDK's internal copyDirectory.  FweLakeRetention only uses a plain file asset
    (the Glue script) — no bundling, no race.
    """
    try:
        import aws_cdk as cdk
        from aws_cdk import App, Environment, Stack, aws_kms as kms, aws_s3 as s3
        from stacks.fwe_lake_retention import FweLakeRetention
        import yaml
    except ImportError as exc:
        pytest.skip(f"aws_cdk unavailable: {exc}")

    settings_file = _CONFIG_DIR / "fwe_lake.yaml"
    with open(settings_file) as fh:
        settings = yaml.safe_load(fh)

    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    app = App(context={"fwe_lake_alarm_email": _ALARM_EMAIL})

    class _RetentionOnlyStack(Stack):
        """Minimal stack that holds only FweLakeRetention (no Lambda constructs)."""

        def __init__(self, scope_: Any, id_: str, *, stage: str, **kwargs: Any) -> None:
            super().__init__(scope_, id_, **kwargs)
            lake_key = kms.Key(self, "LakeKey", enable_key_rotation=True)
            lake_bucket = s3.Bucket(self, "LakeBucket")
            FweLakeRetention(
                self,
                "LakeRetention",
                stage=stage,
                bucket=lake_bucket,
                key=lake_key,
                database_name=f"cms_{stage}_fwe_lake",
                settings=settings,
            )

    _RetentionOnlyStack(
        app,
        f"cms-{_STAGE}-fwe-lake",
        stage=_STAGE,
        env=Environment(account=_ACCOUNT, region=_REGION),
    )
    result = app.synth()
    raw = result.get_stack_by_name(f"cms-{_STAGE}-fwe-lake").template
    return json.loads(json.dumps(raw))


# ── Helpers ───────────────────────────────────────────────────────────────────


def _resources(t: dict, kind: str) -> dict:
    return {k: v for k, v in t.get("Resources", {}).items() if v["Type"] == kind}


def _find_alarm_key(template: dict) -> dict:
    """Return the KMS key resource whose MasterKeyId is referenced by the alarm topic."""
    topics = _resources(template, "AWS::SNS::Topic")
    alarm_topic = next(
        (t for t in topics.values()
         if "alarms" in str(t.get("Properties", {}).get("TopicName", ""))),
        None,
    )
    assert alarm_topic, "Could not find alarm SNS topic in template"
    km_key_ref = alarm_topic.get("Properties", {}).get("KmsMasterKeyId", {})
    keys = _resources(template, "AWS::KMS::Key")

    # Resolve Fn::GetAtt reference
    if "Fn::GetAtt" in km_key_ref:
        alarm_key_id = km_key_ref["Fn::GetAtt"][0]
        if alarm_key_id in keys:
            return keys[alarm_key_id]
    # Fallback: description-based search
    alarm_keys = [
        k for k in keys.values()
        if "alarm" in str(k.get("Properties", {}).get("Description", "")).lower()
    ]
    assert alarm_keys, "Could not find alarm KMS key in template"
    return alarm_keys[0]


def _cw_statement(alarm_key: dict) -> dict:
    """Return the cloudwatch.amazonaws.com statement from the alarm key's policy."""
    stmts = alarm_key["Properties"]["KeyPolicy"].get("Statement", [])
    cw = [
        s for s in stmts
        if "cloudwatch.amazonaws.com" in json.dumps(s.get("Principal", {}))
    ]
    assert cw, "No cloudwatch.amazonaws.com statement on alarm key"
    return cw[0]


def _extract_arn_suffix(arn_token: Any) -> str | None:
    """Extract the alarm name from a CDK Fn::Join ARN token.

    CDK format_arn(service='cloudwatch', resource='alarm',
                   resource_name=NAME, arn_format=COLON_RESOURCE_NAME)
    produces an Fn::Join with separator "" whose last string part ends with
    ":alarm:NAME".  Walk backward through the join parts to find that string.
    """
    if not isinstance(arn_token, dict):
        return None
    join = arn_token.get("Fn::Join", [])
    if not join or len(join) < 2:
        return None
    parts = join[1]
    if not parts:
        return None
    # Walk backward through the parts to find the string containing ":alarm:"
    for part in reversed(parts):
        if isinstance(part, str) and ":alarm:" in part:
            return part.split(":alarm:")[-1]
    # Fallback for older CDK token format: "alarm:NAME" as the last element
    for part in reversed(parts):
        if isinstance(part, str) and part.startswith("alarm:"):
            return part[len("alarm:"):]
    return None


def _alarm_name_from_template(template: dict, fragment: str) -> str:
    """Return the AlarmName string for the alarm matching the name fragment."""
    alarms = _resources(template, "AWS::CloudWatch::Alarm")
    for a in alarms.values():
        name = a.get("Properties", {}).get("AlarmName", "")
        if isinstance(name, str) and fragment in name:
            return name
    pytest.fail(f"No alarm with name containing {fragment!r}")


# ── Tests ─────────────────────────────────────────────────────────────────────


class TestAlarmArnDrift:
    """ALARM-ARN-DRIFT / KMS-NO-SRCARN: key policy SourceArns must equal alarm names."""

    def test_key_source_arns_match_alarm_names(self, template):
        """The two aws:SourceArn suffixes must equal both alarm AlarmName values.

        Mutation ALARM-ARN-DRIFT: rename failed-runs alarm but not the key policy
        ARN → suffix != AlarmName → FAILS ✓ caught.
        """
        # A missing helper is a failure, not a skip (review G3 cycle 4 Suggestion).
        from stacks.fwe_lake_retention import (
            _failed_runs_alarm_name,
            _missing_run_alarm_name,
        )

        expected_failed = _failed_runs_alarm_name(_STAGE)
        expected_missing = _missing_run_alarm_name(_STAGE)

        alarm_key = _find_alarm_key(template)
        cw_stmt = _cw_statement(alarm_key)
        conditions = cw_stmt.get("Condition", {})
        arn_like = conditions.get("ArnLike", {})
        source_arns_raw = arn_like.get("aws:SourceArn", [])
        if isinstance(source_arns_raw, (str, dict)):
            source_arns_raw = [source_arns_raw]

        suffixes = {_extract_arn_suffix(a) for a in source_arns_raw}
        assert expected_failed in suffixes, (
            f"Expected alarm ARN suffix {expected_failed!r} in key policy SourceArns; "
            f"got {suffixes!r}. Mutation ALARM-ARN-DRIFT: a rename of the alarm that "
            "doesn't update the key policy breaks KMS access for CloudWatch."
        )
        assert expected_missing in suffixes, (
            f"Expected alarm ARN suffix {expected_missing!r} in key policy SourceArns; "
            f"got {suffixes!r}."
        )

        # Cross-check against the actual AlarmName values in the template.
        actual_failed_name = _alarm_name_from_template(template, "failed-runs")
        actual_missing_name = _alarm_name_from_template(template, "missing-run")
        assert expected_failed == actual_failed_name, (
            f"_failed_runs_alarm_name({_STAGE!r})={expected_failed!r} but alarm's "
            f"AlarmName={actual_failed_name!r}; both must come from the same function."
        )
        assert expected_missing == actual_missing_name, (
            f"_missing_run_alarm_name({_STAGE!r})={expected_missing!r} but alarm's "
            f"AlarmName={actual_missing_name!r}."
        )

    def test_key_cloudwatch_statement_has_arnlike_condition(self, template):
        """The CloudWatch KMS statement must carry an ArnLike condition.

        Mutation KMS-NO-SRCARN: remove the ArnLike block → any CloudWatch alarm
        in the account can use the key, not just our two alarms.
        """
        alarm_key = _find_alarm_key(template)
        cw_stmt = _cw_statement(alarm_key)
        conditions = cw_stmt.get("Condition", {})
        assert "ArnLike" in conditions, (
            f"CloudWatch statement on alarm key must have an ArnLike condition; "
            f"got conditions: {conditions!r}. Mutation KMS-NO-SRCARN: removing "
            "ArnLike lets any CloudWatch alarm in the account use this key."
        )
        source_arns = conditions["ArnLike"].get("aws:SourceArn")
        assert source_arns, (
            "ArnLike condition must include aws:SourceArn; got nothing."
        )


class TestJobDimMatchesAlarm:
    """JOB-DIM: run_retention's RunSucceeded dimensions must equal the alarm's Dimensions.

    If the job emits extra dimensions (e.g. Job=retention), the alarm (which
    watches Stage= only) never sees matching data points and stays in ALARM
    permanently, silencing future missed-run notifications.
    """

    def test_run_retention_dimensions_match_alarm(self, template):
        """Drive run_retention with a fake CloudWatch client; compare RunSucceeded dims.

        Mutation JOB-DIM: add {"Name": "Job", "Value": "retention"} to
        run_succeeded_dimensions in retention_job.py → job_dims != alarm_dims
        → FAILS ✓ caught.
        """
        import retention_job
        from retention_job import run_retention

        # 1. Extract the missing-run alarm's Dimensions from the template.
        alarms = _resources(template, "AWS::CloudWatch::Alarm")
        missing = [
            a for a in alarms.values()
            if "missing-run" in str(a.get("Properties", {}).get("AlarmName", ""))
        ]
        assert missing, "No missing-run alarm found in template"
        alarm_dims = missing[0]["Properties"].get("Dimensions", [])
        # Normalise to plain dicts for comparison.
        alarm_dims_plain = [{"Name": d["Name"], "Value": d["Value"]} for d in alarm_dims]

        # 2. Run run_retention with mocked process_table (no Spark needed).
        def _fake_process_table(spark, catalog, database, table_name, partition_col,
                                 cutoff, app_id, dry_run):
            return {
                "table": table_name,
                "partition_col": partition_col,
                "dry_run": dry_run,
                "sql": "DELETE ...",
                "partitions_deleted": 2,
                "deleted_data_files": 4,
                "deleted_records": 100,
                "snapshot_id": 12345,
                "ok": True,
                "reason": "ok",
            }

        mock_cw = MagicMock()
        mock_spark = MagicMock()

        with patch.object(retention_job, "process_table", side_effect=_fake_process_table):
            run_retention(
                mock_spark, mock_cw,
                stage=_STAGE,
                lake_bucket="test-bucket",
                database=f"cms_{_STAGE}_fwe_lake",
                retention_days=730,
                dry_run=False,
            )

        # 3. Find the non-dry-run RunSucceeded call.
        job_dims: list[dict] | None = None
        for call in mock_cw.put_metric_data.call_args_list:
            kwargs = call.kwargs if call.kwargs else {}
            for md in kwargs.get("MetricData", []):
                if md["MetricName"] == "RunSucceeded":
                    dims = md.get("Dimensions", [])
                    # Non-dry-run RunSucceeded has no DryRun dimension.
                    if not any(d["Name"] == "DryRun" for d in dims):
                        job_dims = [{"Name": d["Name"], "Value": d["Value"]} for d in dims]

        assert job_dims is not None, (
            "run_retention did not emit a non-dry-run RunSucceeded metric"
        )
        assert job_dims == alarm_dims_plain, (
            f"run_retention emitted RunSucceeded with dims {job_dims!r} "
            f"but the alarm watches dims {alarm_dims_plain!r}. "
            "Mutation JOB-DIM: extra dimensions make the metric invisible to the alarm."
        )


class TestStageValidation:
    """FweLakeStack refuses a stage outside ^[a-z][a-z0-9]*$ at synth time."""

    def test_hyphen_stage_raises_at_synth(self):
        """Mutation hyphen-stage-allowed: allow hyphens → test fails ✓ caught.

        The stage validation check runs BEFORE Lambda bundling, so this test
        does not trigger the .build directory issue.
        """
        try:
            from aws_cdk import App, Environment
            from stacks.fwe_lake_stack import FweLakeStack
        except ImportError as exc:
            pytest.skip(f"aws_cdk unavailable: {exc}")

        os.environ["DEPLOYMENT_STAGE"] = "my-stage"
        app = App(context={"fwe_lake_alarm_email": _ALARM_EMAIL})
        with pytest.raises(ValueError, match=r"\^\[a-z\]"):
            FweLakeStack(
                app,
                "cms-my-stage-fwe-lake",
                stage="my-stage",
                env=Environment(account=_ACCOUNT, region=_REGION),
            )

    def test_stage_regex_rejects_hyphens(self):
        """Pure-Python test: the _STAGE_RE pattern must reject hyphens.

        Mutation hyphen-stage-allowed: change regex to allow hyphens → test fails
        ✓ caught.  No CDK synth or Lambda bundling needed.
        """
        from stacks.fwe_lake_stack import _STAGE_RE

        # Valid stages
        for stage in ("staging", "prod", "dev", "v2", "a"):
            assert _STAGE_RE.match(stage), f"Expected {stage!r} to match ^[a-z][a-z0-9]*$"

        # Invalid stages
        for stage in ("my-stage", "My-Stage", "2bad", "-bad", ""):
            assert not _STAGE_RE.match(stage), (
                f"Expected {stage!r} NOT to match ^[a-z][a-z0-9]*$"
            )


# ===========================================================================
# F9.1 — Alarm key CloudWatch statement exact tests
#         (review-g3-cycle3.md Warning 1)
# ===========================================================================
# The existing tests only checked that each alarm name was `in` the SourceArn
# suffixes and that ArnLike was present, but did not check:
#   - the action set (catching KEY-CW-EXTRA-ACTION: kms:CreateGrant added)
#   - the full suffix set equality (catching KEY-SRCARN-WILD: :alarm:* added)
#   - the Condition structure (the full constraint)
#   - that exactly one CloudWatch statement exists on the key

class TestAlarmKeyCWStatementExact:
    """F9.1: alarm key CloudWatch statement must be exactly as specified.

    Mutants caught:
      KEY-SRCARN-WILD: :alarm:* SourceArn added → suffix set grows 2→3 → FAIL ✓
      KEY-CW-EXTRA-ACTION: kms:CreateGrant added → action set grows 2→3 → FAIL ✓
    """

    def test_alarm_key_exactly_one_cw_statement(self, template):
        """The alarm key must have exactly one cloudwatch.amazonaws.com statement.

        Guards against a widening that adds a second, more-permissive CW statement
        while leaving the first narrow one in place.  _cw_statement() returns only
        the first CloudWatch statement; without this guard, a second statement is
        invisible to all other tests in this file.
        """
        alarm_key = _find_alarm_key(template)
        stmts = alarm_key["Properties"]["KeyPolicy"].get("Statement", [])
        cw_stmts = [
            s for s in stmts
            if "cloudwatch.amazonaws.com" in json.dumps(s.get("Principal", {}))
        ]
        assert len(cw_stmts) == 1, (
            f"Alarm key must have exactly 1 cloudwatch.amazonaws.com statement; "
            f"got {len(cw_stmts)}.  An extra permissive statement would let any "
            "CloudWatch alarm use the key regardless of the SourceArn condition."
        )

    def test_alarm_key_cw_action_set_exact(self, template):
        """Alarm key CW statement must allow exactly {kms:GenerateDataKey*, kms:Decrypt}.

        KEY-CW-EXTRA-ACTION caught: kms:CreateGrant added →
        action set grows to 3 elements → == assertion fails ✓.

        kms:CreateGrant would allow CloudWatch (or anything that obtains a grant
        via the alarm key) to delegate decryption to arbitrary principals.
        """
        alarm_key = _find_alarm_key(template)
        cw_stmt = _cw_statement(alarm_key)
        actions = cw_stmt.get("Action", [])
        if isinstance(actions, str):
            actions = [actions]
        action_set = set(actions)
        expected = {"kms:GenerateDataKey*", "kms:Decrypt"}
        assert action_set == expected, (
            f"Alarm key CW statement actions must be exactly {sorted(expected)}; "
            f"got {sorted(action_set)!r}.\n"
            "KEY-CW-EXTRA-ACTION: kms:CreateGrant added → 3 actions → FAIL ✓."
        )

    def test_alarm_key_cw_srcarn_set_exact(self, template):
        """The aws:SourceArn suffix set must equal EXACTLY the two alarm names.

        KEY-SRCARN-WILD caught: :alarm:* added as a third SourceArn →
        suffix set grows from 2 to 3 elements → == assertion fails ✓.

        The existing test_key_source_arns_match_alarm_names checks only that each
        alarm name is `in` the suffix set; it passes when KEY-SRCARN-WILD adds a
        wildcard third entry.  This test requires set equality.
        """
        # A missing helper is a failure, not a skip (review G3 cycle 4 Suggestion).
        from stacks.fwe_lake_retention import (
            _failed_runs_alarm_name,
            _missing_run_alarm_name,
        )

        expected_suffixes = {
            _failed_runs_alarm_name(_STAGE),
            _missing_run_alarm_name(_STAGE),
        }

        alarm_key = _find_alarm_key(template)
        cw_stmt = _cw_statement(alarm_key)
        conditions = cw_stmt.get("Condition", {})
        arn_like = conditions.get("ArnLike", {})
        source_arns_raw = arn_like.get("aws:SourceArn", [])
        if isinstance(source_arns_raw, (str, dict)):
            source_arns_raw = [source_arns_raw]

        suffixes = {_extract_arn_suffix(a) for a in source_arns_raw}
        assert suffixes == expected_suffixes, (
            f"aws:SourceArn suffix set must be exactly "
            f"{sorted(expected_suffixes)!r}; got {sorted(str(s) for s in suffixes)!r}.\n"
            "KEY-SRCARN-WILD: :alarm:* added as a third SourceArn → "
            "set grows from 2 to 3 → FAIL ✓."
        )

    def test_alarm_key_cw_condition_exact(self, template):
        """Alarm key CW statement Condition must have exactly StringEquals + ArnLike keys.

        Checks the full Condition structure:
          - Exactly 2 top-level keys: StringEquals and ArnLike
          - StringEquals has exactly aws:SourceAccount (the account ID)
          - ArnLike has exactly aws:SourceArn

        Catches mutants that widen the Condition (e.g. removing StringEquals to
        allow cross-account use, or adding an extra key that could override intent).
        """
        alarm_key = _find_alarm_key(template)
        cw_stmt = _cw_statement(alarm_key)
        cond = cw_stmt.get("Condition", {})

        assert set(cond.keys()) == {"StringEquals", "ArnLike"}, (
            f"Alarm key CW statement Condition must have exactly keys "
            f"{{'StringEquals', 'ArnLike'}}; got {set(cond.keys())!r}."
        )

        str_eq = cond.get("StringEquals", {})
        assert set(str_eq.keys()) == {"aws:SourceAccount"}, (
            f"Condition.StringEquals must have exactly key aws:SourceAccount; "
            f"got {set(str_eq.keys())!r}."
        )
        assert str_eq["aws:SourceAccount"] == _ACCOUNT, (
            f"Condition.StringEquals.aws:SourceAccount must be {_ACCOUNT!r}; "
            f"got {str_eq['aws:SourceAccount']!r}."
        )

        arn_like = cond.get("ArnLike", {})
        assert set(arn_like.keys()) == {"aws:SourceArn"}, (
            f"Condition.ArnLike must have exactly key aws:SourceArn; "
            f"got {set(arn_like.keys())!r}."
        )


# ===========================================================================
# F22.1 — W5: subset run dimensions don't match the missing-run alarm
# ===========================================================================


class TestSubsetRunDimsDontMatchAlarm:
    """W5: a run with tables=... emits Tables=<list> so the missing-run alarm ignores it.

    The alarm watches exactly {Stage: <stage>}.  A subset run emits {Stage: <stage>,
    Tables: <list>}.  CloudWatch's dimension matching requires an exact match of the
    specified dimension set, so the subset run's data point is invisible to the alarm.

    Mutation F22.1-MF4 (Tables dimension dropped): subset run emits only {Stage: <stage>}
    → it matches the alarm → falsely counted as a daily full run → test fails.
    """

    def test_selftest_run_dimensions_dont_match_alarm(self, template):
        """Selftest run's RunSucceeded dims must NOT equal the alarm's Dimensions.

        F22.1-MF4 catch: Tables dimension dropped from subset run → both runs emit
        {Stage: staging} → job_dims == alarm_dims_set → assertion fails.
        """
        import retention_job
        from retention_job import run_retention

        # 1. Extract the missing-run alarm's Dimensions from the template.
        alarms = _resources(template, "AWS::CloudWatch::Alarm")
        missing = [
            a for a in alarms.values()
            if "missing-run" in str(a.get("Properties", {}).get("AlarmName", ""))
        ]
        assert missing, "No missing-run alarm found in template"
        alarm_dims = missing[0]["Properties"].get("Dimensions", [])
        alarm_dims_set = frozenset(
            (d["Name"], d["Value"]) for d in alarm_dims
        )

        # 2. Run a selftest subset run.
        def _fake_process_table(spark, catalog, database, table_name, partition_col,
                                 cutoff, app_id, dry_run):
            return {
                "table": table_name,
                "partition_col": partition_col,
                "dry_run": dry_run,
                "sql": "DELETE ...",
                "partitions_deleted": 0,
                "deleted_data_files": 0,
                "deleted_records": 0,
                "snapshot_id": 12345,
                "ok": True,
                "reason": "ok",
            }

        mock_cw = MagicMock()
        mock_spark = MagicMock()

        with patch.object(retention_job, "process_table", side_effect=_fake_process_table):
            run_retention(
                mock_spark, mock_cw,
                stage=_STAGE,
                lake_bucket="test-bucket",
                database=f"cms_{_STAGE}_fwe_lake",
                retention_days=2,
                dry_run=False,
                tables=["selftest_retention"],  # subset run
            )

        # 3. Find the non-dry RunSucceeded dims from the selftest run.
        job_dims_set: frozenset | None = None
        for call in mock_cw.put_metric_data.call_args_list:
            kwargs = call.kwargs if call.kwargs else {}
            for md in kwargs.get("MetricData", []):
                if md["MetricName"] == "RunSucceeded":
                    dims = md.get("Dimensions", [])
                    if not any(d["Name"] == "DryRun" for d in dims):
                        job_dims_set = frozenset(
                            (d["Name"], d["Value"]) for d in dims
                        )

        assert job_dims_set is not None, (
            "run_retention(tables=['selftest_retention']) must emit RunSucceeded"
        )

        # Selftest dims must NOT match the alarm's dims (alarm would falsely count it).
        assert job_dims_set != alarm_dims_set, (
            f"Selftest run dims {sorted(job_dims_set)!r} must differ from alarm dims "
            f"{sorted(alarm_dims_set)!r}.  "
            "F22.1-MF4: Tables dimension dropped → selftest run matches alarm → "
            "daily alarm is never triggered by missing real runs."
        )

        # Selftest dims MUST include a Tables= entry.
        assert any(name == "Tables" for name, _ in job_dims_set), (
            f"Selftest run RunSucceeded must carry Tables dimension; got {sorted(job_dims_set)!r}."
        )

    def test_default_run_dimensions_still_match_alarm(self, template):
        """Default (tables=None) run's dims must still equal the alarm's Dimensions.

        Guard: adding Tables unconditionally would break the alarm's ability to detect
        a missing default run.  This test ensures the fix is scoped to subset runs.
        """
        import retention_job
        from retention_job import run_retention

        alarms = _resources(template, "AWS::CloudWatch::Alarm")
        missing = [
            a for a in alarms.values()
            if "missing-run" in str(a.get("Properties", {}).get("AlarmName", ""))
        ]
        assert missing, "No missing-run alarm found in template"
        alarm_dims = missing[0]["Properties"].get("Dimensions", [])
        alarm_dims_plain = [{"Name": d["Name"], "Value": d["Value"]} for d in alarm_dims]

        def _fake_process_table(spark, catalog, database, table_name, partition_col,
                                 cutoff, app_id, dry_run):
            return {
                "table": table_name,
                "partition_col": partition_col,
                "dry_run": dry_run,
                "sql": "DELETE ...",
                "partitions_deleted": 2,
                "deleted_data_files": 4,
                "deleted_records": 100,
                "snapshot_id": 12345,
                "ok": True,
                "reason": "ok",
            }

        mock_cw = MagicMock()
        mock_spark = MagicMock()

        with patch.object(retention_job, "process_table", side_effect=_fake_process_table):
            run_retention(
                mock_spark, mock_cw,
                stage=_STAGE,
                lake_bucket="test-bucket",
                database=f"cms_{_STAGE}_fwe_lake",
                retention_days=730,
                dry_run=False,
                # tables=None → default selection
            )

        job_dims: list[dict] | None = None
        for call in mock_cw.put_metric_data.call_args_list:
            kwargs = call.kwargs if call.kwargs else {}
            for md in kwargs.get("MetricData", []):
                if md["MetricName"] == "RunSucceeded":
                    dims = md.get("Dimensions", [])
                    if not any(d["Name"] == "DryRun" for d in dims):
                        job_dims = [{"Name": d["Name"], "Value": d["Value"]} for d in dims]

        assert job_dims is not None, "Default run must emit RunSucceeded"
        assert job_dims == alarm_dims_plain, (
            f"Default run dims {job_dims!r} must match alarm dims {alarm_dims_plain!r}."
        )
