# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Stage-explicit, field-preserving seed for VSA demo events.

issue: issues/2026-12-09-demo-events-seed-drift/

Covers each MUST from brief-A-seed.md:
  MUST 1 — --stage and --region required; env vars never fallbacks; exit 2 before boto3
  MUST 2 — dry run default; --apply writes; --list no-AWS; --event-id filter
  MUST 3 — missing row: conditional put_item; existing row: update_item SET drifted keys only
  MUST 4 — live-only fields (applicableModels, estimatedCost …) byte-identical after a write
  MUST 5 — post-apply read-back; mismatch → exit 3
  MUST 6 — unchanged row is not written

Mutants each test must turn RED:
  M1  stage falls back to os.environ.get("DEPLOYMENT_STAGE","prod")
  M2  region falls back to "us-east-1"
  M3  env var accepted in place of flag
  M4  existing rows written with put_item(Item=entry) — loses applicableModels
  M5  dry run calls the write path
  M6  read-back check skipped (wrapper silently drops update → exit 3 missed)
  M7  every row SET on every run (no diff)
  M8  read-back skips the fields the seed doesn't own
  M9  a failed write raises instead of exiting 3
Run all of them: issues/2026-12-09-demo-events-seed-drift/mutate.py.
"""
from __future__ import annotations

import os
import sys
from decimal import Decimal

import boto3
import pytest
from moto import mock_aws

_SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import seed_vsa_demo_events as seed  # noqa: E402
import readonly_guard  # noqa: E402
from botocore.exceptions import BotoCoreError, ClientError  # noqa: E402

STAGE = "test"
REGION = "us-west-2"
TABLE_NAME = f"cms-{STAGE}-event-catalog"

# Pick two stable entries for focused tests.
_FLAT_TIRE_ID = "maintenance.flat_tire"
_BRAKE_ID = "maintenance.brake_system_fault"

_FLAT_TIRE_ENTRY = next(e for e in seed.EVENTS if e["event_id"] == _FLAT_TIRE_ID)
_BRAKE_ENTRY = next(e for e in seed.EVENTS if e["event_id"] == _BRAKE_ID)


# ── Fixtures ──────────────────────────────────────────────────────────────────

@pytest.fixture
def table(monkeypatch):
    """Moto-backed DynamoDB table seeded with just the event-catalog PK."""
    monkeypatch.delenv("AWS_ENDPOINT_URL", raising=False)
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name=REGION)
        ddb.create_table(
            TableName=TABLE_NAME,
            KeySchema=[{"AttributeName": "event_id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "event_id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        yield ddb.Table(TABLE_NAME)


def _get(table, event_id):
    return table.get_item(Key={"event_id": event_id}, ConsistentRead=True).get("Item")


# ── MUST 1: required flags, env vars not accepted ─────────────────────────────

def test_no_flags_exits_2_even_with_env_vars_set(monkeypatch, capsys):
    """M1 / M2 / M3: both env vars set, no flags → exit 2, boto3.Session never called."""
    monkeypatch.setenv("DEPLOYMENT_STAGE", "prod")
    monkeypatch.setenv("AWS_REGION", "us-east-1")

    def _boom(*a, **k):
        raise AssertionError("boto3 touched")

    monkeypatch.setattr(seed.boto3, "Session", _boom)

    rc = seed.main([])
    assert rc == 2, "expected exit 2 when flags are absent even with env vars set"


def test_missing_stage_exits_2(monkeypatch):
    """M1: --stage absent → exit 2."""
    monkeypatch.delenv("DEPLOYMENT_STAGE", raising=False)
    def _boom(*a, **k): raise AssertionError("boto3 touched")
    monkeypatch.setattr(seed.boto3, "Session", _boom)
    assert seed.main(["--region", REGION]) == 2


def test_missing_region_exits_2(monkeypatch):
    """M2: --region absent → exit 2."""
    monkeypatch.delenv("AWS_REGION", raising=False)
    def _boom(*a, **k): raise AssertionError("boto3 touched")
    monkeypatch.setattr(seed.boto3, "Session", _boom)
    assert seed.main(["--stage", STAGE]) == 2


def test_error_message_names_both_flags(monkeypatch, capsys):
    """M3: error must name --stage and --region so the caller knows both are required."""
    monkeypatch.delenv("DEPLOYMENT_STAGE", raising=False)
    monkeypatch.delenv("AWS_REGION", raising=False)
    seed.main([])
    err = capsys.readouterr().err
    assert "--stage" in err, f"error did not mention --stage: {err!r}"
    assert "--region" in err, f"error did not mention --region: {err!r}"


# ── MUST 2: --list, dry-run default, --apply, --event-id ─────────────────────

def test_list_works_without_stage_or_region():
    """--list requires no AWS flags and must exit 0."""
    assert seed.main(["--list"]) == 0


def test_unknown_event_id_exits_2():
    """--event-id with an unknown ID → exit 2."""
    assert seed.main(["--stage", STAGE, "--region", REGION, "--event-id", "does.not.exist"]) == 2


def test_seed_dry_run_makes_no_writes(table):
    """M5: seed(..., dry_run=True) must not call put_item or update_item on the table.
    That dry run is main()'s default is pinned by test_main_default_is_dry_run."""
    writes = []

    class _RecordsWrites:
        def get_item(self, **kw):
            return table.get_item(**kw)

        def scan(self, **kw):  # the --apply units-switch guard's read (review g3d4a cycle 2 W2)
            return table.scan(**kw)

        def put_item(self, **kw):
            writes.append(("put", kw))
            return table.put_item(**kw)

        def update_item(self, **kw):
            writes.append(("update", kw))
            return table.update_item(**kw)

        @property
        def meta(self):
            return table.meta

    # dry_run=True (the default)
    rc = seed.seed(stage=STAGE, region=REGION, dry_run=True, _table=_RecordsWrites())
    assert rc == 0
    assert not writes, f"dry run made {len(writes)} write call(s): {writes[:3]}"


