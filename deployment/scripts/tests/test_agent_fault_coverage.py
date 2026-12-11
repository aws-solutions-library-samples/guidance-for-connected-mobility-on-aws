# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for ``deployment/scripts/agent_fault_coverage.py`` (task 10.1).

Spec: CMS vehicle-data-consistency § D9.

Covers every refusal path for --open, the open and close write paths,
read-back, the roster skip (agent interval → named skip on add path),
and mutations confirming each safety property.

All AWS calls use moto; no real AWS resources are accessed.

Test run::

    deployment/.venv/bin/python -m pytest \\
        deployment/scripts/tests/test_agent_fault_coverage.py \\
        deployment/scripts/tests/test_record_coverage.py -q
"""
from __future__ import annotations

import datetime
import os
import sys
from unittest.mock import MagicMock, patch

import boto3
import pytest
from moto import mock_aws

# ── Path setup ────────────────────────────────────────────────────────────────

_SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
_REPO_ROOT = os.path.abspath(os.path.join(_SCRIPTS, "..", ".."))
_SERVICES = os.path.join(_REPO_ROOT, "services")

for _p in (_SCRIPTS, _REPO_ROOT, _SERVICES):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import agent_fault_coverage as _mod  # noqa: E402
import live_tier_roster as _roster  # noqa: E402

# ── Constants ─────────────────────────────────────────────────────────────────

STAGE = "staging"
ACCOUNT = "123456789012"
REGION = "us-west-2"
VID = "VEH-TEST-001"
VIN = "TESTVIN0000000001"
TODAY = datetime.date(2026, 11, 5)
TODAY_STR = str(TODAY)
_UTC = datetime.timezone.utc
_NOW = datetime.datetime(2026, 11, 5, 10, 0, tzinfo=_UTC)

CLUSTER = f"cms-{STAGE}-simulation"
FWE_FAMILY = f"cms-{STAGE}-fwe-agent"


# ── Credential isolation ───────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    for key in list(os.environ):
        if key.startswith("AWS_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)


# ── Moto table factories ──────────────────────────────────────────────────────

def _make_vehicles_table(ddb):
    return ddb.create_table(
        TableName=f"cms-{STAGE}-storage-vehicles",
        KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
        AttributeDefinitions=[
            {"AttributeName": "vehicleId", "AttributeType": "S"},
            {"AttributeName": "vin", "AttributeType": "S"},
        ],
        GlobalSecondaryIndexes=[
            {
                "IndexName": "vin-index",
                "KeySchema": [{"AttributeName": "vin", "KeyType": "HASH"}],
                "Projection": {"ProjectionType": "KEYS_ONLY"},
                "ProvisionedThroughput": {"ReadCapacityUnits": 5, "WriteCapacityUnits": 5},
            }
        ],
        BillingMode="PAY_PER_REQUEST",
    )


def _make_rec_table(ddb):
    return ddb.create_table(
        TableName=f"cms-{STAGE}-storage-record-coverage",
        KeySchema=[
            {"AttributeName": "vehicleId", "KeyType": "HASH"},
            {"AttributeName": "coverageKey", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "vehicleId", "AttributeType": "S"},
            {"AttributeName": "coverageKey", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )


def _make_plan_table(ddb):
    return ddb.create_table(
        TableName=f"cms-{STAGE}-storage-live-plan",
        KeySchema=[
            {"AttributeName": "planDate", "KeyType": "HASH"},
            {"AttributeName": "sk", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "planDate", "AttributeType": "S"},
            {"AttributeName": "sk", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )


# ── Vehicle item helpers ──────────────────────────────────────────────────────

def _vehicle_item(
    vehicle_id=VID,
    vin=VIN,
    data_source="vehicle-telemetry",
):
    return {"vehicleId": vehicle_id, "vin": vin, "dataSource": data_source}


def _running_agent_task(vin, started_by="cms-start-agent", task_arn=None):
    """Build a dict shaped like an ECS task description."""
    return {
        "taskArn": task_arn or f"arn:aws:ecs:us-west-2:123456789012:task/fake-{vin}",
        "startedBy": started_by,
        "lastStatus": "RUNNING",
        "overrides": {
            "containerOverrides": [
                {
                    "name": "fwe-agent",
                    "environment": [{"name": "VEHICLE_NAME", "value": vin}],
                }
            ]
        },
    }


# ── _check_running_agent unit tests ───────────────────────────────────────────

class TestCheckRunningAgent:
    """Unit tests for the ECS running-agent check (stubbed; no moto ECS needed)."""

    def _fake_ecs(self, tasks):
        """Return a fake ECS client that yields *tasks* from describe_tasks."""
        client = MagicMock()
        client.list_tasks.return_value = {
            "taskArns": [t["taskArn"] for t in tasks],
            "nextToken": None,
        }
        client.describe_tasks.return_value = {"tasks": tasks}
        return client

    def test_returns_true_when_running_agent_carries_vin(self):
        ecs = self._fake_ecs([_running_agent_task(VIN)])
        assert _mod._check_running_agent(ecs, STAGE, VIN) is True

    def test_returns_false_when_no_tasks(self):
        ecs = self._fake_ecs([])
        assert _mod._check_running_agent(ecs, STAGE, VIN) is False

    def test_returns_false_when_startedBy_is_wrong(self):
        """A task started by 'cms-live-tier' does NOT count."""
        ecs = self._fake_ecs([_running_agent_task(VIN, started_by="cms-live-tier")])
        assert _mod._check_running_agent(ecs, STAGE, VIN) is False

    def test_a_longer_vehicle_name_does_not_match(self):
        """VEHICLE_NAME is the VIN exactly; a name that only starts with it is another car."""
        ecs = self._fake_ecs([_running_agent_task(f"{VIN}-20261105T080250Z")])
        assert _mod._check_running_agent(ecs, STAGE, VIN) is False

    def test_a_sibling_vin_with_the_same_prefix_does_not_match(self):
        """Near miss: the persona VINs differ only in their last digits."""
        sibling = VIN[:-1] + ("2" if VIN[-1] != "2" else "3")
        ecs = self._fake_ecs([_running_agent_task(sibling)])
        assert _mod._check_running_agent(ecs, STAGE, VIN) is False
        ecs = self._fake_ecs([_running_agent_task(sibling), _running_agent_task(VIN)])
        assert _mod._check_running_agent(ecs, STAGE, VIN) is True

    def test_returns_false_when_vin_does_not_match(self):
        ecs = self._fake_ecs([_running_agent_task("OTHER-VIN-00001")])
        assert _mod._check_running_agent(ecs, STAGE, VIN) is False

    def test_follows_next_token(self):
        """Pagination: multiple list_tasks pages are all consumed."""
        arn1 = "arn:aws:ecs:us-west-2:123456789012:task/page1"
        arn2 = "arn:aws:ecs:us-west-2:123456789012:task/page2"
        task2 = _running_agent_task(VIN, task_arn=arn2)
        client = MagicMock()
        client.list_tasks.side_effect = [
            {"taskArns": [arn1], "nextToken": "tok"},
            {"taskArns": [arn2]},
        ]
        client.describe_tasks.return_value = {"tasks": [task2]}
        assert _mod._check_running_agent(client, STAGE, VIN) is True
        assert client.list_tasks.call_count == 2

    # S1: tasks with desiredStatus=RUNNING but lastStatus != RUNNING must be filtered out.
    def test_returns_false_when_last_status_is_pending(self):
        """S1: a PENDING task (desiredStatus RUNNING) must not count."""
        task = _running_agent_task(VIN)
        task["lastStatus"] = "PENDING"
        ecs = self._fake_ecs([task])
        assert _mod._check_running_agent(ecs, STAGE, VIN) is False

    def test_returns_false_when_last_status_is_provisioning(self):
        """S1: a PROVISIONING task must not count."""
        task = _running_agent_task(VIN)
        task["lastStatus"] = "PROVISIONING"
        ecs = self._fake_ecs([task])
        assert _mod._check_running_agent(ecs, STAGE, VIN) is False

    def test_list_tasks_called_with_correct_kwargs(self):
        """S1: list_tasks must be called with cluster, family, desiredStatus RUNNING."""
        client = MagicMock()
        client.list_tasks.return_value = {"taskArns": []}
        _mod._check_running_agent(client, STAGE, VIN)
        client.list_tasks.assert_called_with(
            cluster=f"cms-{STAGE}-simulation",
            family=f"cms-{STAGE}-fwe-agent",
            desiredStatus="RUNNING",
        )


# ── _resolve_vehicle unit tests ───────────────────────────────────────────────

class TestResolveVehicle:
    @mock_aws
    def test_resolves_by_vehicle_id(self):
        ddb = boto3.resource("dynamodb", region_name=REGION)
        tbl = _make_vehicles_table(ddb)
        tbl.put_item(Item=_vehicle_item())
        result = _mod._resolve_vehicle(tbl, VID)
        assert result["vehicleId"] == VID

    @mock_aws
    def test_resolves_by_vin(self):
        ddb = boto3.resource("dynamodb", region_name=REGION)
        tbl = _make_vehicles_table(ddb)
        tbl.put_item(Item=_vehicle_item())
        result = _mod._resolve_vehicle(tbl, VIN)
        assert result["vehicleId"] == VID

    @mock_aws
    def test_raises_when_not_found(self):
        ddb = boto3.resource("dynamodb", region_name=REGION)
        _make_vehicles_table(ddb)
        with pytest.raises(ValueError, match="no vehicle found"):
            _mod._resolve_vehicle(ddb.Table(f"cms-{STAGE}-storage-vehicles"), "UNKNOWN")

    @mock_aws
    def test_raises_when_vin_ambiguous(self):
        ddb = boto3.resource("dynamodb", region_name=REGION)
        tbl = _make_vehicles_table(ddb)
        tbl.put_item(Item={"vehicleId": "VEH-A", "vin": VIN, "dataSource": "vehicle-telemetry"})
        tbl.put_item(Item={"vehicleId": "VEH-B", "vin": VIN, "dataSource": "vehicle-telemetry"})
        with pytest.raises(ValueError, match="multiple"):
            _mod._resolve_vehicle(tbl, VIN)

    # W2: vehicleId hit with two rows sharing the same VIN (re-key midpoint residue).
    @mock_aws
    def test_raises_when_vehicleid_hit_but_vin_has_two_rows(self):
        """W2: two rows share the same VIN (old vehicleId + new VIN-keyed row).
        Searching by either vehicleId resolves one row, but vin-index returns two → refuse."""
        ddb = boto3.resource("dynamodb", region_name=REGION)
        tbl = _make_vehicles_table(ddb)
        # Old row: vehicleId=VEH-OLD, vin=VIN
        tbl.put_item(Item={"vehicleId": "VEH-OLD", "vin": VIN, "dataSource": "vehicle-telemetry"})
        # New row: vehicleId=VIN (re-keyed), vin=VIN
        tbl.put_item(Item={"vehicleId": VIN, "vin": VIN, "dataSource": "vehicle-telemetry"})
        # Both identifiers must be refused.
        with pytest.raises(ValueError, match="re-key"):
            _mod._resolve_vehicle(tbl, "VEH-OLD")
        with pytest.raises(ValueError, match="re-key"):
            _mod._resolve_vehicle(tbl, VIN)

    @mock_aws
    def test_accepts_vehicleid_hit_when_vin_has_exactly_one_row(self):
        """W2 control: single row → accepted."""
        ddb = boto3.resource("dynamodb", region_name=REGION)
        tbl = _make_vehicles_table(ddb)
        tbl.put_item(Item=_vehicle_item())
        result = _mod._resolve_vehicle(tbl, VID)
        assert result["vehicleId"] == VID

    @mock_aws
    def test_raises_when_rekey_new_row_in_base_table_but_gsi_lags(self):
        """S2: GSI lag — the new VIN-keyed row is in the base table but not yet in
        the vin-index. The consistent get_item check catches the midpoint."""
        ddb = boto3.resource("dynamodb", region_name=REGION)
        real_tbl = _make_vehicles_table(ddb)
        real_tbl.put_item(Item={"vehicleId": "VEH-OLD", "vin": VIN, "dataSource": "vehicle-telemetry"})
        real_tbl.put_item(Item={"vehicleId": VIN, "vin": VIN, "dataSource": "vehicle-telemetry"})

        class _LaggingGSITable:
            """Wraps the real table; query(vin-index) returns only the old row
            (simulates GSI lag: new row not yet visible in the index)."""
            def __init__(self, real):
                self._r = real
            def get_item(self, **kw):
                return self._r.get_item(**kw)
            def query(self, **kw):
                resp = self._r.query(**kw)
                items = resp.get("Items", [])
                if len(items) > 1:
                    # Simulate lag: surface only the old row in the GSI result.
                    items = [i for i in items if i.get("vehicleId") == "VEH-OLD"]
                    resp = dict(resp, Items=items)
                return resp
            @property
            def meta(self):
                return self._r.meta

        wrapped = _LaggingGSITable(real_tbl)
        with pytest.raises(ValueError, match="re-key"):
            _mod._resolve_vehicle(wrapped, "VEH-OLD")


# ── _has_live_tier_row unit tests ─────────────────────────────────────────────

class TestHasLiveTierRow:
    @mock_aws
    def test_returns_true_when_row_exists(self):
        ddb = boto3.resource("dynamodb", region_name=REGION)
        tbl = _make_plan_table(ddb)
        tbl.put_item(Item={"planDate": "roster", "sk": VID, "state": "live"})
        assert _mod._has_live_tier_row(tbl, VID) is True

    @mock_aws
    def test_returns_true_for_provisioning_state(self):
        ddb = boto3.resource("dynamodb", region_name=REGION)
        tbl = _make_plan_table(ddb)
        tbl.put_item(Item={"planDate": "roster", "sk": VID, "state": "provisioning"})
        assert _mod._has_live_tier_row(tbl, VID) is True

    @mock_aws
    def test_returns_false_when_no_row(self):
        ddb = boto3.resource("dynamodb", region_name=REGION)
        tbl = _make_plan_table(ddb)
        assert _mod._has_live_tier_row(tbl, VID) is False


# ── Full open/close flow (moto tables + stubbed ECS) ─────────────────────────

class TestDoOpen:
    """Test the _do_open helper with moto DynamoDB and stubbed ECS."""

    def _ecs_running(self):
        client = MagicMock()
        client.list_tasks.return_value = {
            "taskArns": ["arn:aws:ecs:us-west-2:123:task/fake"],
        }
        client.describe_tasks.return_value = {
            "tasks": [_running_agent_task(VIN)]
        }
        return client

    def _ecs_not_running(self):
        client = MagicMock()
        client.list_tasks.return_value = {"taskArns": []}
        client.describe_tasks.return_value = {"tasks": []}
        return client

    @mock_aws
    def test_dry_run_prints_plan_no_write(self, capsys):
        ddb = boto3.resource("dynamodb", region_name=REGION)
        veh = _make_vehicles_table(ddb)
        rec = _make_rec_table(ddb)
        plan = _make_plan_table(ddb)
        veh.put_item(Item=_vehicle_item())

        rc = _mod._do_open(
            ecs_client=self._ecs_running(),
            vehicles_table=veh, plan_table=plan, rec_table=rec,
            stage=STAGE, vehicle_identifier=VID,
            from_date_str=TODAY_STR, apply=False, now=_NOW,
        )
        assert rc == 0
        out = capsys.readouterr().out
        assert "[dry-run]" in out
        assert "agent" in out
        # Nothing written.
        from _lib import record_coverage as _rc
        assert _rc.read_intervals(rec, VID) == []

    @mock_aws
    def test_apply_writes_and_reads_back(self, capsys):
        ddb = boto3.resource("dynamodb", region_name=REGION)
        veh = _make_vehicles_table(ddb)
        rec = _make_rec_table(ddb)
        plan = _make_plan_table(ddb)
        veh.put_item(Item=_vehicle_item())

        rc = _mod._do_open(
            ecs_client=self._ecs_running(),
            vehicles_table=veh, plan_table=plan, rec_table=rec,
            stage=STAGE, vehicle_identifier=VID,
            from_date_str=TODAY_STR, apply=True, now=_NOW,
        )
        assert rc == 0
        out = capsys.readouterr().out
        assert "[apply]" in out
        # W3: printed output must come from a consistent GetItem read-back,
        # not just the locally-built dict.
        assert "written:" in out

        from _lib import record_coverage as _rc
        items = _rc.read_intervals(rec, VID)
        assert len(items) == 1
        assert items[0]["coverageKey"] == f"agent#{TODAY_STR}"
        assert "untilDate" not in items[0]
        assert items[0]["writer"] == _mod._WRITER
        # W3: every key from the read-back must appear in the printed output.
        for key in items[0]:
            assert str(key) in out, f"key {key!r} missing from printed read-back"

    @mock_aws
    def test_refusal_vehicle_not_found(self, capsys):
        ddb = boto3.resource("dynamodb", region_name=REGION)
        veh = _make_vehicles_table(ddb)
        rec = _make_rec_table(ddb)
        plan = _make_plan_table(ddb)
        rc = _mod._do_open(
            ecs_client=self._ecs_running(),
            vehicles_table=veh, plan_table=plan, rec_table=rec,
            stage=STAGE, vehicle_identifier="DOES-NOT-EXIST",
            from_date_str=TODAY_STR, apply=False, now=_NOW,
        )
        assert rc == 2
        assert "REFUSED" in capsys.readouterr().err

    @mock_aws
    def test_refusal_data_source_not_vehicle(self, capsys):
        ddb = boto3.resource("dynamodb", region_name=REGION)
        veh = _make_vehicles_table(ddb)
        rec = _make_rec_table(ddb)
        plan = _make_plan_table(ddb)
        # Cloud telemetry — classifies as 'cloud', not 'vehicle'.
        veh.put_item(Item=_vehicle_item(data_source="cloud-telemetry"))
        rc = _mod._do_open(
            ecs_client=self._ecs_running(),
            vehicles_table=veh, plan_table=plan, rec_table=rec,
            stage=STAGE, vehicle_identifier=VID,
            from_date_str=TODAY_STR, apply=False, now=_NOW,
        )
        assert rc == 2
        err = capsys.readouterr().err
        assert "REFUSED" in err
        assert "cloud" in err.lower() or "'vehicle'" in err

    @mock_aws
    def test_refusal_data_source_none_fails_closed(self, capsys):
        """dataSource absent → classifier returns None → refused (fail closed)."""
        ddb = boto3.resource("dynamodb", region_name=REGION)
        veh = _make_vehicles_table(ddb)
        rec = _make_rec_table(ddb)
        plan = _make_plan_table(ddb)
        # No dataSource → classify_vehicle_data_source returns None.
        veh.put_item(Item={"vehicleId": VID, "vin": VIN})
        rc = _mod._do_open(
            ecs_client=self._ecs_running(),
            vehicles_table=veh, plan_table=plan, rec_table=rec,
            stage=STAGE, vehicle_identifier=VID,
            from_date_str=TODAY_STR, apply=False, now=_NOW,
        )
        assert rc == 2
        assert "REFUSED" in capsys.readouterr().err

    @mock_aws
    def test_refusal_no_running_agent(self, capsys):
        ddb = boto3.resource("dynamodb", region_name=REGION)
        veh = _make_vehicles_table(ddb)
        rec = _make_rec_table(ddb)
        plan = _make_plan_table(ddb)
        veh.put_item(Item=_vehicle_item())
        rc = _mod._do_open(
            ecs_client=self._ecs_not_running(),
            vehicles_table=veh, plan_table=plan, rec_table=rec,
            stage=STAGE, vehicle_identifier=VID,
            from_date_str=TODAY_STR, apply=False, now=_NOW,
        )
        assert rc == 2
        err = capsys.readouterr().err
        assert "REFUSED" in err
        assert "RUNNING" in err or "running" in err.lower()

    @mock_aws
    def test_refusal_live_tier_row_exists(self, capsys):
        ddb = boto3.resource("dynamodb", region_name=REGION)
        veh = _make_vehicles_table(ddb)
        rec = _make_rec_table(ddb)
        plan = _make_plan_table(ddb)
        veh.put_item(Item=_vehicle_item())
        plan.put_item(Item={"planDate": "roster", "sk": VID, "state": "live"})
        rc = _mod._do_open(
            ecs_client=self._ecs_running(),
            vehicles_table=veh, plan_table=plan, rec_table=rec,
            stage=STAGE, vehicle_identifier=VID,
            from_date_str=TODAY_STR, apply=False, now=_NOW,
        )
        assert rc == 2
        err = capsys.readouterr().err
        assert "REFUSED" in err
        assert "live-tier" in err.lower() or "roster" in err.lower()

    @mock_aws
    def test_refusal_past_date(self, capsys):
        yesterday = TODAY - datetime.timedelta(days=1)
        ddb = boto3.resource("dynamodb", region_name=REGION)
        veh = _make_vehicles_table(ddb)
        rec = _make_rec_table(ddb)
        plan = _make_plan_table(ddb)
        veh.put_item(Item=_vehicle_item())
        rc = _mod._do_open(
            ecs_client=self._ecs_running(),
            vehicles_table=veh, plan_table=plan, rec_table=rec,
            stage=STAGE, vehicle_identifier=VID,
            from_date_str=str(yesterday), apply=False, now=_NOW,
        )
        assert rc == 2
        err = capsys.readouterr().err
        assert "REFUSED" in err
        assert "before today" in err.lower() or "backdat" in err.lower()

    @mock_aws
    def test_refusal_read_fails_propagates(self, capsys):
        """When vehicle read raises, _do_open exits 2 (any read fails → refuse)."""
        bad_table = MagicMock()
        bad_table.get_item.side_effect = RuntimeError("DDB unavailable")
        bad_table.query.side_effect = RuntimeError("DDB unavailable")
        ddb = boto3.resource("dynamodb", region_name=REGION)
        rec = _make_rec_table(ddb)
        plan = _make_plan_table(ddb)
        rc = _mod._do_open(
            ecs_client=self._ecs_running(),
            vehicles_table=bad_table, plan_table=plan, rec_table=rec,
            stage=STAGE, vehicle_identifier=VID,
            from_date_str=TODAY_STR, apply=False, now=_NOW,
        )
        assert rc == 2
        assert "REFUSED" in capsys.readouterr().err

    # W4(a): ECS exception must refuse (exit 2), not traceback.
    @mock_aws
    def test_refusal_ecs_exception_refuses(self, capsys):
        """W4: an ECS list_tasks exception must refuse (exit 2)."""
        ddb = boto3.resource("dynamodb", region_name=REGION)
        veh = _make_vehicles_table(ddb)
        rec = _make_rec_table(ddb)
        plan = _make_plan_table(ddb)
        veh.put_item(Item=_vehicle_item())
        ecs_err = MagicMock()
        ecs_err.list_tasks.side_effect = RuntimeError("ECS unavailable")
        rc = _mod._do_open(
            ecs_client=ecs_err,
            vehicles_table=veh, plan_table=plan, rec_table=rec,
            stage=STAGE, vehicle_identifier=VID,
            from_date_str=TODAY_STR, apply=False, now=_NOW,
        )
        assert rc == 2
        assert "REFUSED" in capsys.readouterr().err

    # W4(a): live-plan get_item exception must refuse.
    @mock_aws
    def test_refusal_live_plan_read_exception_refuses(self, capsys):
        """W4: a live-plan get_item exception must refuse (exit 2)."""
        ddb = boto3.resource("dynamodb", region_name=REGION)
        veh = _make_vehicles_table(ddb)
        rec = _make_rec_table(ddb)
        veh.put_item(Item=_vehicle_item())
        bad_plan = MagicMock()
        bad_plan.get_item.side_effect = RuntimeError("plan table unavailable")
        rc = _mod._do_open(
            ecs_client=self._ecs_running(),
            vehicles_table=veh, plan_table=bad_plan, rec_table=rec,
            stage=STAGE, vehicle_identifier=VID,
            from_date_str=TODAY_STR, apply=False, now=_NOW,
        )
        assert rc == 2
        assert "REFUSED" in capsys.readouterr().err

    # S2: dry run checks I4 so it predicts --apply refusals.
    @mock_aws
    def test_dry_run_refuses_when_agent_interval_already_open(self, capsys):
        """S2: dry run detects I4 overlap (existing open agent interval) and refuses."""
        ddb = boto3.resource("dynamodb", region_name=REGION)
        veh = _make_vehicles_table(ddb)
        rec = _make_rec_table(ddb)
        plan = _make_plan_table(ddb)
        veh.put_item(Item=_vehicle_item())
        # Write a prior open agent interval.
        from _lib import record_coverage as _rc
        _rc.put_interval(rec, vehicle_id=VID, source="agent",
                         from_date=TODAY - datetime.timedelta(days=1),
                         writer="test", writer_version="1", now=_NOW)
        rc = _mod._do_open(
            ecs_client=self._ecs_running(),
            vehicles_table=veh, plan_table=plan, rec_table=rec,
            stage=STAGE, vehicle_identifier=VID,
            from_date_str=TODAY_STR, apply=False, now=_NOW,
        )
        assert rc == 2
        err = capsys.readouterr().err
        assert "REFUSED" in err
        assert "overlap" in err.lower() or "I4" in err

    @mock_aws
    def test_dry_run_open_unreadable_coverage_table_returns_2(self, capsys):
        """W4: if the coverage table is unreadable in a dry-run open, refuse with
        rc 2 rather than propagating a traceback."""
        ddb = boto3.resource("dynamodb", region_name=REGION)
        veh = _make_vehicles_table(ddb)
        plan = _make_plan_table(ddb)
        veh.put_item(Item=_vehicle_item())
        from unittest.mock import MagicMock as _MM
        bad_rec = _MM()
        bad_rec.query.side_effect = RuntimeError("coverage read denied")
        rc = _mod._do_open(
            ecs_client=self._ecs_running(),
            vehicles_table=veh, plan_table=plan, rec_table=bad_rec,
            stage=STAGE, vehicle_identifier=VID,
            from_date_str=TODAY_STR, apply=False, now=_NOW,
        )
        assert rc == 2, "W4: unreadable coverage table in dry run must return 2"
        err = capsys.readouterr().err
        assert "REFUSED" in err, err
        assert "coverage table" in err.lower(), err


class TestDoClose:
    """Test the _do_close helper."""

    @mock_aws
    def _setup(self):
        ddb = boto3.resource("dynamodb", region_name=REGION)
        veh = _make_vehicles_table(ddb)
        rec = _make_rec_table(ddb)
        veh.put_item(Item=_vehicle_item())
        # Pre-write an open agent interval.
        from _lib import record_coverage as _rc
        _rc.put_interval(
            rec, vehicle_id=VID, source="agent", from_date=TODAY,
            writer="test", writer_version="1", now=_NOW,
        )
        return ddb, veh, rec

    @mock_aws
    def test_dry_run_prints_plan_no_change(self, capsys):
        ddb = boto3.resource("dynamodb", region_name=REGION)
        veh = _make_vehicles_table(ddb)
        rec = _make_rec_table(ddb)
        veh.put_item(Item=_vehicle_item())
        from _lib import record_coverage as _rc
        _rc.put_interval(rec, vehicle_id=VID, source="agent", from_date=TODAY,
                         writer="test", writer_version="1", now=_NOW)

        until = TODAY + datetime.timedelta(days=3)
        rc = _mod._do_close(
            vehicles_table=veh, rec_table=rec,
            vehicle_identifier=VID, until_date_str=str(until),
            apply=False, now=_NOW,
        )
        assert rc == 0
        assert "[dry-run]" in capsys.readouterr().out
        items = _rc.read_intervals(rec, VID)
        assert "untilDate" not in items[0]

    @mock_aws
    def test_apply_closes_and_reads_back(self, capsys):
        ddb = boto3.resource("dynamodb", region_name=REGION)
        veh = _make_vehicles_table(ddb)
        rec = _make_rec_table(ddb)
        veh.put_item(Item=_vehicle_item())
        from _lib import record_coverage as _rc
        _rc.put_interval(rec, vehicle_id=VID, source="agent", from_date=TODAY,
                         writer="test", writer_version="1", now=_NOW)

        until = TODAY + datetime.timedelta(days=3)
        rc = _mod._do_close(
            vehicles_table=veh, rec_table=rec,
            vehicle_identifier=VID, until_date_str=str(until),
            apply=True, now=_NOW,
        )
        assert rc == 0
        out = capsys.readouterr().out
        assert "[apply]" in out
        assert "updated:" in out
        items = _rc.read_intervals(rec, VID)
        assert items[0].get("untilDate") == str(until)

    @mock_aws
    def test_refusal_no_open_interval(self, capsys):
        ddb = boto3.resource("dynamodb", region_name=REGION)
        veh = _make_vehicles_table(ddb)
        rec = _make_rec_table(ddb)
        veh.put_item(Item=_vehicle_item())
        rc = _mod._do_close(
            vehicles_table=veh, rec_table=rec,
            vehicle_identifier=VID, until_date_str=TODAY_STR,
            apply=False, now=_NOW,
        )
        assert rc == 2
        assert "REFUSED" in capsys.readouterr().err

    # S2: dry run checks until > fromDate so it predicts --apply refusals.
    @mock_aws
    def test_dry_run_refuses_when_until_not_after_interval_from_date(self, capsys):
        """S2: until <= fromDate must be refused in dry run too (not just in --apply)."""
        ddb = boto3.resource("dynamodb", region_name=REGION)
        veh = _make_vehicles_table(ddb)
        rec = _make_rec_table(ddb)
        veh.put_item(Item=_vehicle_item())
        from _lib import record_coverage as _rc
        # Open interval starting 2026-11-10.
        future_from = datetime.date(2026, 11, 10)
        _rc.put_interval(rec, vehicle_id=VID, source="agent", from_date=future_from,
                         writer="test", writer_version="1", now=_NOW)
        # --until 2026-11-08 is before the interval's fromDate → invalid.
        rc = _mod._do_close(
            vehicles_table=veh, rec_table=rec,
            vehicle_identifier=VID, until_date_str="2026-11-08",
            apply=False, now=_NOW,
        )
        assert rc == 2
        err = capsys.readouterr().err
        assert "REFUSED" in err
        assert "fromDate" in err or "2026-11-10" in err



# ── run() entry-point gates (W4 b) ───────────────────────────────────────────

class TestRunGates:
    """run() must refuse early for gate conditions before any AWS call."""

    def test_open_without_from_exits_2(self, capsys):
        """W4: --open without --from must be refused (argparse error → exit 2)."""
        with pytest.raises(SystemExit) as ei:
            _mod.run(["--stage", STAGE, "--vehicle-id", VID, "--open",
                      "--apply", "--account-id", ACCOUNT])
        assert ei.value.code == 2

    @mock_aws
    def test_apply_without_account_id_exits_2(self):
        """W4: --apply without --account-id must be refused (argparse error → exit 2)."""
        with pytest.raises(SystemExit) as ei:
            _mod.run(["--stage", STAGE, "--vehicle-id", VID, "--open",
                      "--from", TODAY_STR, "--apply"])
        assert ei.value.code == 2

    def test_account_mismatch_exits_2(self, monkeypatch, capsys):
        """W4: STS account mismatch must refuse before any write.
        R2: removing the gate lets run() proceed to boto3.Session; the specific
        STS error text won't appear and the Session monkeypatch raises, both
        catching the mutant."""
        import botocore.stub as _stub
        import readonly_guard as _rg  # noqa: F401

        @mock_aws
        def _run():
            # Stub STS to return a different account.
            sts = boto3.client("sts", region_name=REGION)
            stubber = _stub.Stubber(sts)
            stubber.add_response(
                "get_caller_identity",
                {"Account": "wrong-account-id", "Arn": "arn:aws:iam::wrong:user/x",
                 "UserId": "AKID"},
            )
            stubber.activate()
            monkeypatch.setattr("boto3.client", lambda *a, **kw: sts)
            # R2 catch: any code past the gate would try to create a Session;
            # make that raise so the test errors rather than silently passing.
            monkeypatch.setattr(
                "boto3.Session",
                lambda **kw: (_ for _ in ()).throw(
                    AssertionError("boto3.Session must not be called: account gate must fire first")
                ),
            )
            return _mod.run([
                "--stage", STAGE, "--vehicle-id", VID,
                "--open", "--from", TODAY_STR,
                "--apply", "--account-id", ACCOUNT,
            ])

        rc = _run()
        assert rc == 2
        err = capsys.readouterr().err
        # R2 catch: assert the gate's own message, not just any "REFUSED" text.
        assert "STS account 'wrong-account-id' != --account-id" in err, err

    @mock_aws
    def test_dry_run_run_calls_install_process_guard(self, monkeypatch, capsys):
        """R1: run() must call install_process_guard for a dry run (not for --apply).
        Monkeypatching the recorder into readonly_guard tests the script's call site,
        not the library itself."""
        import readonly_guard as _rg
        guard_calls: list = []
        monkeypatch.setattr(_rg, "install_process_guard", lambda: guard_calls.append(1))
        ddb = boto3.resource("dynamodb", region_name=REGION)
        veh = _make_vehicles_table(ddb)
        _make_rec_table(ddb)
        _make_plan_table(ddb)
        veh.put_item(Item=_vehicle_item())
        ecs = MagicMock()
        ecs.list_tasks.return_value = {"taskArns": ["arn:t"]}
        ecs.describe_tasks.return_value = {"tasks": [_running_agent_task(VIN)]}
        # Dry run: install_process_guard must be called once.
        with patch("agent_fault_coverage._check_running_agent", return_value=True):
            _mod.run(["--stage", STAGE, "--vehicle-id", VID, "--open", "--from", TODAY_STR])
        assert len(guard_calls) == 1, (
            f"R1 uncaught: install_process_guard called {len(guard_calls)} times on dry run"
        )

    def test_dry_run_guard_blocks_put_item_in_subprocess(self, tmp_path):
        """Guard library test: the process-level read-only guard blocks PutItem
        in a subprocess.  This tests the library, not the script's call site;
        see test_dry_run_run_calls_install_process_guard for the script-level check."""
        import subprocess, textwrap, sys as _sys

        probe = tmp_path / "guard_probe.py"
        # This probe installs the guard then tries PutItem on a fake endpoint.
        # The guard wraps BaseClient._make_api_call before any client exists.
        probe.write_text(textwrap.dedent(f"""\
            import sys, os
            sys.path.insert(0, {_SCRIPTS!r})
            sys.path.insert(0, {_REPO_ROOT!r})
            import readonly_guard
            readonly_guard.install_process_guard()
            import boto3
            client = boto3.client('dynamodb', region_name='us-west-2',
                                  endpoint_url='http://127.0.0.1:1')
            try:
                client.put_item(TableName='x', Item={{'k': {{'S': 'v'}}}})
                sys.exit(1)  # should not reach here
            except readonly_guard.ReadOnlyViolation:
                sys.exit(0)
            except Exception:
                sys.exit(1)
        """))
        result = subprocess.run(
            [_sys.executable, str(probe)],
            capture_output=True, text=True,
        )
        assert result.returncode == 0, (
            f"Guard did not block PutItem\\nstdout={result.stdout!r}\\n"
            f"stderr={result.stderr!r}"
        )


# ── Roster skip: open agent interval → named skip on add path ─────────────────

class TestRosterSkip:
    """_check_agent_interval() is called in the roster's Pass 2 add path;
    a car with an open agent interval gets a named skip, not an OverlapError."""

    @mock_aws
    def test_check_agent_interval_returns_reason_for_open_interval(self):
        ddb = boto3.resource("dynamodb", region_name=REGION)
        rec = _make_rec_table(ddb)
        from _lib import record_coverage as _rc
        _rc.put_interval(rec, vehicle_id=VID, source="agent", from_date=TODAY,
                         writer="test", writer_version="1", now=_NOW)
        # With from_date=TODAY the open interval covers the add day → reason.
        reason = _roster._check_agent_interval(rec, VID, from_date=TODAY_STR)
        assert reason is not None
        assert "agent" in reason.lower()

    @mock_aws
    def test_check_agent_interval_returns_none_when_no_agent_interval(self):
        ddb = boto3.resource("dynamodb", region_name=REGION)
        rec = _make_rec_table(ddb)
        assert _roster._check_agent_interval(rec, VID, from_date=TODAY_STR) is None

    @mock_aws
    def test_check_agent_interval_boundary_until_equals_from_date_not_skipped(self):
        """W1 boundary: untilDate == from_date means the interval ends before the add
        day (exclusive), so the add day is NOT covered → no skip."""
        ddb = boto3.resource("dynamodb", region_name=REGION)
        rec = _make_rec_table(ddb)
        from _lib import record_coverage as _rc
        past_from = TODAY - datetime.timedelta(days=3)
        _rc.put_interval(rec, vehicle_id=VID, source="agent", from_date=past_from,
                         writer="test", writer_version="1", now=_NOW)
        # Close with untilDate == add_date (TODAY).
        _rc.close_interval(rec, vehicle_id=VID, source="agent", from_date=past_from,
                           until_date=TODAY,
                           writer="test", writer_version="1", now=_NOW)
        # until == from_date → interval ends exactly at from_date → not skipped.
        assert _roster._check_agent_interval(rec, VID, from_date=TODAY_STR) is None

    @mock_aws
    def test_check_agent_interval_boundary_until_after_from_date_is_skipped(self):
        """W1 boundary: untilDate > from_date means the interval still holds the add
        day → skip. This is the closed-interval W1 bug case."""
        ddb = boto3.resource("dynamodb", region_name=REGION)
        rec = _make_rec_table(ddb)
        from _lib import record_coverage as _rc
        past_from = TODAY - datetime.timedelta(days=3)
        _rc.put_interval(rec, vehicle_id=VID, source="agent", from_date=past_from,
                         writer="test", writer_version="1", now=_NOW)
        # Close with untilDate > add_date (TODAY+2 > TODAY).
        _rc.close_interval(rec, vehicle_id=VID, source="agent", from_date=past_from,
                           until_date=TODAY + datetime.timedelta(days=2),
                           writer="test", writer_version="1", now=_NOW)
        # until > from_date → interval covers from_date → must skip.
        reason = _roster._check_agent_interval(rec, VID, from_date=TODAY_STR)
        assert reason is not None, "closed interval with until > add_date must be skipped"

    @mock_aws
    def test_check_agent_interval_ignores_live_and_backfill_intervals(self):
        ddb = boto3.resource("dynamodb", region_name=REGION)
        rec = _make_rec_table(ddb)
        from _lib import record_coverage as _rc
        # Open backfill interval — should not be flagged.
        _rc.put_interval(rec, vehicle_id=VID, source="backfill", from_date=datetime.date(2026, 7, 1),
                         writer="test", writer_version="1", now=_NOW)
        assert _roster._check_agent_interval(rec, VID, from_date=TODAY_STR) is None


# ── --pause and planner/dispatcher ignore agent intervals ─────────────────────

class TestPauseAndPlannerIgnoreAgentInterval:
    """--pause reads only live# intervals; the planner/dispatcher read live#.
    These tests confirm that agent# intervals are invisible to those paths."""

    @mock_aws
    def test_live_from_excludes_agent_interval(self):
        """_live_from returns only live# intervals; an agent# interval is skipped."""
        ddb = boto3.resource("dynamodb", region_name=REGION)
        rec = _make_rec_table(ddb)
        from _lib import record_coverage as _rc
        # Write an open agent interval.
        _rc.put_interval(rec, vehicle_id=VID, source="agent", from_date=TODAY,
                         writer="test", writer_version="1", now=_NOW)
        # _live_from must return nothing (no live# intervals).
        result = _roster._live_from(_rc, rec, VID, TODAY_STR)
        assert result == []

    @mock_aws
    def test_live_from_returns_live_interval_alongside_agent(self):
        """If a vehicle somehow has both live# and agent# (shouldn't happen in
        production due to I4, but _live_from should still only return live#)."""
        ddb = boto3.resource("dynamodb", region_name=REGION)
        rec = _make_rec_table(ddb)
        from _lib import record_coverage as _rc
        # Manually write both (bypass I4 check) to verify _live_from's filter.
        rec.put_item(Item={
            "vehicleId": VID, "coverageKey": f"agent#{TODAY_STR}",
            "fromDate": TODAY_STR, "writer": "test", "writerVersion": "1",
            "updatedAt": "2026-11-05T10:00:00Z",
        })
        rec.put_item(Item={
            "vehicleId": VID, "coverageKey": f"live#{TODAY_STR}",
            "fromDate": TODAY_STR, "writer": "roster", "writerVersion": "1",
            "updatedAt": "2026-11-05T10:00:00Z",
        })
        result = _roster._live_from(_rc, rec, VID, TODAY_STR)
        keys = [i["coverageKey"] for i in result]
        assert f"live#{TODAY_STR}" in keys
        assert f"agent#{TODAY_STR}" not in keys


