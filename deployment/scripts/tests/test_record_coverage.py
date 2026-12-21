# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for ``deployment/scripts/_lib/record_coverage.py`` (task 3.1).

ADP spec ``2026-10-04-cms-adp-convergence-stage2`` § D4. Covers I4 (no
overlapping intervals of a shared kind), UTC-day alignment, the item shape
ADP's transformer whitelists, and the byte pin of ``KINDS_BY_SOURCE`` against
ADP's copy.

DynamoDB calls run against moto's in-process DynamoDB, so the condition
expressions are evaluated rather than stubbed.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import importlib.util
import json
import os
from pathlib import Path

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

_REPO_ROOT = Path(__file__).resolve().parents[3]
_MODULE_PATH = _REPO_ROOT / "deployment" / "scripts" / "_lib" / "record_coverage.py"


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


rc = _load(_MODULE_PATH, "cms_record_coverage_under_test")

_UTC = dt.timezone.utc
_NOW = dt.datetime(2026, 10, 8, 15, 30, tzinfo=_UTC)
_TABLE = "cms-test-storage-record-coverage"


@pytest.fixture()
def table(monkeypatch):
    for k in list(os.environ):
        if k.startswith("AWS_"):
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-west-2")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name="us-west-2")
        t = ddb.create_table(
            TableName=_TABLE,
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
        yield t


def _all(table) -> list[dict]:
    return sorted(table.scan()["Items"], key=lambda i: (i["vehicleId"], i["coverageKey"]))


def _put(table, source, start, until=None, vid="VEH-1"):
    return rc.put_interval(
        table, vehicle_id=vid, source=source, from_date=start, until_date=until,
        writer="test-writer", writer_version="1", now=_NOW,
    )


# ── Constant ──────────────────────────────────────────────────────────────


def test_kinds_by_source_is_exactly_the_d4_table():
    assert rc.KINDS_BY_SOURCE == {
        "agent": frozenset({"faults"}),
        "backfill": frozenset({"driving"}),
        "live": frozenset({"driving", "charging", "faults"}),
    }


#: sha256 of the bytes from "# BEGIN KINDS_BY_SOURCE" through "# END KINDS_BY_SOURCE\n".
#: The same digest is pinned in ADP platform-foundation/source/lib/tests/
#: test_record_coverage_parity.py.
_BLOCK_SHA256 = "64366f20fe8bb32273869b8d76cf8045795d796931359c2d54865ada13fbdc63"
#: Canonical JSON digest, the F1.2 / F1.7 pin.
_CANONICAL_SHA256 = "a8bcd9dfa0defdcbc20b05e528575c524f285730d66455d6c0a5863aba52641f"


def _block(path: Path) -> bytes:
    raw = path.read_bytes()
    start = raw.index(b"# BEGIN KINDS_BY_SOURCE")
    end_marker = b"# END KINDS_BY_SOURCE\n"
    end = raw.index(end_marker) + len(end_marker)
    return raw[start:end]


def _canonical(kinds) -> str:
    return json.dumps({k: sorted(v) for k, v in sorted(kinds.items())}, separators=(",", ":"))


def test_constant_block_is_byte_pinned():
    assert hashlib.sha256(_block(_MODULE_PATH)).hexdigest() == _BLOCK_SHA256
    assert hashlib.sha256(_canonical(rc.KINDS_BY_SOURCE).encode()).hexdigest() == _CANONICAL_SHA256


def _adp_copy() -> Path:
    root = Path(os.environ.get("ADP_REPO_ROOT", _REPO_ROOT.parent / "automotive-data-platform-on-aws"))
    return root / "platform-foundation" / "source" / "lib" / "record_coverage.py"


def test_constant_block_equals_the_adp_copy():
    """Both copies are byte-identical. Skipped only when ADP's copy is not on disk
    (the public mirror, or before ADP's side has landed); the pin above always runs.
    Point ``ADP_REPO_ROOT`` at an ADP worktree to check a branch."""
    adp = _adp_copy()
    if not adp.exists():
        pytest.skip(f"ADP copy not found at {adp}")
    assert _block(adp) == _block(_MODULE_PATH)
    adp_mod = _load(adp, "adp_record_coverage_sibling")
    assert _canonical(adp_mod.KINDS_BY_SOURCE) == _canonical(rc.KINDS_BY_SOURCE)


# ── UTC days ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "value, expected",
    [
        (dt.date(2026, 10, 9), dt.date(2026, 10, 9)),
        ("2026-10-09", dt.date(2026, 10, 9)),
        (dt.datetime(2026, 10, 9, 0, 0, tzinfo=_UTC), dt.date(2026, 10, 9)),
        # Mid-day change takes effect the next UTC day (D4).
        (dt.datetime(2026, 10, 9, 14, 0, tzinfo=_UTC), dt.date(2026, 10, 10)),
        # 00:00 at +02:00 is 22:00 UTC the day before, so the next UTC day is the 9th.
        (dt.datetime(2026, 10, 9, 0, 0, tzinfo=dt.timezone(dt.timedelta(hours=2))), dt.date(2026, 10, 9)),
    ],
)
def test_align_utc_day(value, expected):
    assert rc.align_utc_day(value) == expected