def test_event_id_filter_limits_rows(table):
    """--event-id limits the seed to only that row."""
    written = []

    class _RecordsWrites:
        def get_item(self, **kw):
            return table.get_item(**kw)

        def scan(self, **kw):  # the --apply units-switch guard's read (review g3d4a cycle 2 W2)
            return table.scan(**kw)

        def put_item(self, Item, **kw):
            written.append(Item["event_id"])
            return table.put_item(Item=Item, **kw)

        def update_item(self, **kw):
            written.append(kw["Key"]["event_id"])
            return table.update_item(**kw)

        @property
        def meta(self):
            return table.meta

    rc = seed.seed(stage=STAGE, region=REGION, dry_run=False,
                   event_ids=[_FLAT_TIRE_ID], _table=_RecordsWrites())
    assert rc == 0
    assert written == [_FLAT_TIRE_ID]


# ── MUST 3: missing → conditional put; existing → update_item SET drifted ────

def test_missing_row_is_created(table):
    """MUST 3a: a row absent from the table is put_item'd with the entry."""
    rc = seed.seed(stage=STAGE, region=REGION, dry_run=False,
                   event_ids=[_FLAT_TIRE_ID], _table=table)
    assert rc == 0
    item = _get(table, _FLAT_TIRE_ID)
    assert item is not None
    assert item["event_id"] == _FLAT_TIRE_ID
    assert item["dtc_code"] == "C2206"


def test_existing_row_drifted_field_updated(table):
    """MUST 3b: an existing row with one drifted seed field gets update_item SET for that key."""
    # Pre-seed with wrong threshold_value
    stale = {**_FLAT_TIRE_ENTRY, "threshold_value": Decimal("99")}
    table.put_item(Item=stale)

    rc = seed.seed(stage=STAGE, region=REGION, dry_run=False,
                   event_ids=[_FLAT_TIRE_ID], _table=table)
    assert rc == 0
    item = _get(table, _FLAT_TIRE_ID)
    assert item["threshold_value"] == _FLAT_TIRE_ENTRY["threshold_value"]


# ── MUST 4: live-only fields preserved ───────────────────────────────────────