# ── Mutation record (M1–M8) ───────────────────────────────────────────────────
#
# The mutants were applied to a git-archive copy of the tree, one at a time; the
# record (which tests failed on each) is fix-notes/g10-mutants-cms.md in the spec.
#
# M1: agent gains 'driving' → it overlaps backfill (top-up stops) → caught
# M2: running-agent check removed → open succeeds with no running agent → caught
# M3: startedBy match dropped → wrong startedBy admitted → caught
# M4: classifier's None admitted → no dataSource passes → caught
# M5: roster-row check removed → live-tier car admitted → caught
# M6: past-date check removed → backdating admitted → caught
# M7: roster skip removed from run() → caught by the run() tests in
#     test_live_tier_roster_dnd_recalls.py (D9 section)
# M8: close-date check removed → a close removes today's coverage → caught

class TestMutations:
    """Property tests named after the mutations they catch.

    The mutations themselves were run against a ``git archive`` copy of the tree
    (the record is the spec folder's ``fix-notes/g10-mutants-cms.md``); these
    tests are the ones that failed on each mutant.
    """

    # M1: agent gains 'driving' → it would overlap the top-up's backfill interval
    @mock_aws
    def test_M1_agent_interval_opens_beside_an_open_backfill_interval(self):
        """M1: ``agent`` must share no kind with ``backfill``, so a car the history
        top-up drives (open backfill interval) can still get an agent interval and
        keeps its generated trips. If ``agent`` gained ``driving``, I4 would refuse
        this put and the test fails."""
        from _lib import record_coverage as _rc
        ddb = boto3.resource("dynamodb", region_name=REGION)
        rec = _make_rec_table(ddb)
        _rc.put_interval(rec, vehicle_id=VID, source="backfill",
                         from_date=datetime.date(2026, 7, 1),
                         writer="test", writer_version="1", now=_NOW)
        _rc.put_interval(rec, vehicle_id=VID, source="agent", from_date=TODAY,
                         writer="test", writer_version="1", now=_NOW)
        keys = sorted(i["coverageKey"] for i in _rc.read_intervals(rec, VID))
        assert keys == [f"agent#{TODAY_STR}", "backfill#2026-07-01"], keys
        assert _rc.KINDS_BY_SOURCE["agent"] == frozenset({"faults"})

    # M8: the close-date check removed
    @pytest.mark.parametrize("until", [TODAY, TODAY - datetime.timedelta(days=1)])
    @mock_aws
    def test_M8_close_on_or_before_today_is_refused(self, capsys, until):
        """M8: ``--until`` today or earlier would take today's faults back out of ADP."""
        ddb = boto3.resource("dynamodb", region_name=REGION)
        veh = _make_vehicles_table(ddb)
        rec = _make_rec_table(ddb)
        veh.put_item(Item=_vehicle_item())
        from _lib import record_coverage as _rc
        _rc.put_interval(rec, vehicle_id=VID, source="agent",
                         from_date=TODAY - datetime.timedelta(days=3),
                         writer="test", writer_version="1", now=_NOW)
        rc = _mod._do_close(
            vehicles_table=veh, rec_table=rec, vehicle_identifier=VID,
            until_date_str=str(until), apply=True, now=_NOW,
        )
        assert rc == 2
        assert "must be after today" in capsys.readouterr().err
        assert "untilDate" not in _rc.read_intervals(rec, VID)[0]

    @mock_aws
    def test_close_tomorrow_is_accepted(self, capsys):
        """Control for M8: the earliest close is tomorrow (today stays covered)."""
        ddb = boto3.resource("dynamodb", region_name=REGION)
        veh = _make_vehicles_table(ddb)
        rec = _make_rec_table(ddb)
        veh.put_item(Item=_vehicle_item())
        from _lib import record_coverage as _rc
        _rc.put_interval(rec, vehicle_id=VID, source="agent", from_date=TODAY,
                         writer="test", writer_version="1", now=_NOW)
        tomorrow = TODAY + datetime.timedelta(days=1)
        rc = _mod._do_close(
            vehicles_table=veh, rec_table=rec, vehicle_identifier=VID,
            until_date_str=str(tomorrow), apply=True, now=_NOW,
        )
        assert rc == 0, capsys.readouterr().err
        assert _rc.read_intervals(rec, VID)[0]["untilDate"] == str(tomorrow)

    # M2: running-agent check removed
    @mock_aws
    def test_M2_removing_running_agent_check_admits_no_agent(self, capsys):
        """M2: without the running-agent check, a vehicle with no agent is wrongly admitted."""
        ddb = boto3.resource("dynamodb", region_name=REGION)
        veh = _make_vehicles_table(ddb)
        rec = _make_rec_table(ddb)
        plan = _make_plan_table(ddb)
        veh.put_item(Item=_vehicle_item())
        # Original: no running agent → should refuse.
        ecs_no = MagicMock()
        ecs_no.list_tasks.return_value = {"taskArns": []}
        rc = _mod._do_open(
            ecs_client=ecs_no, vehicles_table=veh, plan_table=plan, rec_table=rec,
            stage=STAGE, vehicle_identifier=VID, from_date_str=TODAY_STR,
            apply=False, now=_NOW,
        )
        # With the guard in place, it refuses.
        assert rc == 2, "M2 mutation uncaught: running-agent check must reject when no agent running"
        capsys.readouterr()  # clear output

    # M3: startedBy match dropped
    def test_M3_wrong_started_by_is_rejected(self, capsys):
        """M3: a task started by 'cms-live-tier' must not count."""
        ecs = MagicMock()
        ecs.list_tasks.return_value = {
            "taskArns": ["arn:aws:ecs:us-west-2:123:task/fake"]
        }
        ecs.describe_tasks.return_value = {
            "tasks": [_running_agent_task(VIN, started_by="cms-live-tier")]
        }
        result = _mod._check_running_agent(ecs, STAGE, VIN)
        assert result is False, "M3 mutation uncaught: wrong startedBy must not match"

    # M4: classifier's None admitted
    @mock_aws
    def test_M4_none_classifier_refused(self, capsys):
        """M4: dataSource=None must be refused (fail-closed)."""
        ddb = boto3.resource("dynamodb", region_name=REGION)
        veh = _make_vehicles_table(ddb)
        rec = _make_rec_table(ddb)
        plan = _make_plan_table(ddb)
        veh.put_item(Item={"vehicleId": VID, "vin": VIN})  # no dataSource
        ecs = MagicMock()
        ecs.list_tasks.return_value = {"taskArns": ["arn:t"]}
        ecs.describe_tasks.return_value = {"tasks": [_running_agent_task(VIN)]}
        rc = _mod._do_open(
            ecs_client=ecs, vehicles_table=veh, plan_table=plan, rec_table=rec,
            stage=STAGE, vehicle_identifier=VID, from_date_str=TODAY_STR,
            apply=False, now=_NOW,
        )
        assert rc == 2, "M4 mutation uncaught: None dataSource must be refused"
        capsys.readouterr()

    # M5: roster-row check removed
    @mock_aws
    def test_M5_live_tier_row_blocks_open(self, capsys):
        """M5: a vehicle with a live-tier row must be refused."""
        ddb = boto3.resource("dynamodb", region_name=REGION)
        veh = _make_vehicles_table(ddb)
        rec = _make_rec_table(ddb)
        plan = _make_plan_table(ddb)
        veh.put_item(Item=_vehicle_item())
        plan.put_item(Item={"planDate": "roster", "sk": VID, "state": "live"})
        ecs = MagicMock()
        ecs.list_tasks.return_value = {"taskArns": ["arn:t"]}
        ecs.describe_tasks.return_value = {"tasks": [_running_agent_task(VIN)]}
        rc = _mod._do_open(
            ecs_client=ecs, vehicles_table=veh, plan_table=plan, rec_table=rec,
            stage=STAGE, vehicle_identifier=VID, from_date_str=TODAY_STR,
            apply=False, now=_NOW,
        )
        assert rc == 2, "M5 mutation uncaught: live-tier row must block agent interval opening"
        capsys.readouterr()

    # M6: past-date check removed
    @mock_aws
    def test_M6_past_date_is_refused(self, capsys):
        """M6: --from yesterday must be refused."""
        yesterday = TODAY - datetime.timedelta(days=1)
        ddb = boto3.resource("dynamodb", region_name=REGION)
        veh = _make_vehicles_table(ddb)
        rec = _make_rec_table(ddb)
        plan = _make_plan_table(ddb)
        veh.put_item(Item=_vehicle_item())
        ecs = MagicMock()
        ecs.list_tasks.return_value = {"taskArns": ["arn:t"]}
        ecs.describe_tasks.return_value = {"tasks": [_running_agent_task(VIN)]}
        rc = _mod._do_open(
            ecs_client=ecs, vehicles_table=veh, plan_table=plan, rec_table=rec,
            stage=STAGE, vehicle_identifier=VID, from_date_str=str(yesterday),
            apply=False, now=_NOW,
        )
        assert rc == 2, "M6 mutation uncaught: past date must be refused"
        capsys.readouterr()

    # M7: roster skip removed
    @mock_aws
    def test_M7_roster_skip_prevents_overlap_error(self):
        """M7: without the roster skip, an agent car triggers OverlapError;
        _check_agent_interval must return a reason BEFORE _add_vehicle is called."""
        ddb = boto3.resource("dynamodb", region_name=REGION)
        rec = _make_rec_table(ddb)
        from _lib import record_coverage as _rc
        # Open agent interval.
        _rc.put_interval(rec, vehicle_id=VID, source="agent", from_date=TODAY,
                         writer="test", writer_version="1", now=_NOW)
        # The check must return a non-None reason (with the add date passed in).
        reason = _roster._check_agent_interval(rec, VID, from_date=TODAY_STR)
        assert reason is not None, (
            "M7 mutation uncaught: _check_agent_interval must return a reason for "
            "an open agent interval so the roster can skip before OverlapError"
        )
        # Verify that if we tried to write a live interval without the check,
        # OverlapError would occur (proving the check is necessary).
        with pytest.raises(_rc.OverlapError):
            _rc.put_interval(rec, vehicle_id=VID, source="live", from_date=TODAY,
                             writer="roster", writer_version="1", now=_NOW)