@pytest.mark.parametrize("value", [dt.datetime(2026, 10, 9, 0, 0), "2026-10-9", "10/09/2026", 20261009, None])
def test_align_utc_day_refuses_naive_and_malformed(value):
    with pytest.raises(ValueError):
        rc.align_utc_day(value)


def test_put_aligns_both_bounds(table):
    item = rc.put_interval(
        table, vehicle_id="VEH-1", source="live",
        from_date=dt.datetime(2026, 10, 9, 6, 0, tzinfo=_UTC),
        until_date=dt.datetime(2026, 10, 20, 18, 0, tzinfo=_UTC),
        writer="roster", writer_version="1", now=_NOW,
    )
    assert item == {
        "vehicleId": "VEH-1",
        "coverageKey": "live#2026-10-10",
        "fromDate": "2026-10-10",
        "untilDate": "2026-10-21",
        "writer": "roster",
        "writerVersion": "1",
        "updatedAt": "2026-10-08T15:30:00Z",
    }
    assert _all(table) == [item]


# ── Item shape ────────────────────────────────────────────────────────────


def test_open_interval_item_has_no_until_date(table):
    item = _put(table, "backfill", "2026-07-10")
    assert item == {
        "vehicleId": "VEH-1",
        "coverageKey": "backfill#2026-07-10",
        "fromDate": "2026-07-10",
        "writer": "test-writer",
        "writerVersion": "1",
        "updatedAt": "2026-10-08T15:30:00Z",
    }


@pytest.mark.parametrize(
    "kwargs",
    [
        {"source": "generated"},
        {"vehicle_id": ""},
        {"writer": ""},
        {"writer_version": ""},
        {"from_date": "2026-10-10", "until_date": "2026-10-10"},
        {"from_date": "2026-10-10", "until_date": "2026-10-01"},
    ],
)
def test_build_item_refuses_bad_input(kwargs):
    args = dict(vehicle_id="VEH-1", source="live", from_date="2026-10-01", until_date=None,
                writer="w", writer_version="1", now=_NOW)
    args.update(kwargs)
    with pytest.raises(ValueError):
        rc.build_item(**args)


# ── I4: no overlap of a shared kind ───────────────────────────────────────


def test_i4_writer_refuses_overlapping_interval(table):
    """I4 (task 3.1 Verify 3): an overlapping interval is refused and nothing is written."""
    first = _put(table, "live", "2026-10-01", "2026-10-31")
    with pytest.raises(rc.OverlapError, match="overlaps"):
        _put(table, "live", "2026-10-20", "2026-11-15")
    assert _all(table) == [first]


def test_i4_open_backfill_refuses_live_on_the_same_days(table):
    """Backfill and live share `driving`, so a live interval inside an open backfill is refused."""
    backfill = _put(table, "backfill", "2026-07-10")
    with pytest.raises(rc.OverlapError, match="driving"):
        _put(table, "live", "2026-10-09")
    assert _all(table) == [backfill]


def test_i4_adjacent_intervals_are_allowed(table):
    a = _put(table, "backfill", "2026-07-10", "2026-10-09")
    b = _put(table, "live", "2026-10-09", "2026-11-01")
    c = _put(table, "backfill", "2026-11-01")
    assert _all(table) == sorted([a, b, c], key=lambda i: i["coverageKey"])


def test_i4_other_vehicles_do_not_conflict(table):
    a = _put(table, "live", "2026-10-01", vid="VEH-1")
    b = _put(table, "live", "2026-10-01", vid="VEH-2")
    assert _all(table) == [a, b]


def test_i4_close_then_open_live(table):
    """The roster path: close the open backfill at live_from, then open live."""
    _put(table, "backfill", "2026-07-10")
    closed = rc.close_interval(
        table, vehicle_id="VEH-1", source="backfill", from_date="2026-07-10",
        until_date="2026-10-09", writer="roster", writer_version="1", now=_NOW,
    )
    assert closed["untilDate"] == "2026-10-09"
    live = _put(table, "live", "2026-10-09")
    assert [i["coverageKey"] for i in _all(table)] == ["backfill#2026-07-10", "live#2026-10-09"]
    assert live["fromDate"] == "2026-10-09"