def test_live_only_fields_preserved_after_update(table):
    """M4: a row carrying applicableModels, applicableModelsUpdatedAt, estimatedCost
    plus one drifted seed field (threshold_value) keeps the three live-only fields
    and gets the seed value for the drifted field.
    """
    live = {
        **_FLAT_TIRE_ENTRY,
        "threshold_value": Decimal("99"),          # drifted — seed wins
        "applicableModels": ["MERIDIAN-AZIMUTH", "MERIDIAN-TRAILWIND"],    # live-only — must survive
        "applicableModelsUpdatedAt": "2026-01-01", # live-only — must survive
        "estimatedCost": Decimal("350"),           # live-only — must survive
    }
    table.put_item(Item=live)

    rc = seed.seed(stage=STAGE, region=REGION, dry_run=False,
                   event_ids=[_FLAT_TIRE_ID], _table=table)
    assert rc == 0

    after = _get(table, _FLAT_TIRE_ID)
    # Seed-owned drifted field is corrected.
    assert after["threshold_value"] == _FLAT_TIRE_ENTRY["threshold_value"], \
        "seed did not update the drifted field"
    # Live-only fields are intact.
    assert after.get("applicableModels") == ["MERIDIAN-AZIMUTH", "MERIDIAN-TRAILWIND"], \
        "applicableModels was clobbered (M4: put_item replaced the row)"
    assert after.get("applicableModelsUpdatedAt") == "2026-01-01", \
        "applicableModelsUpdatedAt was lost"
    assert after.get("estimatedCost") == Decimal("350"), \
        "estimatedCost was lost"


# ── MUST 5: read-back exit 3 on mismatch ─────────────────────────────────────

def test_read_back_exits_3_when_write_silently_dropped(table):
    """M6: when update_item is silently dropped (the row's value never changes),
    the post-apply read-back must detect the mismatch and return exit 3.
    """
    # Pre-seed with a drifted value so the seed _wants_ to update.
    stale = {**_FLAT_TIRE_ENTRY, "threshold_value": Decimal("99")}
    table.put_item(Item=stale)

    class _DropsUpdates:
        """Wraps the table but discards every update_item call."""

        def get_item(self, **kw):
            return table.get_item(**kw)

        def scan(self, **kw):  # the --apply units-switch guard's read (review g3d4a cycle 2 W2)
            return table.scan(**kw)

        def put_item(self, **kw):
            return table.put_item(**kw)

        def update_item(self, **kw):
            pass  # silently drop

        @property
        def meta(self):
            return table.meta

    rc = seed.seed(stage=STAGE, region=REGION, dry_run=False,
                   event_ids=[_FLAT_TIRE_ID], _table=_DropsUpdates())
    assert rc == 3, "expected exit 3 when read-back detects a mismatch"


# ── MUST 6: unchanged rows not written ───────────────────────────────────────

def test_unchanged_row_not_written(table):
    """M7: a row already matching the seed entry must not trigger put_item or update_item."""
    # Seed the row with its exact current entry values.
    table.put_item(Item=dict(_FLAT_TIRE_ENTRY))

    writes = []

    class _RecordsWrites:
        def get_item(self, **kw):
            return table.get_item(**kw)

        def scan(self, **kw):  # the --apply units-switch guard's read (review g3d4a cycle 2 W2)
            return table.scan(**kw)

        def put_item(self, **kw):
            writes.append("put")
            return table.put_item(**kw)

        def update_item(self, **kw):
            writes.append("update")
            return table.update_item(**kw)

        @property
        def meta(self):
            return table.meta

    rc = seed.seed(stage=STAGE, region=REGION, dry_run=False,
                   event_ids=[_FLAT_TIRE_ID], _table=_RecordsWrites())
    assert rc == 0
    assert not writes, f"unchanged row triggered {writes} — M7: diff check missing"