# ── New mutations introduced by F26.1 fixes (M10–M13) ───────────────────────
#
# M10: _check_agent_interval reverts to open-only (ignores closed intervals)
# M11: W2 VIN re-check dropped (vehicleId-hit skips vin-index validation)
# M12: W3 read-back comparison dropped (prints without comparing rb_item vs item)
# M13: lastStatus filter dropped (PENDING tasks admitted as RUNNING)
#
# These are caught by the tests below; the mutations were run against a
# git-archive copy (results in fix-notes/g10-mutants-cms.md).

class TestNewMutations:
    """Catches for the four mutations added by F26.1."""

    # M10: roster skip reverts to open-only
    @mock_aws
    def test_M10_closed_interval_covering_add_date_is_still_skipped(self):
        """M10: reverting _check_agent_interval to open-only means a closed interval
        that still covers the add date would not skip → OverlapError reaches run()."""
        ddb = boto3.resource("dynamodb", region_name=REGION)
        rec = _make_rec_table(ddb)
        from _lib import record_coverage as _rc
        past_from = TODAY - datetime.timedelta(days=3)
        _rc.put_interval(rec, vehicle_id=VID, source="agent", from_date=past_from,
                         writer="test", writer_version="1", now=_NOW)
        _rc.close_interval(rec, vehicle_id=VID, source="agent", from_date=past_from,
                           until_date=TODAY + datetime.timedelta(days=2),
                           writer="test", writer_version="1", now=_NOW)
        reason = _roster._check_agent_interval(rec, VID, from_date=TODAY_STR)
        assert reason is not None, (
            "M10 uncaught: closed interval with untilDate > add_date must be skipped"
        )

    # M11: W2 VIN re-check dropped
    @mock_aws
    def test_M11_vehicleid_hit_with_two_vin_rows_is_refused(self):
        """M11: dropping the vin-index re-check after a vehicleId hit allows the
        re-key residue to get an interval on the old (about-to-be-deleted) row."""
        ddb = boto3.resource("dynamodb", region_name=REGION)
        tbl = _make_vehicles_table(ddb)
        tbl.put_item(Item={"vehicleId": "VEH-OLD", "vin": VIN, "dataSource": "vehicle-telemetry"})
        tbl.put_item(Item={"vehicleId": VIN, "vin": VIN, "dataSource": "vehicle-telemetry"})
        with pytest.raises(ValueError, match="re-key"):
            _mod._resolve_vehicle(tbl, "VEH-OLD"), "M11 uncaught: two-row VIN must be refused"

    # M12: W3 read-back comparison dropped — S1 refactored: check untilDate (concurrent
    # close) and absent (no item).  The old vehicleId check was unreachable on real DynamoDB.
    @mock_aws
    def test_M12_apply_returns_2_on_absent_read_back(self, capsys):
        """S1/M12: if the read-back returns no item the script must refuse with rc 2."""
        ddb = boto3.resource("dynamodb", region_name=REGION)
        veh = _make_vehicles_table(ddb)
        plan = _make_plan_table(ddb)
        veh.put_item(Item=_vehicle_item())
        ecs = MagicMock()
        ecs.list_tasks.return_value = {"taskArns": ["arn:t"]}
        ecs.describe_tasks.return_value = {"tasks": [_running_agent_task(VIN)]}

        class _NoReadBackTable:
            def __init__(self, real):
                self._r = real
            def get_item(self, **kw):
                return {}          # no "Item" key → absent
            def query(self, **kw):
                return self._r.query(**kw)
            def put_item(self, **kw):
                return self._r.put_item(**kw)
            @property
            def meta(self):
                return self._r.meta

        real_rec = _make_rec_table(ddb)
        wrapped = _NoReadBackTable(real_rec)
        rc = _mod._do_open(
            ecs_client=ecs, vehicles_table=veh, plan_table=plan, rec_table=wrapped,
            stage=STAGE, vehicle_identifier=VID,
            from_date_str=TODAY_STR, apply=True, now=_NOW,
        )
        assert rc == 2, "M12/S1 uncaught: absent read-back must exit 2"
        err = capsys.readouterr().err
        assert "REFUSED" in err, err

    @mock_aws
    def test_M12_apply_exits_nonzero_when_read_back_has_untildate(self, capsys):
        """S1/M12: a concurrent close adds untilDate to the read-back; the script
        must refuse rather than silently accepting the inconsistent item."""
        ddb = boto3.resource("dynamodb", region_name=REGION)
        veh = _make_vehicles_table(ddb)
        plan = _make_plan_table(ddb)
        veh.put_item(Item=_vehicle_item())
        ecs = MagicMock()
        ecs.list_tasks.return_value = {"taskArns": ["arn:t"]}
        ecs.describe_tasks.return_value = {"tasks": [_running_agent_task(VIN)]}

        class _ConcurrentCloseTable:
            def __init__(self, real):
                self._r = real
            def get_item(self, **kw):
                resp = self._r.get_item(**kw)
                if "Item" in resp:
                    # Simulate a concurrent close injecting an untilDate.
                    resp["Item"] = dict(resp["Item"], untilDate=TODAY_STR)
                return resp
            def query(self, **kw):
                return self._r.query(**kw)
            def put_item(self, **kw):
                return self._r.put_item(**kw)
            @property
            def meta(self):
                return self._r.meta

        real_rec = _make_rec_table(ddb)
        wrapped = _ConcurrentCloseTable(real_rec)
        rc = _mod._do_open(
            ecs_client=ecs, vehicles_table=veh, plan_table=plan, rec_table=wrapped,
            stage=STAGE, vehicle_identifier=VID,
            from_date_str=TODAY_STR, apply=True, now=_NOW,
        )
        assert rc == 2, "M12 uncaught: concurrent close in read-back must exit non-zero"
        err = capsys.readouterr().err
        assert "REFUSED" in err, err

    # M13: lastStatus filter dropped
    def test_M13_pending_task_must_not_count(self):
        """M13: dropping lastStatus=='RUNNING' filter lets PENDING tasks open intervals."""
        task = _running_agent_task(VIN)
        task["lastStatus"] = "PENDING"
        client = MagicMock()
        client.list_tasks.return_value = {"taskArns": [task["taskArn"]]}
        client.describe_tasks.return_value = {"tasks": [task]}
        result = _mod._check_running_agent(client, STAGE, VIN)
        assert result is False, "M13 uncaught: PENDING task must not count as RUNNING"


