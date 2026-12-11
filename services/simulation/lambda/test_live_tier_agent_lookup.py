# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for B-W2 rest: _check_running_tasks pagination + strict mode + ensure_agent safety.

Three properties verified (B-W2 lead 5):
  1. Agent found on page 2 of ListTasks (pagination with nextToken).
  2. 150 tasks described in two DescribeTasks calls (chunks of ≤ 100).
  3. strict lookup error → ensure_agent returns retryable False-start dict; _agent_start
     is NOT called.

Run:
    ../../.venv/bin/python -m pytest lambda/test_live_tier_agent_lookup.py -v
"""
from __future__ import annotations

import os
import sys
from unittest.mock import MagicMock, call, patch

# ── env vars must be set before simulation_lambda is imported ─────────────────
os.environ.setdefault("ECS_CLUSTER", "test-cluster")
os.environ.setdefault("WORKER_TASK_DEF", "cms-test-worker:1")
os.environ.setdefault("WORKER_SUBNETS", "subnet-aaa")
os.environ.setdefault("WORKER_SECURITY_GROUP", "sg-zzz")
os.environ.setdefault("SIMULATIONS_TABLE", "cms-test-simulations")
os.environ.setdefault("DEPLOYMENT_STAGE", "test")
os.environ.setdefault("AWS_REGION", "us-west-2")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")
os.environ.setdefault("FWE_TASK_DEF", "cms-test-fwe-agent")
os.environ.setdefault("FWE_SIM_TASK_DEF", "cms-test-fwe-simulator")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "test")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "test")

_LAMBDA_DIR = os.path.dirname(os.path.abspath(__file__))
if _LAMBDA_DIR not in sys.path:
    sys.path.insert(0, _LAMBDA_DIR)

import simulation_lambda as sl   # noqa: E402


# ---------------------------------------------------------------------------
# Helper builders
# ---------------------------------------------------------------------------

def _fwe_task(vin: str, arn: str = "arn:aws:ecs:us-west-2:123:task/fwe-1") -> dict:
    """Minimal fwe-agent ECS task dict matching the filter in _check_running_tasks."""
    return {
        "taskArn": arn,
        "taskDefinitionArn": "arn:aws:ecs:us-west-2:123:task-definition/cms-test-fwe-agent:7",
        "lastStatus": "RUNNING",
        "overrides": {
            "containerOverrides": [
                {
                    "environment": [
                        {"name": "VEHICLE_NAME", "value": vin},
                    ]
                }
            ]
        },
    }


def _plain_task(idx: int) -> dict:
    """A running non-fwe task (does not match the fwe-agent filter)."""
    return {
        "taskArn": f"arn:aws:ecs:us-west-2:123:task/other-{idx}",
        "taskDefinitionArn": "arn:aws:ecs:us-west-2:123:task-definition/cms-test-worker:1",
        "lastStatus": "RUNNING",
        "overrides": {"containerOverrides": []},
    }


# ---------------------------------------------------------------------------
# Test 1: agent found on page 2 of ListTasks
# ---------------------------------------------------------------------------

class TestCheckRunningTasksPagination:
    """_check_running_tasks follows nextToken to find an agent on page 2."""

    def test_agent_found_on_page_2(self):
        vin = "VIN-PAGED-001"
        target_arn = "arn:aws:ecs:us-west-2:123:task/fwe-agent-p2"
        page1_arns = [f"arn:aws:ecs:us-west-2:123:task/other-{i}" for i in range(5)]
        page2_arns = [target_arn]

        # Describe returns all tasks in one chunk (6 total < 100).
        # Plain tasks first, then the matching fwe-agent task.
        all_tasks = [_plain_task(i) for i in range(5)] + [_fwe_task(vin, target_arn)]

        mock_ecs = MagicMock()
        mock_ecs.list_tasks.side_effect = [
            {"taskArns": page1_arns, "nextToken": "tok-1"},
            {"taskArns": page2_arns},  # no nextToken → last page
        ]
        mock_ecs.describe_tasks.return_value = {"tasks": all_tasks}

        with patch.object(sl, "ecs", mock_ecs):
            result = sl._check_running_tasks(vin)

        assert result == target_arn, f"expected {target_arn!r}, got {result!r}"
        assert mock_ecs.list_tasks.call_count == 2, "expected 2 ListTasks pages"


# ---------------------------------------------------------------------------
# Test 2: 150 tasks described in two DescribeTasks calls
# ---------------------------------------------------------------------------

class TestCheckRunningTasksChunking:
    """_check_running_tasks calls DescribeTasks in chunks of ≤ 100."""

    def test_150_tasks_described_in_two_calls(self):
        vin = "VIN-CHUNK-001"
        all_arns = [f"arn:aws:ecs:us-west-2:123:task/t-{i}" for i in range(150)]

        # Only the last task is the matching fwe-agent; it is in the second chunk.
        fwe_arn = all_arns[-1]
        chunk1_tasks = [_plain_task(i) for i in range(100)]
        chunk2_tasks = [_plain_task(i) for i in range(100, 149)] + [_fwe_task(vin, fwe_arn)]

        mock_ecs = MagicMock()
        mock_ecs.list_tasks.return_value = {"taskArns": all_arns}
        mock_ecs.describe_tasks.side_effect = [
            {"tasks": chunk1_tasks},
            {"tasks": chunk2_tasks},
        ]

        with patch.object(sl, "ecs", mock_ecs):
            result = sl._check_running_tasks(vin)

        assert result == fwe_arn, f"expected {fwe_arn!r}, got {result!r}"
        assert mock_ecs.describe_tasks.call_count == 2, (
            f"expected 2 DescribeTasks calls for 150 tasks, got "
            f"{mock_ecs.describe_tasks.call_count}"
        )
        # First call must carry exactly 100 ARNs; second carries 50.
        first_tasks_arg  = mock_ecs.describe_tasks.call_args_list[0][1]["tasks"]
        second_tasks_arg = mock_ecs.describe_tasks.call_args_list[1][1]["tasks"]
        assert len(first_tasks_arg) == 100, f"chunk 1 size = {len(first_tasks_arg)}, want 100"
        assert len(second_tasks_arg) == 50, f"chunk 2 size = {len(second_tasks_arg)}, want 50"


# ---------------------------------------------------------------------------
# Test 3: strict lookup error → ensure_agent returns retryable; no _agent_start
# ---------------------------------------------------------------------------

class TestEnsureAgentStrictError:
    """ensure_agent: when _check_running_tasks(strict=True) raises, return retryable."""

    def _make_item(self, vin: str = "VIN-STRICT-001") -> dict:
        return {
            "vin": vin,
            "vehicleId": f"VEH-{vin}",
            "planDate": "2026-10-04",
            "sk": "drive#1",
        }

    def test_strict_error_returns_retryable_no_agent_start(self):
        """When _check_running_tasks raises, ensure_agent must return retryable
        and must NOT call _agent_start."""
        import live_tier_handlers as lth

        item = self._make_item()

        with patch.object(sl, "_check_running_tasks",
                          side_effect=Exception("ECS throttled")) as mock_crt, \
             patch.object(sl, "_agent_start") as mock_start, \
             patch.object(sl, "SIM_TABLE", MagicMock()):

            starter = lth.LiveTierStarter()
            result = starter.ensure_agent(item)

        assert result.get("ok") is False,       f"ok should be False, got {result}"
        assert result.get("retryable") is True,  f"retryable should be True, got {result}"
        assert "agent lookup failed" in result.get("reason", ""), (
            f"reason should mention 'agent lookup failed', got {result}"
        )
        mock_start.assert_not_called()
        # The call must have used strict=True.
        mock_crt.assert_called_once_with(item["vin"], strict=True)



# ── S3-5: _check_running_tasks strict re-raise ────────────────────────────────

class TestCheckRunningTasksStrictMode:
    """_check_running_tasks strict=True re-raises; strict=False swallows (S3-5).

    Catches mutant S3-M3: ``if strict: raise`` → ``if False: raise``
    test_strict_true_raises_on_ecs_error: no exception raised with strict=True →
    ``assert raised`` fails → AssertionError.
    """

    @staticmethod
    def _raising_ecs(msg: str = "ECS throttled") -> MagicMock:
        mock_ecs = MagicMock()
        mock_ecs.list_tasks.side_effect = Exception(msg)
        return mock_ecs

    def test_strict_true_raises_on_ecs_error(self):
        """strict=True: exception from list_tasks propagates to the caller."""
        raised = False
        exc_msg = ""
        with patch.object(sl, "ecs", self._raising_ecs()):
            try:
                sl._check_running_tasks("VIN-STRICT-T", strict=True)
            except Exception as exc:
                raised = True
                exc_msg = str(exc)
        assert raised, (
            "expected exception to propagate when strict=True, but none raised"
        )
        assert "ECS throttled" in exc_msg, (
            f"unexpected exception message: {exc_msg!r}"
        )

    def test_strict_false_returns_none_on_ecs_error(self):
        """strict=False (default): exception from list_tasks is swallowed; returns None."""
        with patch.object(sl, "ecs", self._raising_ecs()):
            result = sl._check_running_tasks("VIN-STRICT-F", strict=False)
        assert result is None, f"expected None, got {result!r}"