def test_all_unchanged_rows_produce_exit_0_no_writes(table):
    """M7 (full run): pre-seed every entry exactly; no writes should occur."""
    for entry in seed.EVENTS:
        table.put_item(Item=dict(entry))

    writes = []

    class _RecordsWrites:
        def get_item(self, **kw):
            return table.get_item(**kw)

        def scan(self, **kw):  # the --apply units-switch guard's read (review g3d4a cycle 2 W2)
            return table.scan(**kw)

        def put_item(self, **kw):
            writes.append("put")
            return table.put_item(**kw)

        def update_item(self, **kw):
            writes.append("update")
            return table.update_item(**kw)

        @property
        def meta(self):
            return table.meta

    rc = seed.seed(stage=STAGE, region=REGION, dry_run=False, _table=_RecordsWrites())
    assert rc == 0
    assert not writes, f"all-unchanged run triggered {len(writes)} writes — M7"


# ── Architect additions (prompt 96): kept-field read-back, failed writes, mode flags ─

class _Wrap:
    """Delegates to the moto table; subclasses override one method."""

    def __init__(self, table):
        self._t = table
        self.updates = []

    def get_item(self, **kw):
        return self._t.get_item(**kw)

    def scan(self, **kw):  # the --apply units-switch guard's read (review g3d4a cycle 2 W2)
        return self._t.scan(**kw)

    def put_item(self, **kw):
        return self._t.put_item(**kw)

    def update_item(self, **kw):
        self.updates.append(kw)
        return self._t.update_item(**kw)

    @property
    def meta(self):
        return self._t.meta


def test_read_back_exits_3_when_a_live_only_field_changes(table):
    """M8: the write lands but a field the seed doesn't own is lost; read-back must see it."""
    live = {**_FLAT_TIRE_ENTRY, "threshold_value": Decimal("99"),
            "applicableModels": ["MERIDIAN-AZIMUTH"]}
    table.put_item(Item=live)

    class _AlsoStrips(_Wrap):
        def update_item(self, **kw):
            super().update_item(**kw)
            self._t.update_item(Key=kw["Key"], UpdateExpression="REMOVE applicableModels")

    rc = seed.seed(stage=STAGE, region=REGION, dry_run=False,
                   event_ids=[_FLAT_TIRE_ID], _table=_AlsoStrips(table))
    assert rc == 3


def test_failed_write_exits_3_and_later_rows_still_run(table):
    """A ClientError on one row is reported (exit 3), not a traceback, and the next row runs."""
    from botocore.exceptions import ClientError

    table.put_item(Item={**_BRAKE_ENTRY, "threshold_value": Decimal("7")})
    table.put_item(Item={**_FLAT_TIRE_ENTRY, "threshold_value": Decimal("99")})

    class _FailsBrake(_Wrap):
        def update_item(self, **kw):
            if kw["Key"]["event_id"] == _BRAKE_ID:
                raise ClientError({"Error": {"Code": "ConditionalCheckFailedException",
                                             "Message": "gone"}}, "UpdateItem")
            return super().update_item(**kw)

    rc = seed.seed(stage=STAGE, region=REGION, dry_run=False,
                   event_ids=[_BRAKE_ID, _FLAT_TIRE_ID], _table=_FailsBrake(table))
    assert rc == 3
    assert _get(table, _FLAT_TIRE_ID)["threshold_value"] == _FLAT_TIRE_ENTRY["threshold_value"]


def test_update_sets_only_drifted_keys_and_never_removes(table):
    """M7/M4 shape check: one drifted key -> one SET clause naming it; no REMOVE."""
    table.put_item(Item={**_FLAT_TIRE_ENTRY, "threshold_value": Decimal("99"),
                         "applicableModels": ["X"]})
    w = _Wrap(table)
    rc = seed.seed(stage=STAGE, region=REGION, dry_run=False,
                   event_ids=[_FLAT_TIRE_ID], _table=w)
    assert rc == 0
    assert len(w.updates) == 1
    expr = w.updates[0]["UpdateExpression"]
    assert "REMOVE" not in expr.upper()
    assert list(w.updates[0]["ExpressionAttributeNames"].values()) == ["threshold_value"]
    assert w.updates[0].get("ConditionExpression") == "attribute_exists(event_id)"


def test_dry_run_and_apply_together_is_refused(monkeypatch):
    def _boom(*a, **k):
        raise AssertionError("boto3 touched")
    monkeypatch.setattr(seed.boto3, "Session", _boom)
    with pytest.raises(SystemExit) as exc:
        seed.main(["--stage", "staging", "--region", "us-west-2", "--dry-run", "--apply"])
    assert exc.value.code == 2