# ── S1: --stage choices guard ─────────────────────────────────────────────────

class TestStageChoices:
    """S1: ``--stage`` must only accept ``'staging'``.

    Mirrors ``live_tier_roster.py`` which already has ``choices=['staging']``.
    When prod returns, the choice list is updated as a conscious decision, not a
    latent default.

    Mutation catch: remove ``choices=['staging']`` from the ``--stage``
    ``add_argument`` call → ``parse_args(['--stage', 'prod', ...])`` no longer
    raises SystemExit → ``test_stage_prod_is_rejected`` fails.
    """

    def test_stage_prod_is_rejected(self):
        """S1: ``--stage prod`` must exit 2 (not a valid choice)."""
        with pytest.raises(SystemExit) as ei:
            _mod.parse_args(
                ["--stage", "prod", "--vehicle-id", VID, "--open", "--from", TODAY_STR]
            )
        assert ei.value.code == 2, (
            "S1 mutant uncaught: --stage prod must be refused with exit code 2"
        )

    def test_stage_staging_is_accepted(self):
        """S1 control: ``--stage staging`` is the allowed value."""
        args = _mod.parse_args(
            ["--stage", STAGE, "--vehicle-id", VID, "--open", "--from", TODAY_STR]
        )
        assert args.stage == STAGE

    def test_stage_arbitrary_string_is_rejected(self):
        """S1: an arbitrary stage name must be rejected."""
        with pytest.raises(SystemExit) as ei:
            _mod.parse_args(
                ["--stage", "development", "--vehicle-id", VID,
                 "--open", "--from", TODAY_STR]
            )
        assert ei.value.code == 2