def test_close_refuses_an_already_closed_or_missing_interval(table):
    _put(table, "live", "2026-10-01", "2026-10-31")
    for from_date in ("2026-10-01", "2026-09-01"):
        with pytest.raises(ClientError) as exc:
            rc.close_interval(
                table, vehicle_id="VEH-1", source="live", from_date=from_date,
                until_date="2026-10-15", writer="w", writer_version="1", now=_NOW,
            )
        assert exc.value.response["Error"]["Code"] == "ConditionalCheckFailedException"
    assert _all(table)[0]["untilDate"] == "2026-10-31"


class _StaleFirstReadTable:
    """Wraps a table; the writer's first read sees no intervals (a read that
    missed a concurrent write), so only the conditional put can stop it."""

    def __init__(self, inner):
        self._inner = inner
        self._queries = 0

    def query(self, **kwargs):
        self._queries += 1
        if self._queries == 1:
            return {"Items": []}
        return self._inner.query(**kwargs)

    def put_item(self, **kwargs):
        return self._inner.put_item(**kwargs)

    def delete_item(self, **kwargs):
        return self._inner.delete_item(**kwargs)


def test_put_never_overwrites_an_existing_key(table):
    first = _put(table, "live", "2026-10-01", "2026-10-31")
    # Same key; the overlap read is stale, so put_interval's conditional put is
    # what refuses, and the stored interval keeps its untilDate and writer.
    with pytest.raises(ClientError) as exc:
        rc.put_interval(_StaleFirstReadTable(table), vehicle_id="VEH-1", source="live",
                        from_date="2026-10-01", until_date="2026-11-30",
                        writer="other", writer_version="2", now=_NOW)
    assert exc.value.response["Error"]["Code"] == "ConditionalCheckFailedException"
    assert _all(table) == [first]


class _RacingTable:
    """Wraps a table; between this writer's first read and its put, a second
    writer stores an overlapping interval (the race the re-read exists for)."""

    def __init__(self, inner, racing_item):
        self._inner = inner
        self._racing_item = racing_item
        self._queries = 0

    def query(self, **kwargs):
        resp = self._inner.query(**kwargs)
        self._queries += 1
        if self._queries == 1:
            self._inner.put_item(Item=self._racing_item)
        return resp

    def put_item(self, **kwargs):
        return self._inner.put_item(**kwargs)

    def delete_item(self, **kwargs):
        return self._inner.delete_item(**kwargs)


def test_i4_race_leaves_no_double_coverage(table):
    other = rc.build_item(vehicle_id="VEH-1", source="backfill", from_date="2026-07-10",
                          until_date=None, writer="backfill", writer_version="1", now=_NOW)
    racing = _RacingTable(table, other)
    with pytest.raises(rc.OverlapError):
        rc.put_interval(racing, vehicle_id="VEH-1", source="live", from_date="2026-10-09",
                        writer="roster", writer_version="1", now=_NOW)
    assert _all(table) == [other]


class _PagedTable:
    """Returns a vehicle's intervals one item per page."""

    def __init__(self, items):
        self.items = items
        self.calls = []

    def query(self, **kwargs):
        self.calls.append(kwargs)
        start = kwargs.get("ExclusiveStartKey", {}).get("i", 0)
        resp = {"Items": self.items[start:start + 1]}
        if start + 1 < len(self.items):
            resp["LastEvaluatedKey"] = {"i": start + 1}
        return resp


def test_read_intervals_follows_every_page_consistently():
    items = [
        rc.build_item(vehicle_id="VEH-1", source="backfill", from_date="2026-01-01",
                      until_date="2026-02-01", writer="w", writer_version="1", now=_NOW),
        rc.build_item(vehicle_id="VEH-1", source="live", from_date="2026-03-01",
                      until_date=None, writer="w", writer_version="1", now=_NOW),
    ]
    paged = _PagedTable(items)
    assert rc.read_intervals(paged, "VEH-1") == items
    assert len(paged.calls) == 2
    assert all(c["ConsistentRead"] is True for c in paged.calls)
    # An overlap found only on the second page still refuses the write.
    with pytest.raises(rc.OverlapError):
        rc.check_no_overlap("VEH-1", "live", dt.date(2026, 4, 1), None, rc.read_intervals(_PagedTable(items), "VEH-1"))



# ── extend_interval helpers ───────────────────────────────────────────────