def test_stage_env_var_is_not_a_fallback_when_region_flag_given(monkeypatch):
    """M3 (stage only): DEPLOYMENT_STAGE set, --region given, --stage absent -> exit 2."""
    def _boom(*a, **k):
        raise AssertionError("boto3 touched")
    monkeypatch.setattr(seed.boto3, "Session", _boom)
    monkeypatch.setenv("DEPLOYMENT_STAGE", "staging")
    assert seed.main(["--region", "us-west-2"]) == 2
    monkeypatch.setenv("AWS_REGION", "us-west-2")
    assert seed.main(["--stage", "staging"]) == 2


def test_dry_run_leaves_a_drifted_existing_row_alone(table):
    """M5 (update path): dry run on a row that would be updated writes nothing."""
    live = {**_FLAT_TIRE_ENTRY, "threshold_value": Decimal("99"), "applicableModels": ["X"]}
    table.put_item(Item=live)
    w = _Wrap(table)
    rc = seed.seed(stage=STAGE, region=REGION, dry_run=True, event_ids=[_FLAT_TIRE_ID], _table=w)
    assert rc == 0
    assert not w.updates
    assert _get(table, _FLAT_TIRE_ID) == live


# ── S1: readonly_guard autouse cleanup ────────────────────────────────────────

@pytest.fixture(autouse=True)
def _uninstall_guard():
    """Ensure the readonly_guard process guard is removed after every test.

    main() installs it on dry-run; without cleanup it poisons later tests
    that call real moto writes.
    """
    yield
    readonly_guard._uninstall_process_guard_for_tests()
    if boto3.DEFAULT_SESSION is not None:
        try:
            boto3.DEFAULT_SESSION.events.unregister("before-call.*.*", unique_id="readonly-guard")
        except Exception:
            pass


# ── C1: main()-level dry-run default tests ───────────────────────────────────

def _make_fake_session(table, recorded_names):
    """Return a fake boto3.Session whose .resource("dynamodb").Table(name) records name
    and delegates to a _Wrap of the given moto table."""

    class _FakeTable(_Wrap):
        pass

    class _FakeResource:
        def Table(self, name):
            recorded_names.append(name)
            return _FakeTable(table)

    class _FakeSession:
        def resource(self, service, **_kw):
            if service == "dynamodb":
                return _FakeResource()
            raise AssertionError(f"unexpected resource: {service}")

    return _FakeSession()


def test_main_default_is_dry_run(table, monkeypatch):
    """C1(a): main([--stage, --region]) is dry run by default — R5 mutant caught.

    Installs a fake Session so we can count writes and check the table name.
    """
    table.put_item(Item={**_FLAT_TIRE_ENTRY, "threshold_value": Decimal("99")})
    names = []
    monkeypatch.setattr(seed.boto3, "Session", lambda *a, **kw: _make_fake_session(table, names))

    rc = seed.main(["--stage", STAGE, "--region", REGION, "--event-id", _FLAT_TIRE_ID])
    assert rc == 0, f"expected rc 0 from default dry run, got {rc}"
    # table name must be constructed from the stage flag
    assert names and names[0] == f"cms-{STAGE}-event-catalog", f"table name: {names}"
    # the drifted row must be untouched
    assert _get(table, _FLAT_TIRE_ID)["threshold_value"] == Decimal("99"), "dry run wrote to the table"


def test_main_explicit_dry_run_flag(table, monkeypatch):
    """C1(b): main([--stage, --region, --dry-run]) is also dry run — R5 mutant caught."""
    table.put_item(Item={**_FLAT_TIRE_ENTRY, "threshold_value": Decimal("99")})
    names = []
    monkeypatch.setattr(seed.boto3, "Session", lambda *a, **kw: _make_fake_session(table, names))

    rc = seed.main(["--stage", STAGE, "--region", REGION, "--dry-run", "--event-id", _FLAT_TIRE_ID])
    assert rc == 0
    assert _get(table, _FLAT_TIRE_ID)["threshold_value"] == Decimal("99"), "dry run wrote to the table"


