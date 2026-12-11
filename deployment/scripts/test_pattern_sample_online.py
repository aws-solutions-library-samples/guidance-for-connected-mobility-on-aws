# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for ``deployment/scripts/pattern_sample_online.py`` (spec D10, task 4.2b).

Seven original mutant-killing assertions plus new tests for C1, C2, e15, e21, a4, W7.

No real AWS calls — botocore Stubbers and unittest.mock only.

Run::

    cd ~/cms-wt-sovd-reads
    .venv/bin/python -m pytest deployment/scripts/test_pattern_sample_online.py -q
"""
from __future__ import annotations

import json
import os
import sys
from unittest.mock import MagicMock, call, patch

import pytest

# Put deployment/scripts/ on sys.path so the module under test resolves.
_SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), "."))
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import pattern_sample_online as _mod  # noqa: E402
from pattern_sample_plan import affected_candidates, rank  # noqa: E402

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

STAGE = "test"
REGION = "us-west-2"
ADP_REGION = "us-east-1"
PATTERN_ID = "7490144238f0e429"  # pinned in facts.md
CODE_FAMILY = "P03"
WORKGROUP = "test-wg"
OUTPUT = "s3://test-bucket/results/"

# A minimal rank-1 DDB pattern row with 3 affected VINs.
_RANK1_ROW: dict = {
    "pattern_id": "row-001",
    "pattern_group_id": PATTERN_ID,
    "candidate_rank": 1,
    "affected_vins": ["MRDAZ01S0SR033L7G", "MRDN0000000000015", "MRDAZ01S0RC0170H0"],
    "run_date": "2026-11-10",
    "code_family": CODE_FAMILY,
}

_BASE_ARGS = [
    "--pattern-id", PATTERN_ID,
    "--stage", STAGE,
    "--athena-workgroup", WORKGROUP,
    "--athena-output", OUTPUT,
]

# ---------------------------------------------------------------------------
# Guard cleanup fixture
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _reset_process_guard():
    """Restore the original _make_api_call after every test."""
    yield
    from readonly_guard import _uninstall_process_guard_for_tests  # noqa: PLC0415
    _uninstall_process_guard_for_tests()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_plan_return() -> dict:
    return {
        "refused": False,
        "cars": [],
        "already_online": 0,
        "skipped": [],
        "agents_needed": 0,
    }


def _stub_all_readers(monkeypatch, *, plan_return=None, rank1_row=None) -> MagicMock:
    """Monkeypatch all reader functions in _mod to empty/minimal returns.

    Returns the ``plan`` mock so callers can inspect call_args.
    """
    row = rank1_row if rank1_row is not None else _RANK1_ROW
    monkeypatch.setattr(_mod, "_ddb_pattern_scan", lambda *a, **kw: [row])
    monkeypatch.setattr(_mod, "_run_athena", lambda *a, **kw: [])
    monkeypatch.setattr(_mod, "_vehicles", lambda *a, **kw: {})
    monkeypatch.setattr(_mod, "_cert_vins", lambda *a, **kw: frozenset())
    monkeypatch.setattr(_mod, "_polling_campaign_vins", lambda *a, **kw: frozenset())
    monkeypatch.setattr(_mod, "_running_agents", lambda *a, **kw: 0)
    monkeypatch.setattr(_mod, "_install_dry_run_guard", lambda *a, **kw: None)
    plan_mock = MagicMock(return_value=plan_return or _make_plan_return())
    monkeypatch.setattr(_mod, "plan", plan_mock)
    return plan_mock


def _mock_session(account: str = "123456789012") -> MagicMock:
    """Return a MagicMock boto3 Session whose STS client returns *account*."""
    mock_sts = MagicMock()
    mock_sts.get_caller_identity.return_value = {"Account": account}
    mock_sess = MagicMock()
    mock_sess.client.return_value = mock_sts
    mock_sess.resource.return_value = MagicMock()
    return mock_sess


# ---------------------------------------------------------------------------
# M1 — Athena reader follows NextToken
# ---------------------------------------------------------------------------


class TestAthenaRowsPagination:
    """M1: drop NextToken → only first page returned."""

    def test_reads_all_pages(self):
        """_athena_rows must follow NextToken until exhausted."""
        mock_athena = MagicMock()
        exec_id = "exec-abc"

        # Page 1: header + 1 data row + NextToken
        # Page 2: 1 data row + no NextToken
        mock_athena.get_query_results.side_effect = [
            {
                "ResultSet": {
                    "Rows": [
                        {"Data": [{"VarCharValue": "vin"}, {"VarCharValue": "code"}]},
                        {"Data": [{"VarCharValue": "VIN001"}, {"VarCharValue": "P0300"}]},
                    ]
                },
                "NextToken": "tok-page2",
            },
            {
                "ResultSet": {
                    "Rows": [
                        {"Data": [{"VarCharValue": "VIN002"}, {"VarCharValue": "P0171"}]},
                    ]
                },
            },
        ]

        rows = _mod._athena_rows(mock_athena, exec_id)

        # Both pages consumed
        assert mock_athena.get_query_results.call_count == 2, (
            "MUTANT M1: get_query_results called only once — NextToken not followed"
        )
        # Second call must carry the NextToken from page 1
        second_kwargs = mock_athena.get_query_results.call_args_list[1].kwargs
        assert second_kwargs.get("NextToken") == "tok-page2", (
            "MUTANT M1: second call missing NextToken"
        )
        # Both rows returned
        assert len(rows) == 2, f"MUTANT M1: got {len(rows)} rows, expected 2"
        assert {r["vin"] for r in rows} == {"VIN001", "VIN002"}

    def test_single_page_no_token(self):
        """_athena_rows works correctly when there is only one page."""
        mock_athena = MagicMock()
        mock_athena.get_query_results.return_value = {
            "ResultSet": {
                "Rows": [
                    {"Data": [{"VarCharValue": "vin"}]},
                    {"Data": [{"VarCharValue": "VIN003"}]},
                ]
            }
        }
        rows = _mod._athena_rows(mock_athena, "single")
        assert mock_athena.get_query_results.call_count == 1
        assert len(rows) == 1
        assert rows[0]["vin"] == "VIN003"


# ---------------------------------------------------------------------------
# M2 — DDB scan follows LastEvaluatedKey
# ---------------------------------------------------------------------------


class TestDdbScanPagination:
    """M2: drop LastEvaluatedKey follow → only first page returned."""

    def test_reads_all_pages(self):
        """_ddb_pattern_scan must follow LastEvaluatedKey until exhausted."""
        mock_ddb = MagicMock()
        mock_tbl = MagicMock()
        mock_ddb.Table.return_value = mock_tbl

        page1_item = {
            "pattern_id": "p1",
            "pattern_group_id": PATTERN_ID,
            "candidate_rank": 1,
        }
        page2_item = {
            "pattern_id": "p2",
            "pattern_group_id": PATTERN_ID,
            "candidate_rank": 2,
        }

        mock_tbl.scan.side_effect = [
            {
                "Items": [page1_item],
                "Count": 1,
                "LastEvaluatedKey": {"pattern_id": "p1"},
            },
            {
                "Items": [page2_item],
                "Count": 1,
            },
        ]

        rows = _mod._ddb_pattern_scan(mock_ddb, STAGE, PATTERN_ID)

        assert mock_tbl.scan.call_count == 2, (
            "MUTANT M2: scan called only once — LastEvaluatedKey not followed"
        )
        # Second call must have ExclusiveStartKey
        second_kwargs = mock_tbl.scan.call_args_list[1].kwargs
        assert second_kwargs.get("ExclusiveStartKey") == {"pattern_id": "p1"}, (
            "MUTANT M2: ExclusiveStartKey not passed on second scan call"
        )
        assert len(rows) == 2, f"MUTANT M2: got {len(rows)} rows, expected 2"

    def test_table_name(self):
        """The correct table name is used."""
        mock_ddb = MagicMock()
        mock_tbl = MagicMock()
        mock_ddb.Table.return_value = mock_tbl
        mock_tbl.scan.return_value = {"Items": [], "Count": 0}

        _mod._ddb_pattern_scan(mock_ddb, "staging", PATTERN_ID)
        mock_ddb.Table.assert_called_once_with("adp-staging-fault-patterns")


# ---------------------------------------------------------------------------
# M3 — Dry run installs the guard
# ---------------------------------------------------------------------------


class TestDryRunGuard:
    """M3: guard not installed → writes not refused in dry-run mode."""

    def test_dry_run_calls_install_guard(self, monkeypatch):
        """main() in dry-run mode must call _install_dry_run_guard exactly once."""
        # Stub all readers first (which sets guard to a no-op), then override
        # the guard with our capture function so its call is recorded.
        _stub_all_readers(monkeypatch)

        guard_calls: list[set] = []

        def _capture_guard(allowed_sql: set) -> None:
            guard_calls.append(allowed_sql)

        # Override the no-op set by _stub_all_readers with the capture function.
        monkeypatch.setattr(_mod, "_install_dry_run_guard", _capture_guard)

        with patch("boto3.Session", return_value=_mock_session()):
            result = _mod.main(_BASE_ARGS)

        assert result == 0
        assert len(guard_calls) == 1, (
            f"MUTANT M3: _install_dry_run_guard called {len(guard_calls)} times, "
            "expected 1"
        )
        assert isinstance(guard_calls[0], set), (
            "MUTANT M3: guard not passed a set for allowed_sql"
        )

    def test_apply_does_not_install_guard(self, monkeypatch):
        """--apply must NOT install the dry-run guard."""
        guard_calls: list = []
        monkeypatch.setattr(_mod, "_install_dry_run_guard", lambda *a: guard_calls.append(a))
        _stub_all_readers(monkeypatch)

        apply_mock = MagicMock(return_value={"status": "done", "manifest": "/home/test/m.json"})
        with patch("boto3.Session", return_value=_mock_session()), \
             patch("pattern_sample_apply.apply_plan", apply_mock):
            _mod.main([*_BASE_ARGS, "--apply", "--account-id", "123456789012"])

        assert len(guard_calls) == 0, (
            "MUTANT M3: guard installed in --apply mode (should not be)"
        )


# ---------------------------------------------------------------------------
# M4 — Guard refuses SQL not in allowed_sql
# ---------------------------------------------------------------------------


class TestGuardSqlCheck:
    """M4: SQL check removed → any Athena SQL is allowed."""

    def test_guard_refuses_non_allowed_sql(self):
        """Guard must refuse StartQueryExecution for SQL not in allowed_sql."""
        from readonly_guard import ReadOnlyViolation  # noqa: PLC0415

        import boto3  # noqa: PLC0415

        allowed: set[str] = {"SELECT 1"}
        _mod._install_dry_run_guard(allowed)

        client = boto3.client("athena", region_name=ADP_REGION)
        with pytest.raises(ReadOnlyViolation, match="not in allowed_sql"):
            client.start_query_execution(
                QueryString="SELECT * FROM evil_table",
                WorkGroup=WORKGROUP,
                ResultConfiguration={"OutputLocation": OUTPUT},
            )

    def test_guard_admits_allowed_sql_via_set_mutation(self):
        """SQL added to allowed_sql after guard installation is admitted.

        This tests the live-reference semantics — the guard closure must check
        the set at call time, not at installation time.
        """
        from botocore.stub import Stubber  # noqa: PLC0415
        from readonly_guard import ReadOnlyViolation  # noqa: PLC0415

        import boto3  # noqa: PLC0415

        allowed: set[str] = set()
        _mod._install_dry_run_guard(allowed)

        client = boto3.client("athena", region_name=ADP_REGION)

        # Before adding: refused
        with pytest.raises(ReadOnlyViolation):
            client.start_query_execution(
                QueryString="SELECT 42",
                WorkGroup=WORKGROUP,
                ResultConfiguration={"OutputLocation": OUTPUT},
            )

        # Add the SQL, then try with a Stubber (guard will pass, stubber replies)
        allowed.add("SELECT 42")
        with Stubber(client) as stub:
            stub.add_response(
                "start_query_execution",
                {"QueryExecutionId": "qid-42", "ResponseMetadata": {"HTTPStatusCode": 200, "RequestId": "r"}},
            )
            resp = client.start_query_execution(
                QueryString="SELECT 42",
                WorkGroup=WORKGROUP,
                ResultConfiguration={"OutputLocation": OUTPUT},
            )
            assert resp["QueryExecutionId"] == "qid-42"

    def test_guard_refuses_non_read_writes(self):
        """Guard refuses non-read DynamoDB operations."""
        from readonly_guard import ReadOnlyViolation  # noqa: PLC0415

        import boto3  # noqa: PLC0415

        _mod._install_dry_run_guard(set())
        ddb = boto3.client("dynamodb", region_name=REGION)

        with pytest.raises(ReadOnlyViolation, match="dry run refused"):
            ddb.put_item(TableName="x", Item={"k": {"S": "v"}})


# ---------------------------------------------------------------------------
# M5 — --apply checks the STS account
# ---------------------------------------------------------------------------


class TestApplyAccountCheck:
    """M5: account check removed → wrong-account apply proceeds past the check."""

    def test_wrong_account_returns_2(self, monkeypatch):
        """--apply with a wrong --account-id must return exit code 2."""
        # Mock all readers so main() would succeed past the check if it's removed
        _stub_all_readers(monkeypatch)

        mock_sts = MagicMock()
        mock_sts.get_caller_identity.return_value = {"Account": "111111111111"}
        mock_sess = MagicMock()
        mock_sess.client.return_value = mock_sts

        with patch("boto3.Session", return_value=mock_sess):
            result = _mod.main(
                [
                    *_BASE_ARGS,
                    "--apply",
                    "--account-id", "987654321098",  # does NOT match
                ]
            )

        assert result == 2, (
            f"MUTANT M5: expected exit 2 for wrong account, got {result}"
        )

    def test_correct_account_proceeds(self, monkeypatch):
        """--apply with the correct account must pass the check and proceed."""
        _stub_all_readers(monkeypatch)

        mock_sts = MagicMock()
        mock_sts.get_caller_identity.return_value = {"Account": "123456789012"}
        mock_sess = MagicMock()
        mock_sess.client.return_value = mock_sts

        apply_mock = MagicMock(return_value={"status": "done", "manifest": "/home/test/m.json"})
        with patch("boto3.Session", return_value=mock_sess), \
             patch("pattern_sample_apply.apply_plan", apply_mock):
            result = _mod.main(
                [
                    *_BASE_ARGS,
                    "--apply",
                    "--account-id", "123456789012",  # matches
                ]
            )

        # Proceeds past the account check; exits 0 (dry-run-equivalent with stubbed readers)
        assert result == 0

    def test_apply_without_account_id_returns_2(self):
        """--apply without --account-id must return exit code 2 immediately."""
        result = _mod.main([*_BASE_ARGS, "--apply"])
        assert result == 2


# ---------------------------------------------------------------------------
# M6 — Certificate reader projects only vehicleId
# ---------------------------------------------------------------------------


class TestCertVinsProjection:
    """M6: extra field in ProjectionExpression → sensitive data accessed."""

    def test_only_vehicleid_in_projection(self):
        """_cert_vins must use ProjectionExpression='vehicleId' only."""
        mock_ddb = MagicMock()
        mock_tbl = MagicMock()
        mock_ddb.Table.return_value = mock_tbl
        mock_tbl.scan.return_value = {
            "Items": [{"vehicleId": "VIN001"}, {"vehicleId": "VIN002"}],
            "Count": 2,
        }

        result = _mod._cert_vins(mock_ddb, STAGE)

        assert result == frozenset({"VIN001", "VIN002"})
        assert mock_tbl.scan.called, "MUTANT M6: scan not called"
        kw = mock_tbl.scan.call_args.kwargs
        proj = kw.get("ProjectionExpression", "")
        assert proj == "vehicleId", (
            f"MUTANT M6: ProjectionExpression is {proj!r}, expected 'vehicleId'"
        )
        assert "certificateId" not in proj, (
            "MUTANT M6: certificateId must not appear in ProjectionExpression"
        )
        assert "privateKey" not in proj, (
            "MUTANT M6: privateKey must not appear in ProjectionExpression"
        )

    def test_cert_table_name(self):
        """_cert_vins uses the correct table name."""
        mock_ddb = MagicMock()
        mock_tbl = MagicMock()
        mock_ddb.Table.return_value = mock_tbl
        mock_tbl.scan.return_value = {"Items": [], "Count": 0}

        _mod._cert_vins(mock_ddb, "staging")
        mock_ddb.Table.assert_called_once_with("cms-staging-storage-vehicle-certificates")

    def test_cert_scan_follows_pagination(self):
        """_cert_vins follows LastEvaluatedKey when cert table has multiple pages."""
        mock_ddb = MagicMock()
        mock_tbl = MagicMock()
        mock_ddb.Table.return_value = mock_tbl
        mock_tbl.scan.side_effect = [
            {
                "Items": [{"vehicleId": "VIN001"}],
                "Count": 1,
                "LastEvaluatedKey": {"vehicleId": "VIN001"},
            },
            {
                "Items": [{"vehicleId": "VIN002"}],
                "Count": 1,
            },
        ]

        result = _mod._cert_vins(mock_ddb, STAGE)

        assert mock_tbl.scan.call_count == 2
        assert result == frozenset({"VIN001", "VIN002"})


# ---------------------------------------------------------------------------
# M7 — plan() receives the correct kwargs
# ---------------------------------------------------------------------------


class TestPlanKwargs:
    """M7: plan() passed wrong kwargs — e.g., want_affected off by one."""

    def test_plan_called_with_exact_kwargs(self, monkeypatch):
        """plan() must receive kwargs that exactly match the CLI args and reader outputs."""
        plan_mock = _stub_all_readers(monkeypatch, rank1_row=_RANK1_ROW)

        with patch("boto3.Session", return_value=_mock_session()):
            result = _mod.main(
                [
                    *_BASE_ARGS,
                    "--affected", "3",
                    "--controls", "2",
                ]
            )

        assert result == 0
        assert plan_mock.called, "MUTANT M7: plan() not called"
        kw = plan_mock.call_args.kwargs

        # pattern_group_id must be the CLI arg, not mangled
        assert kw["pattern_group_id"] == PATTERN_ID, (
            f"MUTANT M7: pattern_group_id={kw['pattern_group_id']!r}, expected {PATTERN_ID!r}"
        )
        # want_affected and want_controls come directly from --affected / --controls
        assert kw["want_affected"] == 3, (
            f"MUTANT M7: want_affected={kw['want_affected']}, expected 3"
        )
        assert kw["want_controls"] == 2, (
            f"MUTANT M7: want_controls={kw['want_controls']}, expected 2"
        )
        # code_family comes from the DDB row
        assert kw["code_family"] == CODE_FAMILY, (
            f"MUTANT M7: code_family={kw['code_family']!r}, expected {CODE_FAMILY!r}"
        )
        # affected_ranked is the ranked output of the DDB row's affected_vins
        expected_affected = affected_candidates(_RANK1_ROW)
        assert kw["affected_ranked"] == expected_affected, (
            f"MUTANT M7: affected_ranked mismatch.\n"
            f"  got:      {kw['affected_ranked']}\n"
            f"  expected: {expected_affected}"
        )
        # With _run_athena returning [] (no controls), controls_ranked is []
        assert kw["controls_ranked"] == [], (
            f"MUTANT M7: controls_ranked={kw['controls_ranked']!r}, expected []"
        )
        # Empty reader mocks produce empty / zero values
        assert kw["vehicles"] == {}
        assert kw["cert_vins"] == frozenset()
        assert kw["open_codes"] == {}
        assert kw["polling_campaign_vins"] == frozenset()
        assert kw["running_agents"] == 0
        # run_id must be passed (new required kwarg for sibling coder's plan changes)
        assert "run_id" in kw, "MUTANT M7: run_id not passed to plan()"
        assert isinstance(kw["run_id"], str), "run_id must be a string"
        assert kw["run_id"].startswith("psso-"), (
            f"run_id format: expected psso-..., got {kw['run_id']!r}"
        )

    def test_plan_kwargs_with_defaults(self, monkeypatch):
        """Default --affected 5 and --controls 3 are passed correctly."""
        plan_mock = _stub_all_readers(monkeypatch)

        with patch("boto3.Session", return_value=_mock_session()):
            _mod.main(_BASE_ARGS)  # no --affected / --controls → defaults

        kw = plan_mock.call_args.kwargs
        assert kw["want_affected"] == 5, (
            f"MUTANT M7: default want_affected={kw['want_affected']}, expected 5"
        )
        assert kw["want_controls"] == 3, (
            f"MUTANT M7: default want_controls={kw['want_controls']}, expected 3"
        )


# ---------------------------------------------------------------------------
# Additional correctness tests
# ---------------------------------------------------------------------------


class TestUnknownPattern:
    """Exit code 1 when no rank-1 row exists for the pattern."""

    def test_no_rank1_row_returns_1(self, monkeypatch):
        monkeypatch.setattr(_mod, "_ddb_pattern_scan", lambda *a, **kw: [])
        monkeypatch.setattr(_mod, "_install_dry_run_guard", lambda *a: None)

        with patch("boto3.Session", return_value=_mock_session()):
            result = _mod.main(_BASE_ARGS)

        assert result == 1


class TestPatternIdValidation:
    """--pattern-id must match ^[0-9a-f]{16}$."""

    @pytest.mark.parametrize(
        "bad_id",
        [
            "not_hex_at_all",          # non-hex chars
            "7490144238f0e42",          # too short (15)
            "7490144238f0e4290",        # too long (17)
            "7490144238F0E429",         # uppercase (not allowed)
            "",
        ],
    )
    def test_bad_pattern_id_returns_2(self, bad_id):
        result = _mod.main(
            [
                "--pattern-id", bad_id,
                "--athena-workgroup", WORKGROUP,
                "--athena-output", OUTPUT,
            ]
        )
        assert result == 2


class TestRunningAgents:
    """_running_agents follows ECS nextToken pagination."""

    def test_follows_pagination(self):
        mock_ecs = MagicMock()
        mock_ecs.list_tasks.side_effect = [
            {"taskArns": ["arn:task:1", "arn:task:2"], "nextToken": "tok2"},
            {"taskArns": ["arn:task:3"]},
        ]

        count = _mod._running_agents(mock_ecs, STAGE)

        assert count == 3, f"Expected 3 running tasks, got {count}"
        assert mock_ecs.list_tasks.call_count == 2
        second_kw = mock_ecs.list_tasks.call_args_list[1].kwargs
        assert second_kw.get("nextToken") == "tok2"

    def test_cluster_and_family_names(self):
        mock_ecs = MagicMock()
        mock_ecs.list_tasks.return_value = {"taskArns": []}

        _mod._running_agents(mock_ecs, "staging")

        kw = mock_ecs.list_tasks.call_args.kwargs
        assert kw["cluster"] == "cms-staging-simulation"
        assert kw["family"] == "cms-staging-fwe-agent"
        assert kw["desiredStatus"] == "RUNNING"


# ---------------------------------------------------------------------------
# C1 — CLI --cleanup calls stop per started car (never leaves agents running)
# ---------------------------------------------------------------------------


class TestCleanupCLI:
    """C1: CLI --cleanup path calls stop for each started car."""

    def test_cleanup_calls_stop_per_started_car(self, monkeypatch, tmp_path):
        """C1: --cleanup via main() calls agent/stop once per started car.

        Before the fix, invoke_sim=None was passed to cleanup(), causing TypeError
        and skipping every stop.  After the fix, invoke_sim is built from
        _default_invoke_sim and each started car gets a stop call.
        """
        vin_a = "AAAAAAAAAAAAAAAA1"
        vin_c = "CCCCCCCCCCCCCCCC1"
        manifest = tmp_path / "pso-manifest.json"
        manifest.write_text(json.dumps({
            "stage": STAGE,
            "run_id": "psso-test",
            "log": [
                {"vin": vin_a, "role": "affected", "op": "start", "step": "done"},
                {"vin": vin_c, "role": "control", "op": "start", "step": "done"},
            ],
        }))

        stop_calls: list[str] = []

        # Patch _default_invoke_sim so stop calls are captured without real AWS.
        def _fake_invoke_sim_factory(session, stage):
            def invoke(path, body):
                if "agent/stop" in path:
                    stop_calls.append(body.get("vehicleId", ""))
                return 200, {"scope": "vehicle"}
            return invoke

        import pattern_sample_apply as _apply_mod
        monkeypatch.setattr(_apply_mod, "_default_invoke_sim", _fake_invoke_sim_factory)

        with patch("boto3.Session", return_value=_mock_session()):
            result = _mod.main([
                "--pattern-id", PATTERN_ID,
                "--cleanup",
                "--manifest", str(manifest),
                "--account-id", "123456789012",
                "--stage", STAGE,
            ])

        assert result == 0, f"C1: expected exit 0, got {result}"
        assert len(stop_calls) == 2, (
            f"C1: expected 2 stop calls for 2 started cars, got {len(stop_calls)}: {stop_calls}"
        )
        assert set(stop_calls) == {vin_a, vin_c}, (
            f"C1: stop calls should cover both VINs. Got: {stop_calls}"
        )

    def test_cleanup_requires_account_id(self, tmp_path):
        """W3: --cleanup without --account-id returns exit 2."""
        manifest = tmp_path / "m.json"
        manifest.write_text("{}")
        result = _mod.main([
            "--pattern-id", PATTERN_ID,
            "--cleanup",
            "--manifest", str(manifest),
            # no --account-id
        ])
        assert result == 2

    def test_cleanup_no_athena_args_needed(self, monkeypatch, tmp_path):
        """C1: --cleanup does not require --athena-workgroup or --athena-output."""
        vin_a = "AAAAAAAAAAAAAAAA1"
        manifest = tmp_path / "pso-manifest.json"
        manifest.write_text(json.dumps({
            "stage": STAGE,
            "log": [
                {"vin": vin_a, "role": "affected", "op": "fault_state",
                 "step": "done", "requestId": "req-1"},
            ],
        }))

        import pattern_sample_apply as _apply_mod
        monkeypatch.setattr(
            _apply_mod, "_default_invoke_sim",
            lambda sess, stage: (lambda p, b: (200, {"scope": "vehicle"})),
        )

        with patch("boto3.Session", return_value=_mock_session()):
            # Intentionally no --athena-workgroup or --athena-output
            result = _mod.main([
                "--pattern-id", PATTERN_ID,
                "--cleanup",
                "--manifest", str(manifest),
                "--account-id", "123456789012",
                "--stage", STAGE,
            ])

        # Should not return 2 (would mean Athena args were required)
        assert result in (0, 1), (
            f"C1: --cleanup returned exit {result}; Athena args must NOT be required for cleanup"
        )


# ---------------------------------------------------------------------------
# C2 — Dry-run prints verbose per-car output (pinned)
# ---------------------------------------------------------------------------


class TestDryRunVerboseOutput:
    """C2: dry run prints one line per car, skipped, running/needed/cap, manifest path."""

    def test_dry_run_pinned_output(self, monkeypatch, capsys):
        """C2: exact dry-run stdout is pinned for a known 2-car plan."""
        plan_return = {
            "refused": False,
            "cars": [
                {
                    "vin": "AAAAAAAAAAAAAAAA1",
                    "role": "affected",
                    "mint_certificate": True,
                    "fault_codes": ["P1AB"],
                    "fault_state": {
                        "ecus": {"0": {"dtcs": ["P1AB"]}},
                        "setBy": "pattern-sample-online",
                        "requestId": "req-1",
                    },
                    "start_agent": True,
                },
                {
                    "vin": "CCCCCCCCCCCCCCCC1",
                    "role": "control",
                    "mint_certificate": False,
                    "fault_codes": None,
                    "fault_state": None,
                    "start_agent": True,
                },
            ],
            "skipped": [
                {"vin": "SSSSSSSSSSSSSSSS1", "reason": "not_demo_fleet"},
            ],
            "already_online": 0,
            "agents_needed": 2,
        }
        _stub_all_readers(monkeypatch, plan_return=plan_return)
        # running_count must be fixed for a pinned test
        monkeypatch.setattr(_mod, "_running_agents", lambda *a, **kw: 3)

        with patch("boto3.Session", return_value=_mock_session()):
            result = _mod.main([
                *_BASE_ARGS,
                "--manifest", "/tmp/pso-pinned.json",
            ])

        assert result == 0
        captured = capsys.readouterr()
        stdout = captured.out

        expected = (
            "DRY RUN — 2 car(s) — pattern 7490144238f0e429\n"
            "  AAAAAAAAAAAAAAAA1  role=affected  mint=yes  codes=ecu0:[P1AB]  agent=yes\n"
            "  CCCCCCCCCCCCCCCC1  role=control  mint=no  codes=(none)  agent=yes\n"
            "skipped (1):\n"
            "  SSSSSSSSSSSSSSSS1  reason=not_demo_fleet\n"
            "running_agents=3  agents_needed=2  cap=10\n"
            "manifest: /tmp/pso-pinned.json\n"
        )
        assert stdout == expected, (
            "C2: dry-run output does not match pinned expected.\n"
            f"Expected:\n{expected!r}\n"
            f"Got:\n{stdout!r}"
        )

    def test_dry_run_no_cars_no_skipped(self, monkeypatch, capsys):
        """C2: dry run with empty plan shows 0 cars and skipped (0)."""
        _stub_all_readers(monkeypatch)
        monkeypatch.setattr(_mod, "_running_agents", lambda *a, **kw: 0)

        with patch("boto3.Session", return_value=_mock_session()):
            result = _mod.main([*_BASE_ARGS, "--manifest", "/tmp/pso-empty.json"])

        assert result == 0
        out = capsys.readouterr().out
        assert "DRY RUN — 0 car(s)" in out
        assert "skipped (0):" in out
        assert "running_agents=0" in out
        assert "manifest: /tmp/pso-empty.json" in out


# ---------------------------------------------------------------------------
# e15 — CLI ranks controls with rank() not sorted()
# ---------------------------------------------------------------------------


class TestControlsRankedWithRank:
    """e15: CLI uses rank() to order controls, not sorted()."""

    def test_controls_ranked_with_rank_function(self, monkeypatch):
        """e15: controls_ranked in plan() kwargs uses rank(), not sorted()."""
        # 3 VINs that are very likely to have different rank vs sorted order
        ctrl_vins = [
            "MRDAZ01S0RC0170H0",  # from _RANK1_ROW affected (also valid ctrl shape)
            "AAAAAAAAAAAAAAAA1",
            "ZZZZZZZZZZZZZZZZ1",   # 16 Z's + 1 = 17 chars, valid
        ]
        expected_ranked = rank(PATTERN_ID, ctrl_vins)

        # Verify this test is non-vacuous: rank order differs from sorted order
        # (If they're the same by chance, the test still passes for the right reasons)
        sorted_vins = sorted(ctrl_vins)

        plan_mock = _stub_all_readers(monkeypatch)
        # Return ctrl_vins from Athena
        monkeypatch.setattr(
            _mod, "_run_athena",
            lambda *a, **kw: [{"vin": v} for v in ctrl_vins],
        )
        monkeypatch.setattr(_mod, "modal_model_year", lambda rows: ("HONDA", 2024))

        with patch("boto3.Session", return_value=_mock_session()):
            _mod.main(_BASE_ARGS)

        kw = plan_mock.call_args.kwargs
        got_ranked = kw["controls_ranked"]

        assert got_ranked == expected_ranked, (
            "e15: controls_ranked must use rank() ordering.\n"
            f"  got:    {got_ranked}\n"
            f"  rank(): {expected_ranked}\n"
            f"  sorted:{sorted_vins}"
        )

    def test_rank_function_is_called_for_controls(self, monkeypatch):
        """e15: rank() is called for controls (not sorted)."""
        ctrl_vins = ["AAAAAAAAAAAAAAAA1", "BBBBBBBBBBBBBBBB1", "CCCCCCCCCCCCCCCC1"]
        rank_calls: list = []

        original_rank = _mod.rank

        def _tracking_rank(pg, vins):
            rank_calls.append((pg, list(vins)))
            return original_rank(pg, vins)

        plan_mock = _stub_all_readers(monkeypatch)
        monkeypatch.setattr(_mod, "rank", _tracking_rank)
        monkeypatch.setattr(
            _mod, "_run_athena",
            lambda *a, **kw: [{"vin": v} for v in ctrl_vins],
        )
        monkeypatch.setattr(_mod, "modal_model_year", lambda rows: ("HONDA", 2024))

        with patch("boto3.Session", return_value=_mock_session()):
            _mod.main(_BASE_ARGS)

        # rank() must have been called with the pattern_id and control VINs
        assert rank_calls, "e15: rank() was not called for controls"
        assert any(PATTERN_ID == pg for pg, vins in rank_calls), (
            f"e15: rank() not called with PATTERN_ID. Got calls: {rank_calls}"
        )


# ---------------------------------------------------------------------------
# e21 — CLI passes family to control_sql
# ---------------------------------------------------------------------------


class TestControlSqlFamily:
    """e21: CLI passes code_family to control_sql (not empty string)."""

    def test_control_sql_receives_code_family(self, monkeypatch):
        """e21: control_sql is called with family=code_family from the pattern row."""
        family_seen: list[str] = []
        original_control_sql = _mod.control_sql

        def _capturing_control_sql(stage, model, year, *, excluded, family=""):
            family_seen.append(family)
            return original_control_sql(stage, model, year, excluded=excluded, family=family)

        _stub_all_readers(monkeypatch)
        monkeypatch.setattr(_mod, "control_sql", _capturing_control_sql)
        monkeypatch.setattr(_mod, "modal_model_year", lambda rows: ("HONDA", 2024))
        # Return at least one VIN so control_sql is called (if no ctrl rows, it's skipped)
        monkeypatch.setattr(
            _mod, "_run_athena",
            lambda *a, **kw: [{"vin": "AAAAAAAAAAAAAAAA1"}],
        )

        with patch("boto3.Session", return_value=_mock_session()):
            _mod.main(_BASE_ARGS)

        assert family_seen, "e21: control_sql was not called"
        assert family_seen[0] == CODE_FAMILY, (
            f"e21: expected family={CODE_FAMILY!r}, got {family_seen[0]!r}"
        )


# ---------------------------------------------------------------------------
# a4 — End-to-end dry run makes no write, no apply_plan, no file
# ---------------------------------------------------------------------------


class TestDryRunEndToEnd:
    """a4: end-to-end dry run makes no write call, never calls apply_plan, creates no file."""

    def test_dry_run_no_write_no_apply_plan_no_file(self, monkeypatch, tmp_path):
        """a4: dry run exits 0, calls no write ops, never calls apply_plan, writes no file."""
        # Set HOME so the default manifest path expands to a known temp location
        monkeypatch.setenv("HOME", str(tmp_path))

        plan_mock = _stub_all_readers(monkeypatch)
        apply_mock = MagicMock(return_value={"status": "done", "manifest": "x.json"})

        with patch("boto3.Session", return_value=_mock_session()), \
             patch("pattern_sample_apply.apply_plan", apply_mock):
            result = _mod.main(_BASE_ARGS)  # no --apply flag

        assert result == 0, f"a4: dry run should exit 0, got {result}"

        # apply_plan must NOT be called
        apply_mock.assert_not_called()

        # No JSON file should be created under the HOME temp dir
        created_files = list(tmp_path.glob("*.json"))
        assert created_files == [], (
            f"a4: dry run created file(s) under HOME: {created_files}"
        )


# ---------------------------------------------------------------------------
# W7 — vehicles and open codes read for full ranked list (up to 200 controls)
# ---------------------------------------------------------------------------


class TestVehiclesReadForFullList:
    """W7: vehicles and open codes are read for controls up to 200, not just want_controls."""

    def test_vehicles_read_for_all_control_candidates(self, monkeypatch):
        """W7: even with --controls 2, all 5 control candidates are read in _vehicles."""
        ctrl_vins = [
            "AAAAAAAAAAAAAAAA1",
            "BBBBBBBBBBBBBBBB1",
            "CCCCCCCCCCCCCCCC1",
            "DDDDDDDDDDDDDDDD1",
            "EEEEEEEEEEEEEEEE1",
        ]

        vehicles_seen: list[list] = []

        def _capturing_vehicles(ddb, stage, vins):
            vehicles_seen.append(list(vins))
            return {}

        plan_mock = _stub_all_readers(monkeypatch)
        monkeypatch.setattr(_mod, "_vehicles", _capturing_vehicles)
        monkeypatch.setattr(_mod, "modal_model_year", lambda rows: ("HONDA", 2024))
        monkeypatch.setattr(
            _mod, "_run_athena",
            lambda *a, **kw: [{"vin": v} for v in ctrl_vins],
        )

        with patch("boto3.Session", return_value=_mock_session()):
            _mod.main([*_BASE_ARGS, "--controls", "2"])  # only want 2

        assert vehicles_seen, "W7: _vehicles was not called"
        all_vins_read = set(vehicles_seen[0]) if vehicles_seen else set()

        # All 5 control candidates must be pre-read (not just the first 2)
        for vin in ctrl_vins:
            assert vin in all_vins_read, (
                f"W7: control VIN {vin!r} not in vehicles read. "
                "With --controls=2, old code only read the first 2; "
                "the fix reads all candidates the walk may reach (up to 200)."
            )



# ── Review g4 c2: run ids differ per run (n30); --cleanup account mismatch (n29) ──

def test_generate_run_id_differs_per_call():
    import pattern_sample_plan as _plan_mod
    a, b = _mod._generate_run_id(), _mod._generate_run_id()
    assert a != b
    assert _plan_mod._RUN_ID_RE.fullmatch(a) and _plan_mod._RUN_ID_RE.fullmatch(b), (a, b)


def test_cleanup_wrong_account_returns_2_and_calls_nothing(tmp_path):
    manifest = tmp_path / "m.json"
    manifest.write_text(json.dumps({"stage": STAGE, "log": [
        {"vin": "AAAAAAAAAAAAAAAA1", "role": "affected", "op": "start", "step": "done"}]}))
    import pattern_sample_apply as _apply_mod
    calls = []
    sess = _mock_session(account="111111111111")
    with patch("boto3.Session", return_value=sess), \
            patch.object(_apply_mod, "cleanup", side_effect=lambda *a, **k: calls.append(1)):
        result = _mod.main(["--pattern-id", PATTERN_ID, "--stage", STAGE, "--cleanup",
                            "--manifest", str(manifest), "--account-id", "123456789012"])
    assert result == 2
    assert calls == []