def _extend(table, source, from_date, old_until, new_until, vid="VEH-1"):
    return rc.extend_interval(
        table, vehicle_id=vid, source=source, from_date=from_date,
        old_until=old_until, new_until=new_until,
        writer="test-writer", writer_version="1", now=_NOW,
    )


def _shrink(table, source, from_date, old_until, new_until, vid="VEH-1"):
    return rc.shrink_interval(
        table, vehicle_id=vid, source=source, from_date=from_date,
        old_until=old_until, new_until=new_until,
        writer="test-writer", writer_version="1", now=_NOW,
    )


# ── extend_interval ───────────────────────────────────────────────────────


def test_extend_basic(table):
    """A closed interval can be extended to a later untilDate."""
    _put(table, "backfill", "2026-07-10", "2026-10-09")
    result = _extend(table, "backfill", "2026-07-10", "2026-10-09", "2026-10-16")
    assert result["untilDate"] == "2026-10-16"
    assert result["vehicleId"] == "VEH-1"
    assert result["coverageKey"] == "backfill#2026-07-10"

    items = _all(table)
    assert len(items) == 1
    assert items[0]["untilDate"] == "2026-10-16"


def test_extend_updates_writer_metadata(table):
    """extend_interval updates writer, writerVersion and updatedAt."""
    _put(table, "backfill", "2026-07-10", "2026-10-09")
    result = _extend(table, "backfill", "2026-07-10", "2026-10-09", "2026-10-16")
    assert result["writer"] == "test-writer"
    assert result["writerVersion"] == "1"
    assert result["updatedAt"] == "2026-10-08T15:30:00Z"


def test_extend_requires_new_until_after_old_until(table):
    """new_until must be strictly after old_until; equal or earlier is refused."""
    _put(table, "backfill", "2026-07-10", "2026-10-09")
    with pytest.raises(ValueError, match="strictly after"):
        _extend(table, "backfill", "2026-07-10", "2026-10-09", "2026-10-09")
    with pytest.raises(ValueError, match="strictly after"):
        _extend(table, "backfill", "2026-07-10", "2026-10-09", "2026-10-01")


def test_extend_pre_check_refuses_overlap(table):
    """Pre-check I4: an extension that would overlap another interval is refused."""
    _put(table, "backfill", "2026-07-10", "2026-10-09")
    _put(table, "live", "2026-10-09", "2026-10-20")  # shares 'driving' kind

    with pytest.raises(rc.OverlapError, match="overlaps"):
        _extend(table, "backfill", "2026-07-10", "2026-10-09", "2026-10-16")

    # backfill interval must be unchanged
    items = rc.read_intervals(table, "VEH-1")
    bf = next(i for i in items if i["coverageKey"].startswith("backfill#"))
    assert bf["untilDate"] == "2026-10-09"


def test_extend_conditional_fails_if_wrong_old_until(table):
    """ConditionalCheckFailed when untilDate != old_until."""
    _put(table, "backfill", "2026-07-10", "2026-10-09")
    from botocore.exceptions import ClientError

    with pytest.raises(ClientError) as exc:
        _extend(table, "backfill", "2026-07-10", "2026-09-01", "2026-10-16")
    assert exc.value.response["Error"]["Code"] == "ConditionalCheckFailedException"

    items = _all(table)
    assert items[0]["untilDate"] == "2026-10-09"  # unchanged


def test_extend_conditional_fails_if_interval_missing(table):
    """ConditionalCheckFailed when the interval does not exist."""
    from botocore.exceptions import ClientError

    with pytest.raises(ClientError) as exc:
        _extend(table, "backfill", "2026-07-10", "2026-10-09", "2026-10-16")
    assert exc.value.response["Error"]["Code"] == "ConditionalCheckFailedException"


class _RacingExtendTable:
    """Injects a conflicting interval after the extend update_item fires.

    This simulates a concurrent writer that lands in the extension range between
    extend_interval's write and its post-check read, triggering the rollback.
    """

    def __init__(self, inner, racing_item):
        self._inner = inner
        self._racing_item = racing_item
        self._update_calls = 0

    def query(self, **kwargs):
        return self._inner.query(**kwargs)

    def update_item(self, **kwargs):
        self._update_calls += 1
        result = self._inner.update_item(**kwargs)
        if self._update_calls == 1:
            # After the extend write: inject the racing interval so the post-check
            # sees an overlap and triggers rollback.
            self._inner.put_item(Item=self._racing_item)
        return result

    def put_item(self, **kwargs):
        return self._inner.put_item(**kwargs)

    def delete_item(self, **kwargs):
        return self._inner.delete_item(**kwargs)