def test_main_apply_writes_exactly_one_update(table, monkeypatch):
    """C1(c): main([--stage, --region, --apply]) writes the drifted row — positive control."""
    table.put_item(Item={**_FLAT_TIRE_ENTRY, "threshold_value": Decimal("99")})
    updates = []
    names = []

    class _CountingWrap(_Wrap):
        def update_item(self, **kw):
            updates.append(kw)
            return super().update_item(**kw)

    class _CountingResource:
        def Table(self, name):
            names.append(name)
            return _CountingWrap(table)

    class _CountingSession:
        def resource(self, service, **_kw):
            return _CountingResource()

    monkeypatch.setattr(seed.boto3, "Session", lambda *a, **kw: _CountingSession())

    rc = seed.main(["--stage", STAGE, "--region", REGION, "--apply", "--event-id", _FLAT_TIRE_ID])
    assert rc == 0, f"expected rc 0 from apply, got {rc}"
    assert len(updates) == 1, f"expected exactly 1 update, got {len(updates)}"
    assert _get(table, _FLAT_TIRE_ID)["threshold_value"] == _FLAT_TIRE_ENTRY["threshold_value"]


# ── W1: main() --event-id wiring ─────────────────────────────────────────────

def test_main_event_id_wires_through_to_seed(table, monkeypatch):
    """W1/R4: main --apply --event-id flat_tire with two drifted rows; only flat_tire updated."""
    table.put_item(Item={**_FLAT_TIRE_ENTRY, "threshold_value": Decimal("99")})
    table.put_item(Item={**_BRAKE_ENTRY, "threshold_value": Decimal("7")})
    updates = []
    names = []

    class _CountingWrap(_Wrap):
        def update_item(self, **kw):
            updates.append(kw["Key"]["event_id"])
            return super().update_item(**kw)

    class _FakeResource:
        def Table(self, name):
            names.append(name)
            return _CountingWrap(table)

    class _FakeSession:
        def resource(self, service, **_kw):
            return _FakeResource()

    monkeypatch.setattr(seed.boto3, "Session", lambda *a, **kw: _FakeSession())

    rc = seed.main(["--stage", STAGE, "--region", REGION, "--apply",
                    "--event-id", _FLAT_TIRE_ID])
    assert rc == 0
    assert updates == [_FLAT_TIRE_ID], f"expected only flat_tire updated, got {updates}"
    # brake row must be untouched
    assert _get(table, _BRAKE_ID)["threshold_value"] == Decimal("7"), "brake row was touched"


# ── W2: conditional create race tests ────────────────────────────────────────

def test_conditional_create_carries_condition_expression(table):
    """W2/R8: a missing row's put_item must carry ConditionExpression (races safe).

    Uses a wrapper whose get_item returns no Item while moto already holds the row.
    After the ConditionalCheckFailedException, the seed re-reads and updates instead.
    The key check: the original put_item call carried a ConditionExpression.
    """
    # Pre-load the row in moto so the conditional put will fail.
    live_row = {**_FLAT_TIRE_ENTRY, "threshold_value": Decimal("99"),
                "applicableModels": ["MERIDIAN-AZIMUTH"]}
    table.put_item(Item=live_row)
    put_calls = []

    class _HidesRow(_Wrap):
        """First get_item returns empty (simulates read-before-write window)."""
        _first_get = True

        def get_item(self, **kw):
            if self._first_get and kw["Key"]["event_id"] == _FLAT_TIRE_ID:
                self._first_get = False
                return {}  # hides the row — triggers create path
            return self._t.get_item(**kw)

        def put_item(self, **kw):
            put_calls.append(kw)
            return self._t.put_item(**kw)

    w = _HidesRow(table)
    rc = seed.seed(stage=STAGE, region=REGION, dry_run=False,
                   event_ids=[_FLAT_TIRE_ID], _table=w)
    assert rc == 0
    assert put_calls, "no put_item was called on the create path"
    assert put_calls[0].get("ConditionExpression") is not None, \
        "put_item did not carry ConditionExpression (R8: unconditional overwrite)"
    # applicableModels must still be there after the race recovery
    after = _get(table, _FLAT_TIRE_ID)
    assert after.get("applicableModels") == ["MERIDIAN-AZIMUTH"], \
        "applicableModels lost after conditional-create race"
    assert after["threshold_value"] == _FLAT_TIRE_ENTRY["threshold_value"], \
        "drifted key was not corrected after race recovery"