# ── S4: strict vin-index id check in _resolve_vehicle ────────────────────────

class TestResolveVehicleS4:
    """S4: ``idx_ids != [vehicle_id]`` — the mirror-case invariant.

    The original check was ``len(idx_ids) != 1``, which only detects the presence
    of exactly one GSI result; it passes when the one result is the *wrong*
    vehicleId (the mirror case of migrate_vehicle_id).

    The new check is ``idx_ids != [str(item.get("vehicleId", ""))]``, which
    additionally verifies the result equals the base-table row's vehicleId.

    Mutation catch: revert to ``len(idx_ids) != 1`` → the wrapping table below
    returns one result but with a different vehicleId → the len check passes (no
    raise), so ``pytest.raises(ValueError)`` does not fire → test fails.
    """

    @mock_aws
    def test_raises_when_gsi_returns_different_vehicleid_than_base_table(self):
        """S4 mirror case: base table has vehicleId=VIN; GSI returns VEH-OLD.

        Old check (len != 1): 1 result → does NOT raise → silently accepts.
        New check (idx_ids != [vehicle_id]): ["VEH-OLD"] != [VIN] → RAISES.
        """
        ddb = boto3.resource("dynamodb", region_name=REGION)
        real_tbl = _make_vehicles_table(ddb)
        real_tbl.put_item(
            Item={"vehicleId": VIN, "vin": VIN, "dataSource": "vehicle-telemetry"}
        )

        class _WrongVehicleIdGSI:
            """GSI returns a row with a *different* vehicleId (simulates re-key
            lag where only the old row is visible in the vin-index)."""
            def __init__(self, real):
                self._r = real
            def get_item(self, **kw):
                return self._r.get_item(**kw)
            def query(self, **kw):
                # Exactly 1 result, but vehicleId is the old row's id, not VIN.
                return {"Items": [{"vehicleId": "VEH-OLD", "vin": VIN}]}
            @property
            def meta(self):
                return self._r.meta

        wrapped = _WrongVehicleIdGSI(real_tbl)
        with pytest.raises(ValueError):
            _mod._resolve_vehicle(wrapped, VIN)

    @mock_aws
    def test_accepts_when_gsi_returns_matching_vehicleid(self):
        """S4 control: GSI returns the same vehicleId as the base table → accepted."""
        ddb = boto3.resource("dynamodb", region_name=REGION)
        tbl = _make_vehicles_table(ddb)
        tbl.put_item(Item=_vehicle_item())
        result = _mod._resolve_vehicle(tbl, VID)
        assert result["vehicleId"] == VID

    @mock_aws
    def test_raises_when_vin_based_row_gsi_returns_zero_ids(self):
        """S4 edge: GSI returns no rows (empty) for the base-table row's VIN.

        idx_ids = [] which != [vehicle_id] → raises (same as the existing two-row
        path, now also covering the zero-row case for the vehicleId-hit branch).
        """
        ddb = boto3.resource("dynamodb", region_name=REGION)
        real_tbl = _make_vehicles_table(ddb)
        real_tbl.put_item(Item=_vehicle_item())  # vehicleId=VID, vin=VIN

        class _EmptyGSI:
            def __init__(self, real):
                self._r = real
            def get_item(self, **kw):
                return self._r.get_item(**kw)
            def query(self, **kw):
                return {"Items": []}  # GSI sees nothing
            @property
            def meta(self):
                return self._r.meta

        wrapped = _EmptyGSI(real_tbl)
        with pytest.raises(ValueError):
            _mod._resolve_vehicle(wrapped, VID)