def test_extend_race_rolls_back_and_raises(table):
    """Post-check race: overlap detected after extend, interval restored to old_until."""
    _put(table, "backfill", "2026-07-10", "2026-10-09")

    # A live interval that arrives in [2026-10-09, 2026-10-16) after our write
    racing = rc.build_item(
        vehicle_id="VEH-1", source="live",
        from_date="2026-10-09", until_date="2026-10-16",
        writer="racer", writer_version="1", now=_NOW,
    )
    racing_table = _RacingExtendTable(table, racing)

    with pytest.raises(rc.OverlapError):
        rc.extend_interval(
            racing_table,
            vehicle_id="VEH-1", source="backfill",
            from_date="2026-07-10",
            old_until="2026-10-09",
            new_until="2026-10-16",
            writer="test-writer", writer_version="1", now=_NOW,
        )

    # The backfill interval must be restored to old_until
    items = rc.read_intervals(table, "VEH-1")
    bf = next(i for i in items if i["coverageKey"].startswith("backfill#"))
    assert bf["untilDate"] == "2026-10-09", (
        f"Expected rollback to 2026-10-09, got {bf['untilDate']!r}"
    )


def test_extend_other_vehicles_do_not_conflict(table):
    """extend_interval on VEH-2 does not interact with VEH-1's intervals."""
    _put(table, "backfill", "2026-07-10", "2026-10-09", vid="VEH-1")
    _put(table, "backfill", "2026-07-10", "2026-10-09", vid="VEH-2")
    # Put a live interval on VEH-1 that would block extension — but VEH-2 is isolated
    _put(table, "live", "2026-10-09", "2026-10-20", vid="VEH-1")

    result = _extend(table, "backfill", "2026-07-10", "2026-10-09", "2026-10-16", vid="VEH-2")
    assert result["untilDate"] == "2026-10-16"


# ── shrink_interval ───────────────────────────────────────────────────────


def test_shrink_basic(table):
    """A closed interval can be shrunk to an earlier untilDate."""
    _put(table, "backfill", "2026-07-10", "2026-10-16")
    result = _shrink(table, "backfill", "2026-07-10", "2026-10-16", "2026-10-09")
    assert result["untilDate"] == "2026-10-09"

    items = _all(table)
    assert items[0]["untilDate"] == "2026-10-09"


def test_shrink_updates_writer_metadata(table):
    """shrink_interval updates writer, writerVersion and updatedAt."""
    _put(table, "backfill", "2026-07-10", "2026-10-16")
    result = _shrink(table, "backfill", "2026-07-10", "2026-10-16", "2026-10-09")
    assert result["writer"] == "test-writer"
    assert result["updatedAt"] == "2026-10-08T15:30:00Z"


def test_shrink_requires_new_until_before_old_until(table):
    """new_until must be strictly before old_until; equal or later is refused."""
    _put(table, "backfill", "2026-07-10", "2026-10-16")
    with pytest.raises(ValueError, match="strictly before"):
        _shrink(table, "backfill", "2026-07-10", "2026-10-16", "2026-10-16")
    with pytest.raises(ValueError, match="strictly before"):
        _shrink(table, "backfill", "2026-07-10", "2026-10-16", "2026-10-20")


def test_shrink_conditional_fails_if_wrong_old_until(table):
    """ConditionalCheckFailed when untilDate != old_until."""
    _put(table, "backfill", "2026-07-10", "2026-10-16")
    from botocore.exceptions import ClientError

    with pytest.raises(ClientError) as exc:
        _shrink(table, "backfill", "2026-07-10", "2026-10-09", "2026-09-01")
    assert exc.value.response["Error"]["Code"] == "ConditionalCheckFailedException"

    items = _all(table)
    assert items[0]["untilDate"] == "2026-10-16"  # unchanged


def test_shrink_conditional_fails_if_interval_missing(table):
    """ConditionalCheckFailed when the interval does not exist."""
    from botocore.exceptions import ClientError

    with pytest.raises(ClientError) as exc:
        _shrink(table, "backfill", "2026-07-10", "2026-10-16", "2026-10-09")
    assert exc.value.response["Error"]["Code"] == "ConditionalCheckFailedException"


def test_extend_then_shrink_roundtrip(table):
    """Extend to new_until then shrink back to old_until — a clean rollback."""
    _put(table, "backfill", "2026-07-10", "2026-10-09")
    _extend(table, "backfill", "2026-07-10", "2026-10-09", "2026-10-16")

    items = _all(table)
    assert items[0]["untilDate"] == "2026-10-16"

    _shrink(table, "backfill", "2026-07-10", "2026-10-16", "2026-10-09")

    items = _all(table)
    assert items[0]["untilDate"] == "2026-10-09"