def test_conditional_create_race_reread_missing_exits_3(table):
    """W2/R6: if re-read after ConditionalCheckFailedException also returns nothing → rc 3."""
    # Pre-seed the row so moto raises ConditionalCheckFailed on conditional put.
    table.put_item(Item=dict(_FLAT_TIRE_ENTRY))

    class _AlwaysHidesRow(_Wrap):
        """get_item always returns empty; put_item delegates to moto (triggers conflict)."""

        def get_item(self, **kw):
            return {}  # always hide the row

        def put_item(self, **kw):
            return self._t.put_item(**kw)  # moto raises ConditionalCheckFailed

    rc = seed.seed(stage=STAGE, region=REGION, dry_run=False,
                   event_ids=[_FLAT_TIRE_ID], _table=_AlwaysHidesRow(table))
    assert rc == 3, f"expected rc 3 when re-read after race returns nothing, got {rc}"


# ── W3: existing row missing a seed-owned key ─────────────────────────────────

def test_existing_row_missing_seed_key_is_updated(table):
    """W3/R2: an existing row that lacks a seed-owned key (json_fields) is treated as drifted."""
    # Pre-seed flat_tire without json_fields (plus a live-only field).
    no_json = {k: v for k, v in _FLAT_TIRE_ENTRY.items() if k != "json_fields"}
    no_json["applicableModels"] = ["MERIDIAN-AZIMUTH", "MERIDIAN-TRAILWIND"]
    table.put_item(Item=no_json)

    rc = seed.seed(stage=STAGE, region=REGION, dry_run=False,
                   event_ids=[_FLAT_TIRE_ID], _table=table)
    assert rc == 0
    after = _get(table, _FLAT_TIRE_ID)
    assert after.get("json_fields") == _FLAT_TIRE_ENTRY["json_fields"], \
        "json_fields was not SET when missing from the live row (R2 survives)"
    assert after.get("applicableModels") == ["MERIDIAN-AZIMUTH", "MERIDIAN-TRAILWIND"], \
        "applicableModels was clobbered"


# ── W4: dry-run read failure → rc 3, label 'read failed' ─────────────────────

def test_dry_run_read_error_exits_3_and_labels_read_failed(table, capsys):
    """W4/R7: dry run with get_item raising ClientError → rc 3, stderr names row, label 'read failed'."""
    class _FailsRead(_Wrap):
        def get_item(self, **kw):
            if kw["Key"]["event_id"] == _FLAT_TIRE_ID:
                raise ClientError(
                    {"Error": {"Code": "AccessDeniedException", "Message": "denied"}},
                    "GetItem",
                )
            return self._t.get_item(**kw)

    rc = seed.seed(stage=STAGE, region=REGION, dry_run=True,
                   event_ids=[_FLAT_TIRE_ID], _table=_FailsRead(table))
    assert rc == 3, f"expected rc 3 on read error, got {rc}"
    err = capsys.readouterr().err
    assert _FLAT_TIRE_ID in err, f"stderr did not name the row: {err!r}"
    assert "read failed" in err, f"error label should be 'read failed', got: {err!r}"


# ── S1: readonly_guard prevents dry-run writes, apply still works ──────────────

def test_dry_run_via_main_guard_refuses_update_item(table, monkeypatch):
    """S1: main() dry run installs the guard; a write attempt is refused (rc 3)."""
    table.put_item(Item={**_FLAT_TIRE_ENTRY, "threshold_value": Decimal("99")})

    class _FakeResource:
        def Table(self, name):
            return _Wrap(table)

    class _FakeSession:
        def resource(self, service, **_kw):
            return _FakeResource()

    monkeypatch.setattr(seed.boto3, "Session", lambda *a, **kw: _FakeSession())

    # Patch _seed_row to bypass the dry_run guard and force a write.
    # The readonly_guard (installed by main() before seed()) must block it.
    orig_seed_row = seed._seed_row

    def _force_write(t, entry, dry_run):
        action, drifted, live_only, live_before = orig_seed_row(t, entry, True)
        if drifted:
            seed._do_update(t, entry["event_id"], entry, drifted)  # guard blocks this
        return action, drifted, live_only, live_before

    monkeypatch.setattr(seed, "_seed_row", _force_write)

    # ReadOnlyViolation(RuntimeError) is caught by seed()'s loop → rc 3.
    rc = seed.main(["--stage", STAGE, "--region", REGION, "--dry-run",
                    "--event-id", _FLAT_TIRE_ID])
    assert rc == 3, f"expected rc 3 when guard blocks write in dry-run, got {rc}"


def test_apply_works_after_dry_run_test(table, monkeypatch):
    """S1: after a dry-run test (guard uninstalled by fixture), --apply still writes."""
    table.put_item(Item={**_FLAT_TIRE_ENTRY, "threshold_value": Decimal("99")})
    updates = []

    class _CountingWrap(_Wrap):
        def update_item(self, **kw):
            updates.append(kw)
            return super().update_item(**kw)

    class _FakeResource:
        def Table(self, name):
            return _CountingWrap(table)

    class _FakeSession:
        def resource(self, service, **_kw):
            return _FakeResource()

    monkeypatch.setattr(seed.boto3, "Session", lambda *a, **kw: _FakeSession())

    rc = seed.main(["--stage", STAGE, "--region", REGION, "--apply",
                    "--event-id", _FLAT_TIRE_ID])
    assert rc == 0
    assert len(updates) == 1, f"expected 1 update after guard uninstalled, got {len(updates)}"


# ── S2: BotoCoreError handled per row, no traceback ──────────────────────────

def test_botocore_error_from_get_item_exits_3_no_traceback(table, capsys):
    """S2: BotoCoreError from get_item is caught per row, run exits 3, no traceback."""
    from botocore.exceptions import EndpointConnectionError

    class _RaisesOnRead(_Wrap):
        def get_item(self, **kw):
            if kw["Key"]["event_id"] == _FLAT_TIRE_ID:
                raise EndpointConnectionError(endpoint_url="http://127.0.0.1:1")
            return self._t.get_item(**kw)

    rc = seed.seed(stage=STAGE, region=REGION, dry_run=True,
                   event_ids=[_FLAT_TIRE_ID], _table=_RaisesOnRead(table))
    assert rc == 3, f"expected rc 3 for BotoCoreError, got {rc}"
    err = capsys.readouterr().err
    assert _FLAT_TIRE_ID in err, f"stderr did not name the row: {err!r}"
    assert "read failed" in err, f"a get_item error must be labelled 'read failed': {err!r}"
    assert "Traceback" not in err, "BotoCoreError leaked as traceback"


def test_botocore_error_from_readback_get_item_exits_3(table, capsys):
    """S2: BotoCoreError from the apply read-back get_item is caught, run exits 3."""
    from botocore.exceptions import EndpointConnectionError

    table.put_item(Item={**_FLAT_TIRE_ENTRY, "threshold_value": Decimal("99")})

    class _FailsReadBack(_Wrap):
        _update_done = False

        def update_item(self, **kw):
            self._update_done = True
            return super().update_item(**kw)

        def get_item(self, **kw):
            if self._update_done and kw["Key"]["event_id"] == _FLAT_TIRE_ID:
                raise EndpointConnectionError(endpoint_url="http://127.0.0.1:1")
            return self._t.get_item(**kw)

    rc = seed.seed(stage=STAGE, region=REGION, dry_run=False,
                   event_ids=[_FLAT_TIRE_ID], _table=_FailsReadBack(table))
    assert rc == 3, f"expected rc 3 when read-back get_item raises BotoCoreError, got {rc}"
    err = capsys.readouterr().err
    assert "Traceback" not in err, "BotoCoreError leaked as traceback"
