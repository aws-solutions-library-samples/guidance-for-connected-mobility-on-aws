# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Red tests for vehicle_identity_scan.py (T1.5).

This module does not exist yet; every test here fails until T2.2 implements it.

Interface assumed in vehicle_identity_scan
==========================================

Pure functions
--------------
walk_item(item: dict) -> list[tuple[str, str]]
    Recursively walk a DynamoDB low-level typed item ({attr: {type: val}, ...}).
    Returns [(attr_path, string_value)] for every string leaf in the item.
    Path through a map uses dot notation; list elements append '[]'.
    Example:
        walk_item({'vehicleId': {'S': 'VEH-A'}, 'meta': {'M': {'vin': {'S': 'VIN1'}}}})
        => [('vehicleId', 'VEH-A'), ('meta.vin', 'VIN1')]

is_whole_token(text: str, token: str) -> bool
    True iff `token` appears in `text` bounded by a non-[A-Z0-9] character on
    each side (or a string boundary), matching the valuegrep.py TOK regex logic.
    'VEH-MRDN-0001' matches 'VEH-MRDN-0001' but NOT 'VEH-MRDN-0011'.
    A VIN that starts a longer alphanumeric run does NOT match.

is_embedded(text: str, token: str) -> bool
    True iff `token` is a whole-token match in `text` AND text != token.
    An id in a compound alertId like 'MRDN0000000000015|ts|P0171|MEDIUM' is
    embedded; the path is flagged as '~' in the prototype (sub != '').

OPAQUE_HISTORY_ATTRS: frozenset[str]
    The D2 "left as opaque history" attribute set:
        {'tripId', 'eventId', 'alertId', 'planId', 'certSecretArn',
         'simulations.config', 'campaignId'}
    Occurrences inside these paths are skipped by --expect-gone.

Entry point
-----------
main(argv: list[str], *, _client_factory=_make_client) -> int
    CLI; returns exit code 0 (ok) or 1 (invariant/expect-gone violated).

    --stage STAGE       Stage prefix: tables are cms-STAGE-*, vsa-STAGE-*,
                        dms-STAGE-* (discovered via list_tables or known set).
    --ids FILE          JSON file {old_vehicleId: vin} listing the divergent cars.
                        Required for --expect-gone and --counts.
    --invariant         Scan cms-STAGE-storage-vehicles; exit 1 if any row has
                        vehicleId != vin.
    --expect-gone FILE  Same as --ids FILE followed by the check: exit 1 if any old
                        id (whole-token or embedded) appears outside OPAQUE_HISTORY_ATTRS
                        in any scanned table.
    --counts FILE       Write per-car per-table row-count JSON to FILE; exit 0.

    The _client_factory kwarg returns a boto3 DynamoDB low-level client for a
    given (region, stage) pair.  Patchable for tests; the default builds a real
    client with adaptive retries and 32 parallel segments.

    Guarantee: _make_client returns only a read-capable client; the module
    never calls put_item, delete_item, update_item, batch_write_item, or
    transact_write_items on any client it builds.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from typing import Iterator

import pytest

_HERE = os.path.abspath(os.path.dirname(__file__))
_SCRIPTS = os.path.abspath(os.path.join(_HERE, ".."))
for _p in (_SCRIPTS, _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import vehicle_identity_scan as vis  # noqa: E402  — fails until T2.2


# ---------------------------------------------------------------------------
# Fake DynamoDB client
# ---------------------------------------------------------------------------

class _FakePaginator:
    """Paginator that returns a single page of pre-loaded items."""

    def __init__(self, items: list[dict]):
        self._items = items

    def paginate(self, **kw) -> Iterator[dict]:
        # Ignore Segment/TotalSegments/ProjectionExpression for unit tests.
        yield {"Items": self._items, "Count": len(self._items)}


class _FakeClient:
    """Minimal DynamoDB low-level client fake for vehicle_identity_scan tests.

    Constructed with a {table_name: [ddb_typed_items]} dict.
    All write methods raise immediately — any call to them is a test failure.
    """

    def __init__(self, table_items: dict[str, list[dict]]):
        self._tables: dict[str, list[dict]] = table_items
        self.calls: list[tuple[str, dict]] = []

    # ── reads ────────────────────────────────────────────────────────────
    def list_tables(self, **kw) -> dict:
        self.calls.append(("list_tables", kw))
        names = list(self._tables.keys())
        return {"TableNames": names}

    def describe_table(self, **kw) -> dict:
        self.calls.append(("describe_table", kw))
        name = kw.get("TableName", "")
        if name not in self._tables:
            from botocore.exceptions import ClientError
            raise ClientError(
                {"Error": {"Code": "ResourceNotFoundException", "Message": name}},
                "DescribeTable",
            )
        return {"Table": {"TableName": name, "TableStatus": "ACTIVE"}}

    def get_paginator(self, op: str):
        self.calls.append(("get_paginator", {"op": op}))
        return _TableRouter(self._tables, op, self.calls)

    # ── scan (parallel segments) ──────────────────────────────────────────
    def scan(self, **kw) -> dict:
        """Distribute items round-robin across segments; single-page response."""
        self.calls.append(("scan", kw))
        table = kw.get("TableName", "")
        total = kw.get("TotalSegments", 1)
        seg = kw.get("Segment", 0)
        items = self._tables.get(table, [])
        seg_items = [item for i, item in enumerate(items) if i % total == seg]
        return {"Items": seg_items, "Count": len(seg_items)}

    # ── writes — always fail ─────────────────────────────────────────────
    def put_item(self, **kw):
        raise AssertionError(f"put_item called by scanner: {kw}")

    def delete_item(self, **kw):
        raise AssertionError(f"delete_item called by scanner: {kw}")

    def update_item(self, **kw):
        raise AssertionError(f"update_item called by scanner: {kw}")

    def batch_write_item(self, **kw):
        raise AssertionError(f"batch_write_item called by scanner: {kw}")

    def transact_write_items(self, **kw):
        raise AssertionError(f"transact_write_items called by scanner: {kw}")

    # ── helpers ──────────────────────────────────────────────────────────
    def write_call_names(self) -> list[str]:
        _WRITES = {"put_item", "delete_item", "update_item",
                   "batch_write_item", "transact_write_items"}
        return [op for op, _ in self.calls if op in _WRITES]


class _TableRouter:
    """Paginator factory that dispatches by TableName."""

    def __init__(self, tables: dict, op: str, calls: list):
        self._tables = tables
        self._op = op
        self._calls = calls

    def paginate(self, **kw) -> Iterator[dict]:
        self._calls.append((self._op, kw))
        items = self._tables.get(kw.get("TableName", ""), [])
        yield {"Items": items, "Count": len(items)}


def _factory(table_items: dict[str, list[dict]]):
    """Return a _client_factory kwarg that always returns the given fake."""
    client = _FakeClient(table_items)

    def factory(region: str, stage: str | None = None):  # noqa: ARG001
        return client

    factory._client = client  # expose for assertions
    return factory


# ---------------------------------------------------------------------------
# Module-level autouse fixture: reset process guard between tests (Item 6)
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _reset_process_guard():
    """Ensure the process guard is uninstalled before and after every test.

    Without this, TestClientReadOnlyGuard's (finally: pass) left the guard
    installed for all subsequent tests in the same session.
    """
    import boto3
    import readonly_guard

    def _cleanup():
        readonly_guard._uninstall_process_guard_for_tests()
        if boto3.DEFAULT_SESSION is not None:
            try:
                boto3.DEFAULT_SESSION.events.unregister(
                    "before-call.*.*", unique_id="readonly-guard"
                )
            except Exception:
                pass

    _cleanup()   # before test
    yield
    _cleanup()   # after test


# ---------------------------------------------------------------------------
# DynamoDB item helpers
# ---------------------------------------------------------------------------

def _s(v: str) -> dict:
    return {"S": v}


def _n(v: str) -> dict:
    return {"N": v}


def _m(**kw) -> dict:
    """Build a DynamoDB Map value from kwargs."""
    return {"M": {k: v for k, v in kw.items()}}


def _l(*items) -> dict:
    """Build a DynamoDB List value."""
    return {"L": list(items)}


def _vehicle(vehicle_id: str, vin: str, **extra) -> dict:
    row = {"vehicleId": _s(vehicle_id), "vin": _s(vin)}
    row.update(extra)
    return row


def _ids_file(mapping: dict[str, str]) -> str:
    """Write {old_id: new_id} to a temp file; return its path."""
    fd, path = tempfile.mkstemp(suffix=".json")
    with os.fdopen(fd, "w") as f:
        json.dump(mapping, f)
    return path


def _json_file(content: Any) -> str:
    """Write any JSON-serialisable value to a temp file; return its path."""
    fd, path = tempfile.mkstemp(suffix=".json")
    with os.fdopen(fd, "w") as f:
        json.dump(content, f)
    return path


# ---------------------------------------------------------------------------
# Test 1: walk_item — pure function
# ---------------------------------------------------------------------------

class TestWalkItem:
    """SC1 — walk_item extracts (path, string) pairs from DDB-typed items."""

    def test_flat_string_attribute(self):
        """A top-level S attribute yields (attr_name, value)."""
        result = dict(vis.walk_item({"vehicleId": _s("VEH-A"), "vin": _s("VIN1")}))
        assert result["vehicleId"] == "VEH-A"
        assert result["vin"] == "VIN1"

    def test_nested_map_uses_dot_path(self):
        """A string nested one level deep in a map yields 'parent.child'."""
        item = {"meta": _m(vin=_s("VIN2"))}
        pairs = dict(vis.walk_item(item))
        assert pairs.get("meta.vin") == "VIN2"

    def test_list_elements_use_bracket_path(self):
        """String elements inside a list yield 'attr[]'."""
        item = {"tags": _l(_s("tag-a"), _s("tag-b"))}
        paths = [p for p, _ in vis.walk_item(item)]
        assert all(p == "tags[]" for p in paths)

    def test_numeric_attribute_not_yielded(self):
        """N-typed attributes are not yielded (scanner only matches strings)."""
        item = {"vehicleId": _s("VEH-A"), "ts": _n("1234567890")}
        paths = [p for p, _ in vis.walk_item(item)]
        assert "ts" not in paths
        assert "vehicleId" in paths


# ---------------------------------------------------------------------------
# Test 2: Whole-token matching — pure functions
# ---------------------------------------------------------------------------

class TestWholeTokenMatch:
    """SC2 — is_whole_token and is_embedded boundary semantics."""

    def test_exact_match_is_whole_token(self):
        """A token that is the entire string value is a whole-token match."""
        assert vis.is_whole_token("VEH-MRDN-0001", "VEH-MRDN-0001")

    def test_different_trailing_digit_is_not_a_match(self):
        """VEH-MRDN-0001 must NOT match VEH-MRDN-0011 (different token)."""
        assert not vis.is_whole_token("VEH-MRDN-0011", "VEH-MRDN-0001")

    def test_token_not_present_is_not_a_match(self):
        """A string with no occurrence of the token returns False."""
        assert not vis.is_whole_token("some-other-value", "VEH-MRDN-0001")

    def test_token_separated_by_pipe_is_whole_token(self):
        """A token separated from surrounding chars by '|' is a whole-token match.

        'VEH-MRDN-0001|ts|P0171|MEDIUM' — the id is present as a whole token.
        """
        assert vis.is_whole_token("VEH-MRDN-0001|ts|P0171|MEDIUM", "VEH-MRDN-0001")

    def test_vin_adjacent_to_alphanumeric_is_not_whole_token(self):
        """A VIN that is a prefix of a longer alphanumeric run does NOT match.

        This guards against 'MRDN0000000000015X' falsely matching 'MRDN0000000000015'.
        """
        vin = "MRDN0000000000015"
        assert not vis.is_whole_token(f"{vin}EXTRA", vin)

    def test_is_embedded_compound_alertid(self):
        """An id that is a whole-token inside a longer string is 'embedded'.

        'MRDN0000000000015|1792426127177|P0171|MEDIUM' — the VIN is embedded.
        The test guards that is_embedded returns True and is_whole_token also
        returns True (embedded → also a whole-token hit).
        """
        compound = "MRDN0000000000015|1792426127177|P0171|MEDIUM"
        vin = "MRDN0000000000015"
        assert vis.is_embedded(compound, vin)
        assert vis.is_whole_token(compound, vin)

    def test_is_not_embedded_when_value_equals_token(self):
        """When the entire string IS the token, is_embedded is False (not a compound)."""
        token = "VEH-MRDN-0001"
        assert not vis.is_embedded(token, token)

    def test_old_id_not_matching_new_id(self):
        """Old vehicleId 'VEH-MRDN-0001' must not match new VIN 'MRDN0000001000001'."""
        assert not vis.is_whole_token("MRDN0000001000001", "VEH-MRDN-0001")


# ---------------------------------------------------------------------------
# Test 3: OPAQUE_HISTORY_ATTRS constant
# ---------------------------------------------------------------------------

class TestOpaqueHistoryAttrs:
    """SC3 — OPAQUE_HISTORY_ATTRS exactly matches spec § D2, as (table_suffix, attr_path) pairs."""

    EXPECTED = frozenset({
        ("", "tripId"),
        ("", "eventId"),
        ("", "alertId"),
        ("", "planId"),
        ("", "certSecretArn"),
        ("simulations", "config"),             # config attr in any table whose name ends "simulations"
        ("", "campaignId"),
        # Fix 12: four surfaces outside D2 decided opaque by user (2026-10-29)
        ("iot-iot-topics", "topic_name"),
        ("iot-iot-subscriptions", "topic_filter"),
        ("simulations", "planItem"),
        ("telematics-events", "alert_id"),
        # Two simulations run-record attrs decided opaque by the user (2026-11-04, PO prompt 253)
        ("simulations", "vehicleIdForTrips"),
        ("simulations", "simulationId"),
        # The CS feed cache's JSON payload (user, 2026-11-04, PO prompt 266)
        ("storage-cs-feed-cache", "payload"),
    })

    def test_opaque_attrs_match_spec_d2(self):
        """OPAQUE_HISTORY_ATTRS must exactly equal the D2 set of (table_suffix, attr_path) tuples."""
        assert vis.OPAQUE_HISTORY_ATTRS == self.EXPECTED

    def test_trip_id_is_opaque(self):
        assert any(attr == "tripId" for _, attr in vis.OPAQUE_HISTORY_ATTRS)

    def test_vehicle_id_is_not_opaque(self):
        """vehicleId is NOT opaque history — occurrences there are violations."""
        assert not any(attr == "vehicleId" for _, attr in vis.OPAQUE_HISTORY_ATTRS)


# ---------------------------------------------------------------------------
# Test 4: --invariant mode
# ---------------------------------------------------------------------------

STAGE = "staging"
VEH_TABLE = f"cms-{STAGE}-storage-vehicles"


class TestInvariantMode:
    """SC4 — --invariant exits 1 on divergent row, 0 on none."""

    def test_invariant_exits_1_on_one_divergent_row(self):
        """A single vehicles row where vehicleId != vin causes exit code 1."""
        items = [_vehicle("VEH-TEST-001", "MRDN0000001001001")]
        factory = _factory({VEH_TABLE: items})
        rc = vis.main(["--stage", STAGE, "--invariant"],
                      _client_factory=factory)
        assert rc == 1

    def test_invariant_exits_0_when_all_rows_equal(self):
        """All vehicles rows where vehicleId == vin causes exit code 0."""
        vin = "MRDN0000001001001"
        items = [_vehicle(vin, vin)]
        factory = _factory({VEH_TABLE: items})
        rc = vis.main(["--stage", STAGE, "--invariant"],
                      _client_factory=factory)
        assert rc == 0

    def test_invariant_exits_0_on_empty_table(self):
        """An empty vehicles table is trivially invariant-clean."""
        factory = _factory({VEH_TABLE: []})
        rc = vis.main(["--stage", STAGE, "--invariant"],
                      _client_factory=factory)
        assert rc == 0

    def test_invariant_exits_1_even_with_some_equal_rows(self):
        """A mix of equal and divergent rows still exits 1 (any divergent is a failure)."""
        vin_ok = "MRDN0000001002002"
        items = [
            _vehicle(vin_ok, vin_ok),                        # equal — ok
            _vehicle("VEH-TEST-002", "MRDN0000001002003"),   # divergent — violation
        ]
        factory = _factory({VEH_TABLE: items})
        rc = vis.main(["--stage", STAGE, "--invariant"],
                      _client_factory=factory)
        assert rc == 1


# ---------------------------------------------------------------------------
# Test 5: --expect-gone mode
# ---------------------------------------------------------------------------

# Two divergent cars for --expect-gone tests.
OLD_A = "VEH-CS-DEMO-0001"
VIN_A = "MRDN0000001000001"
OLD_B = "VEH-CS-DEMO-0002"
VIN_B = "MRDN0000001000002"
_IDS = {OLD_A: VIN_A, OLD_B: VIN_B}


class TestExpectGoneMode:
    """SC5 — --expect-gone ignores OPAQUE_HISTORY_ATTRS, exits 1 outside them."""

    def _run(self, table_items: dict[str, list[dict]]) -> int:
        ids_path = _ids_file(_IDS)
        factory = _factory(table_items)
        rc = vis.main(
            ["--stage", STAGE, "--expect-gone", ids_path],
            _client_factory=factory,
        )
        return rc

    def test_old_id_in_trip_id_attr_is_tolerated(self):
        """An old id embedded inside a tripId value is opaque history — exit 0."""
        # tripId = 'VEH-CS-DEMO-0001|2026-10-01T00:00:00Z' embeds the old id.
        trip_table = f"cms-{STAGE}-storage-trips"
        items = [
            {"tripId": _s(f"{OLD_A}|2026-10-01T00:00:00Z"), "vehicleId": _s(VIN_A)},
        ]
        rc = self._run({trip_table: items})
        assert rc == 0, "old id in tripId (opaque history) must be tolerated"

    def test_old_id_in_alert_id_attr_is_tolerated(self):
        """An old id embedded in an alertId compound value is opaque history — exit 0."""
        alert_table = f"cms-{STAGE}-storage-maintenance-alerts"
        items = [
            {"alertId": _s(f"{OLD_B}|1792426127177|P0171|MEDIUM"),
             "vehicleId": _s(VIN_B)},
        ]
        rc = self._run({alert_table: items})
        assert rc == 0, "old id embedded in alertId (opaque history) must be tolerated"

    def test_old_id_in_vehicle_id_attr_is_violation(self):
        """An old id in a vehicleId attribute (not opaque history) causes exit 1."""
        trip_table = f"cms-{STAGE}-storage-trips"
        items = [
            # vehicleId still holds the old id — not yet migrated.
            {"tripId": _s("trip-xyz"), "vehicleId": _s(OLD_A)},
        ]
        rc = self._run({trip_table: items})
        assert rc == 1, "old id in vehicleId (not opaque history) must be a violation"

    def test_old_id_in_top_level_non_opaque_attr_is_violation(self):
        """Any non-opaque attribute holding the old id causes exit 1."""
        veh_table = VEH_TABLE
        # The vehicles row was not yet migrated — vehicleId still the old value.
        items = [_vehicle(OLD_A, VIN_A)]
        rc = self._run({veh_table: items})
        assert rc == 1

    def test_no_old_ids_anywhere_exits_0(self):
        """Clean tables with no old ids at all exit 0."""
        trip_table = f"cms-{STAGE}-storage-trips"
        items = [{"tripId": _s("trip-xyz"), "vehicleId": _s(VIN_A)}]
        rc = self._run({trip_table: items})
        assert rc == 0

    def test_expect_gone_with_empty_tables_exits_0(self):
        """Empty tables are trivially clean — exit 0."""
        rc = self._run({VEH_TABLE: [], f"cms-{STAGE}-storage-trips": []})
        assert rc == 0

    def test_campaign_id_attr_is_tolerated(self):
        """campaignId is in OPAQUE_HISTORY_ATTRS; an old id there is tolerated."""
        campaigns_table = f"cms-{STAGE}-campaigns"
        items = [{"campaignId": _s(f"campaign|{OLD_A}|2026"), "status": _s("active")}]
        rc = self._run({campaigns_table: items})
        assert rc == 0


# ---------------------------------------------------------------------------
# Test 6: --counts mode
# ---------------------------------------------------------------------------

class TestCountsMode:
    """SC6 — --counts writes stable, parseable JSON."""

    def test_counts_writes_valid_json(self):
        """--counts output file contains valid JSON."""
        trip_table = f"cms-{STAGE}-storage-trips"
        items = [
            {"tripId": _s("t1"), "vehicleId": _s(OLD_A)},
            {"tripId": _s("t2"), "vehicleId": _s(OLD_A)},
        ]
        ids_path = _ids_file({OLD_A: VIN_A})
        fd, out_path = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        factory = _factory({trip_table: items, VEH_TABLE: []})
        vis.main(
            ["--stage", STAGE, "--counts", out_path, "--ids", ids_path],
            _client_factory=factory,
        )
        with open(out_path) as f:
            data = json.load(f)
        assert isinstance(data, dict), "counts output must be a JSON object"

    def test_counts_output_is_stable(self):
        """Running --counts twice on the same data produces identical JSON."""
        trip_table = f"cms-{STAGE}-storage-trips"
        items = [{"tripId": _s("t1"), "vehicleId": _s(OLD_A)}]
        ids_path = _ids_file({OLD_A: VIN_A})
        factory1 = _factory({trip_table: items, VEH_TABLE: []})
        factory2 = _factory({trip_table: items, VEH_TABLE: []})
        fd1, path1 = tempfile.mkstemp(suffix=".json")
        fd2, path2 = tempfile.mkstemp(suffix=".json")
        os.close(fd1); os.close(fd2)
        vis.main(["--stage", STAGE, "--counts", path1, "--ids", ids_path],
                 _client_factory=factory1)
        vis.main(["--stage", STAGE, "--counts", path2, "--ids", ids_path],
                 _client_factory=factory2)
        with open(path1) as f1, open(path2) as f2:
            assert f1.read() == f2.read(), "--counts output must be identical across runs"

    def test_counts_records_table_row_counts(self):
        """Counts JSON contains {"old": n, "new": m} per-table per-car (T2.2 shape, architect-authorized)."""
        trip_table = f"cms-{STAGE}-storage-trips"
        items = [
            {"tripId": _s("t1"), "vehicleId": _s(OLD_A)},
            {"tripId": _s("t2"), "vehicleId": _s(OLD_A)},
            {"tripId": _s("t3"), "vehicleId": _s(OLD_B)},
        ]
        ids_path = _ids_file({OLD_A: VIN_A, OLD_B: VIN_B})
        fd, out_path = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        factory = _factory({trip_table: items, VEH_TABLE: []})
        vis.main(
            ["--stage", STAGE, "--counts", out_path, "--ids", ids_path],
            _client_factory=factory,
        )
        with open(out_path) as f:
            data = json.load(f)
        assert isinstance(data, dict)
        # Counts are {"old": n, "new": m} dicts (T2.2 architect-authorized shape).
        assert data.get(trip_table, {}).get(OLD_A, {}).get("old") == 2, (
            f"expected old=2 for {OLD_A} in {trip_table}, got {data}"
        )
        assert data.get(trip_table, {}).get(OLD_B, {}).get("old") == 1, (
            f"expected old=1 for {OLD_B} in {trip_table}, got {data}"
        )


# ---------------------------------------------------------------------------
# Test 7: No write calls
# ---------------------------------------------------------------------------

class TestNoWriteCalls:
    """SC7 — the scanner never calls any DynamoDB write method."""

    def _assert_no_writes(self, factory):
        client = factory._client
        writes = client.write_call_names()
        assert writes == [], (
            f"vehicle_identity_scan called write method(s): {writes}"
        )

    def test_invariant_mode_issues_no_writes(self):
        """--invariant must issue zero DynamoDB write calls."""
        items = [_vehicle("VEH-TEST-001", "MRDN0000001001001")]
        factory = _factory({VEH_TABLE: items})
        vis.main(["--stage", STAGE, "--invariant"], _client_factory=factory)
        self._assert_no_writes(factory)

    def test_expect_gone_mode_issues_no_writes(self):
        """--expect-gone must issue zero DynamoDB write calls."""
        trip_table = f"cms-{STAGE}-storage-trips"
        items = [{"tripId": _s("t1"), "vehicleId": _s(VIN_A)}]
        ids_path = _ids_file({OLD_A: VIN_A})
        factory = _factory({trip_table: items})
        vis.main(
            ["--stage", STAGE, "--expect-gone", ids_path],
            _client_factory=factory,
        )
        self._assert_no_writes(factory)

    def test_counts_mode_issues_no_writes(self):
        """--counts must issue zero DynamoDB write calls."""
        trip_table = f"cms-{STAGE}-storage-trips"
        items = [{"tripId": _s("t1"), "vehicleId": _s(OLD_A)}]
        ids_path = _ids_file({OLD_A: VIN_A})
        fd, out_path = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        factory = _factory({trip_table: items, VEH_TABLE: []})
        vis.main(
            ["--stage", STAGE, "--counts", out_path, "--ids", ids_path],
            _client_factory=factory,
        )
        self._assert_no_writes(factory)


# ---------------------------------------------------------------------------
# Test 8: client guard — write calls refused
# ---------------------------------------------------------------------------

class TestClientReadOnlyGuard:
    """SC8 — _make_client installs the process guard; write calls are refused."""

    def test_write_call_on_scanner_client_is_refused(self):
        """A write call on a real dynamodb client raises ReadOnlyViolation after _make_client.

        Uses a REAL boto3 client (not a mock), with dummy creds and
        AWS_ENDPOINT_URL=http://127.0.0.1:1 so no network call is made —
        the guard intercepts before botocore reaches the wire.
        """
        import readonly_guard

        # Autouse fixture ensures guard is uninstalled before this test.
        assert not readonly_guard.process_guard_installed()

        # Build a real dynamodb client; this also installs the process guard.
        client = vis._make_client("us-east-1")

        # Guard must now be installed.
        assert readonly_guard.process_guard_installed()

        # A write call on the real client must raise ReadOnlyViolation
        # (not a connection error — guard fires before the network).
        with pytest.raises(readonly_guard.ReadOnlyViolation):
            client.put_item(TableName="test", Item={"pk": {"S": "v"}})


# ---------------------------------------------------------------------------
# Test 9: --region flag (Item 1)
# ---------------------------------------------------------------------------

class TestRegionArg:
    """SC9 — --region defaults to us-west-2; flag accepted."""

    def test_default_region_is_us_west_2(self):
        """No --region → factory receives us-west-2, not us-east-1."""
        received: dict = {}

        def factory(region, stage=None):
            received["region"] = region
            return _FakeClient({VEH_TABLE: []})

        vis.main(["--stage", STAGE, "--invariant"], _client_factory=factory)
        assert received.get("region") == "us-west-2", (
            f"expected us-west-2, got {received.get('region')!r}"
        )

    def test_region_flag_overrides_default(self):
        """--region ap-southeast-1 is forwarded to the factory."""
        received: dict = {}

        def factory(region, stage=None):
            received["region"] = region
            return _FakeClient({VEH_TABLE: []})

        vis.main(
            ["--stage", STAGE, "--region", "ap-southeast-1", "--invariant"],
            _client_factory=factory,
        )
        assert received.get("region") == "ap-southeast-1"


# ---------------------------------------------------------------------------
# Test 10: list_tables pagination (Item 2)
# ---------------------------------------------------------------------------

class TestListTablesPagination:
    """SC10 — _list_stage_tables follows LastEvaluatedTableName."""

    def test_second_page_is_fetched(self):
        """If list_tables returns LastEvaluatedTableName, the second page is fetched."""

        class _PaginatedClient:
            def __init__(self):
                self.calls: list = []

            def scan(self, **kw):
                return {"Items": []}

            def list_tables(self, **kw):
                self.calls.append(kw)
                if "ExclusiveStartTableName" not in kw:
                    return {
                        "TableNames": ["cms-staging-storage-vehicles"],
                        "LastEvaluatedTableName": "cms-staging-storage-vehicles",
                    }
                return {"TableNames": ["cms-staging-storage-trips"]}

        client = _PaginatedClient()
        tables = vis._list_stage_tables(client, "staging")
        assert "cms-staging-storage-trips" in tables, (
            "second page not fetched: trips missing from result"
        )
        assert len(client.calls) == 2, (
            f"expected 2 list_tables calls, got {len(client.calls)}"
        )

    def test_all_tables_returned_across_pages(self):
        """All tables from both pages are present in the result."""

        class _TwoPageClient:
            def scan(self, **kw):
                return {"Items": []}

            def list_tables(self, **kw):
                if "ExclusiveStartTableName" not in kw:
                    return {
                        "TableNames": ["cms-staging-storage-vehicles"],
                        "LastEvaluatedTableName": "cms-staging-storage-vehicles",
                    }
                return {"TableNames": ["vsa-staging-findings"]}

        tables = vis._list_stage_tables(_TwoPageClient(), "staging")
        assert "cms-staging-storage-vehicles" in tables
        assert "vsa-staging-findings" in tables


# ---------------------------------------------------------------------------
# Test 11: Parallel segments + projection (Item 3)
# ---------------------------------------------------------------------------

class TestParallelScan:
    """SC11 — _scan_table uses 32 parallel segments; projection for telemetry/trips."""

    def test_all_32_segments_are_issued(self):
        """_scan_table calls client.scan() with Segment 0-31."""
        segments_seen: set[int] = set()

        class _SegClient:
            def scan(self, **kw):
                seg = kw.get("Segment")
                if seg is not None:
                    segments_seen.add(seg)
                return {"Items": [], "Count": 0}

        list(vis._scan_table(_SegClient(), "cms-staging-storage-vehicles"))
        assert segments_seen == set(range(32)), (
            f"missing segments: {set(range(32)) - segments_seen}"
        )

    def test_each_segment_follows_last_evaluated_key(self):
        """Every segment issues a second call when the first returns LastEvaluatedKey."""
        page2_segments: set[int] = set()

        class _PagedClient:
            def scan(self, **kw):
                seg = kw.get("Segment", 0)
                if "ExclusiveStartKey" not in kw:
                    return {
                        "Items": [],
                        "LastEvaluatedKey": {"pk": {"S": f"seg{seg}"}},
                    }
                page2_segments.add(seg)
                return {"Items": [], "Count": 0}

        list(vis._scan_table(_PagedClient(), "cms-staging-storage-vehicles"))
        assert page2_segments == set(range(32)), (
            f"segments that didn't follow pagination: {set(range(32)) - page2_segments}"
        )

    def test_telemetry_scan_passes_projection(self):
        """Scanning a telemetry table includes a ProjectionExpression covering vehicleId and vin."""
        proj_seen: list = []

        class _ProjClient:
            def scan(self, **kw):
                if "ProjectionExpression" in kw:
                    proj_seen.append({
                        "proj": kw["ProjectionExpression"],
                        "names": kw.get("ExpressionAttributeNames", {}),
                    })
                return {"Items": [], "Count": 0}

        list(vis._scan_table(_ProjClient(), "cms-staging-storage-telemetry"))
        assert proj_seen, "telemetry scan must pass a ProjectionExpression"
        # Verify vehicleId and vin appear via ExpressionAttributeNames or inline
        first = proj_seen[0]
        attr_values = set(first["names"].values()) if first["names"] else set()
        proj_tokens = set(first["proj"].replace(" ", "").split(","))
        projected = attr_values | proj_tokens
        assert "vehicleId" in projected, "projection must include vehicleId"
        assert "vin" in projected, "projection must include vin"

    def test_trips_scan_passes_projection(self):
        """Scanning a trips table includes a ProjectionExpression."""
        proj_seen: list = []

        class _ProjClient:
            def scan(self, **kw):
                if "ProjectionExpression" in kw:
                    proj_seen.append(kw["ProjectionExpression"])
                return {"Items": [], "Count": 0}

        list(vis._scan_table(_ProjClient(), "cms-staging-storage-trips"))
        assert proj_seen, "trips scan must pass a ProjectionExpression"

    def test_non_projected_table_has_no_projection(self):
        """A general table (not telemetry/trips) does not pass a ProjectionExpression."""
        proj_seen: list = []

        class _ProjClient:
            def scan(self, **kw):
                if "ProjectionExpression" in kw:
                    proj_seen.append(kw["ProjectionExpression"])
                return {"Items": [], "Count": 0}

        list(vis._scan_table(_ProjClient(), "cms-staging-storage-vehicles"))
        assert not proj_seen, "vehicles scan must NOT pass a ProjectionExpression"


# ---------------------------------------------------------------------------
# Test 12: --counts any-attribute counting (Item 4)
# ---------------------------------------------------------------------------

class TestCountsAnyAttribute:
    """SC12 — --counts counts rows via any non-opaque, non-vin attribute."""

    def _run_counts(self, table_items: dict, ids: dict) -> dict:
        ids_path = _ids_file(ids)
        fd, out_path = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        # always include the vehicles table so the guard passes
        all_tables = {VEH_TABLE: [], **table_items}
        factory = _factory(all_tables)
        vis.main(
            ["--stage", STAGE, "--counts", out_path, "--ids", ids_path],
            _client_factory=factory,
        )
        with open(out_path) as f:
            return json.load(f)

    def test_vin_keyed_row_counts_as_new(self):
        """A row whose vehicleId equals the VIN counts under 'new', not 'old'."""
        trip_table = f"cms-{STAGE}-storage-trips"
        # Row has vehicleId = VIN_A (the NEW id for OLD_A)
        items = [{"tripId": _s("t1"), "vehicleId": _s(VIN_A)}]
        data = self._run_counts({trip_table: items}, {OLD_A: VIN_A})
        entry = data.get(trip_table, {}).get(OLD_A, {})
        assert entry.get("new") == 1, f"VIN row must count as new=1, got {entry}"
        assert entry.get("old", 0) == 0, f"VIN row must not count as old, got {entry}"

    def test_enrollment_sk_is_counted(self):
        """Fleet-enrollment row with SK=<old id> counts under 'old'."""
        enroll_table = f"cms-{STAGE}-storage-fleet-enrollment"
        items = [{"PK": _s("fleet-1"), "SK": _s(OLD_A)}]
        data = self._run_counts({enroll_table: items}, {OLD_A: VIN_A})
        assert data.get(enroll_table, {}).get(OLD_A, {}).get("old") == 1, (
            f"enrollment SK={OLD_A} must count as old=1, got {data}"
        )

    def test_drivers_assigned_vehicle_id_is_counted(self):
        """drivers row with assignedVehicleId=<old id> counts under 'old'."""
        drivers_table = f"cms-{STAGE}-storage-drivers"
        items = [{"PK": _s("user-1"), "assignedVehicleId": _s(OLD_A)}]
        data = self._run_counts({drivers_table: items}, {OLD_A: VIN_A})
        assert data.get(drivers_table, {}).get(OLD_A, {}).get("old") == 1, (
            f"assignedVehicleId={OLD_A} must count as old=1, got {data}"
        )

    def test_vin_attr_not_counted(self):
        """A row whose only match is the 'vin' attribute is NOT counted."""
        trip_table = f"cms-{STAGE}-storage-trips"
        # vehicleId is unrelated; only 'vin' attribute holds the old id
        items = [{"vehicleId": _s("some-unrelated"), "vin": _s(OLD_A)}]
        data = self._run_counts({trip_table: items}, {OLD_A: VIN_A})
        assert OLD_A not in data.get(trip_table, {}), (
            f"vin-attr-only match must not appear in counts, got {data}"
        )

    def test_opaque_attr_not_counted(self):
        """A row whose only match is an opaque attribute (tripId) is NOT counted."""
        trip_table = f"cms-{STAGE}-storage-trips"
        # tripId embeds the old id (opaque history); vehicleId is unrelated
        items = [{"tripId": _s(f"{OLD_A}|2026-10"), "vehicleId": _s("some-unrelated")}]
        data = self._run_counts({trip_table: items}, {OLD_A: VIN_A})
        assert OLD_A not in data.get(trip_table, {}), (
            f"opaque-attr-only match must not appear in counts, got {data}"
        )


# ---------------------------------------------------------------------------
# Test 13: --report and full-scan reports (Item 5)
# ---------------------------------------------------------------------------

class TestReportMode:
    """SC13 — --expect-gone scans all tables; --report writes JSON; embedded ≠ failure."""

    def test_report_flag_accepted(self):
        """--report FILE does not cause an argparse error."""
        ids_path = _ids_file({OLD_A: VIN_A})
        fd, report_path = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        factory = _factory({VEH_TABLE: []})
        # Should not raise SystemExit
        rc = vis.main(
            ["--stage", STAGE, "--expect-gone", ids_path, "--report", report_path],
            _client_factory=factory,
        )
        assert rc == 0  # no hits → exit 0

    def test_expect_gone_full_scan_both_tables_in_report(self):
        """--expect-gone scans all tables; both tables with hits appear in --report."""
        table_a = f"cms-{STAGE}-storage-trips"
        table_b = f"cms-{STAGE}-storage-vehicles"
        items_a = [{"vehicleId": _s(OLD_A)}]
        items_b = [{"vehicleId": _s(OLD_B)}]
        ids_path = _ids_file({OLD_A: VIN_A, OLD_B: VIN_B})
        fd, report_path = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        factory = _factory({table_a: items_a, table_b: items_b})
        rc = vis.main(
            ["--stage", STAGE, "--expect-gone", ids_path, "--report", report_path],
            _client_factory=factory,
        )
        assert rc == 1
        with open(report_path) as f:
            report = json.load(f)
        # Hits from both tables must appear in the report (full scan, not early exit)
        hits = report.get("hits", {})
        assert table_a in hits, f"{table_a} missing from report hits: {report}"
        assert table_b in hits, f"{table_b} missing from report hits: {report}"

    def test_embedded_non_opaque_is_violation(self):
        """An old id embedded (whole-token but not full value) in a non-opaque attr exits 1 (spec § D6)."""
        trip_table = f"cms-{STAGE}-storage-trips"
        # 'VEH-CS-DEMO-0001|ts' — old id is a whole token inside a longer string, non-opaque path
        items = [{"someAttr": _s(f"{OLD_A}|ts")}]
        ids_path = _ids_file({OLD_A: VIN_A})
        factory = _factory({trip_table: items})
        rc = vis.main(
            ["--stage", STAGE, "--expect-gone", ids_path],
            _client_factory=factory,
        )
        assert rc == 1, (
            f"embedded (non-exact) match in non-opaque attr must be a violation (exit 1), got rc={rc}"
        )

    def test_embedded_appears_in_report_embedded_section(self):
        """An embedded (non-exact) match appears in the report 'embedded' section."""
        trip_table = f"cms-{STAGE}-storage-trips"
        items = [{"someAttr": _s(f"{OLD_A}|ts")}]
        ids_path = _ids_file({OLD_A: VIN_A})
        fd, report_path = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        factory = _factory({trip_table: items})
        vis.main(
            ["--stage", STAGE, "--expect-gone", ids_path, "--report", report_path],
            _client_factory=factory,
        )
        with open(report_path) as f:
            report = json.load(f)
        embedded = report.get("embedded", {})
        assert trip_table in embedded, (
            f"embedded match must appear in report embedded section, got {report}"
        )

    def test_exact_match_still_exits_1_after_full_scan(self):
        """An exact whole-token match still causes exit 1 even with full-scan behavior."""
        trip_table = f"cms-{STAGE}-storage-trips"
        items = [{"vehicleId": _s(OLD_A)}]  # Exact match
        ids_path = _ids_file({OLD_A: VIN_A})
        factory = _factory({trip_table: items})
        rc = vis.main(
            ["--stage", STAGE, "--expect-gone", ids_path],
            _client_factory=factory,
        )
        assert rc == 1


# ---------------------------------------------------------------------------
# Test 14: unguarded write reaches Stubber (Item 6 — must be last in module)
# ---------------------------------------------------------------------------

def test_unguarded_default_session_write_reaches_stubber():
    """After autouse fixture cleanup, writes on a Stubber-backed client are not blocked.

    This test MUST remain last in the module so it catches any guard leak from
    earlier tests (the autouse fixture has already cleaned up before this runs).
    """
    import boto3
    from botocore.stub import Stubber
    import readonly_guard

    # Autouse fixture ensures guard is not installed.
    assert not readonly_guard.process_guard_installed()

    client = boto3.client(
        "dynamodb",
        region_name="us-east-1",
        aws_access_key_id="test",
        aws_secret_access_key="test",
    )
    with Stubber(client) as stubber:
        stubber.add_response("put_item", {})
        # Must not raise ReadOnlyViolation — guard is not active.
        client.put_item(TableName="t", Item={"pk": {"S": "v"}})
        stubber.assert_no_pending_responses()


# ---------------------------------------------------------------------------
# Test 15: Item 1 — compiled alternation (is_whole_token not called per-id)
# ---------------------------------------------------------------------------

class TestCompiledAlternation:
    """SC15 — _run_counts and _run_expect_gone use compiled alternation,
    not is_whole_token per-id.  Verified by monkeypatching is_whole_token
    and asserting it is never called during those modes."""

    def test_counts_does_not_call_is_whole_token(self, monkeypatch):
        """_run_counts must not call is_whole_token (uses compiled regex instead)."""
        calls: list = []
        original = vis.is_whole_token
        monkeypatch.setattr(vis, "is_whole_token",
                            lambda *a, **k: calls.append(a) or original(*a, **k))
        trip_table = f"cms-{STAGE}-storage-trips"
        items = [{"tripId": _s("t1"), "vehicleId": _s(OLD_A)} for _ in range(20)]
        ids_path = _ids_file({OLD_A: VIN_A, OLD_B: VIN_B})
        fd, out = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        vis.main(
            ["--stage", STAGE, "--counts", out, "--ids", ids_path],
            _client_factory=_factory({trip_table: items, VEH_TABLE: []}),
        )
        assert calls == [], (
            f"_run_counts called is_whole_token {len(calls)} times; "
            "must use compiled alternation instead"
        )

    def test_expect_gone_does_not_call_is_whole_token(self, monkeypatch):
        """_run_expect_gone must not call is_whole_token (uses compiled regex instead)."""
        calls: list = []
        original = vis.is_whole_token
        monkeypatch.setattr(vis, "is_whole_token",
                            lambda *a, **k: calls.append(a) or original(*a, **k))
        trip_table = f"cms-{STAGE}-storage-trips"
        items = [{"vehicleId": _s(OLD_A)}]
        ids_path = _ids_file({OLD_A: VIN_A})
        vis.main(
            ["--stage", STAGE, "--expect-gone", ids_path],
            _client_factory=_factory({trip_table: items}),
        )
        assert calls == [], (
            f"_run_expect_gone called is_whole_token {len(calls)} times; "
            "must use compiled alternation instead"
        )


# ---------------------------------------------------------------------------
# Test 16: Item 2 — report value format (count + truncated examples, no full value)
# ---------------------------------------------------------------------------

class TestReportValueFormat:
    """SC16 — --report JSON stores counts and truncated tokens, never full values."""

    def _run_report(self, table_items: dict, ids: dict) -> dict:
        ids_path = _ids_file(ids)
        fd, rpath = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        vis.main(
            ["--stage", STAGE, "--expect-gone", ids_path, "--report", rpath],
            _client_factory=_factory(table_items),
        )
        with open(rpath) as f:
            return json.load(f)

    def test_report_has_count_not_raw_list(self):
        """hits[table][path] must be a dict with 'count', not a bare list."""
        trip_table = f"cms-{STAGE}-storage-trips"
        items = [{"vehicleId": _s(OLD_A)}]
        report = self._run_report({trip_table: items}, {OLD_A: VIN_A})
        entry = report.get("hits", {}).get(trip_table, {}).get("vehicleId")
        assert isinstance(entry, dict), (
            f"hits[table][path] must be a dict with 'count', got {type(entry)}: {entry}"
        )
        assert "count" in entry, f"entry missing 'count': {entry}"

    def test_report_caps_examples_at_3(self):
        """At most 3 examples per (table, path) regardless of hit count."""
        trip_table = f"cms-{STAGE}-storage-trips"
        # 10 items all hitting the same path
        items = [{"vehicleId": _s(OLD_A)} for _ in range(10)]
        report = self._run_report({trip_table: items}, {OLD_A: VIN_A})
        entry = report["hits"][trip_table]["vehicleId"]
        assert len(entry.get("examples", [])) <= 3, (
            f"expected <= 3 examples, got {len(entry.get('examples', []))}"
        )

    def test_report_count_reflects_all_hits(self):
        """count reflects total hits, not just the 3 examples."""
        trip_table = f"cms-{STAGE}-storage-trips"
        items = [{"vehicleId": _s(OLD_A)} for _ in range(10)]
        report = self._run_report({trip_table: items}, {OLD_A: VIN_A})
        entry = report["hits"][trip_table]["vehicleId"]
        assert entry["count"] == 10, f"expected count=10, got {entry['count']}"

    def test_report_examples_have_no_value_field(self):
        """Example dicts must not contain a 'value' field (full value is suppressed)."""
        trip_table = f"cms-{STAGE}-storage-trips"
        items = [{"vehicleId": _s(OLD_A)}]
        report = self._run_report({trip_table: items}, {OLD_A: VIN_A})
        examples = report["hits"][trip_table]["vehicleId"]["examples"]
        for ex in examples:
            assert "value" not in ex, f"example must not contain 'value' field: {ex}"

    def test_report_examples_have_vlen(self):
        """Each example contains 'vlen' (the value's length)."""
        trip_table = f"cms-{STAGE}-storage-trips"
        items = [{"vehicleId": _s(OLD_A)}]
        report = self._run_report({trip_table: items}, {OLD_A: VIN_A})
        ex = report["hits"][trip_table]["vehicleId"]["examples"][0]
        assert "vlen" in ex, f"example missing 'vlen': {ex}"
        assert ex["vlen"] == len(OLD_A), (
            f"expected vlen={len(OLD_A)}, got {ex['vlen']}"
        )

    def test_report_veh_token_is_truncated(self):
        """VEH- token is truncated to first-7 + … + last-2 in examples."""
        trip_table = f"cms-{STAGE}-storage-trips"
        items = [{"vehicleId": _s(OLD_A)}]   # OLD_A = 'VEH-CS-DEMO-0001' (len 16)
        report = self._run_report({trip_table: items}, {OLD_A: VIN_A})
        ex = report["hits"][trip_table]["vehicleId"]["examples"][0]
        token_field = ex.get("token", "")
        assert token_field == f"{OLD_A[:7]}…{OLD_A[-2:]}", (
            f"expected '{OLD_A[:7]}…{OLD_A[-2:]}', got '{token_field}'"
        )

    def test_report_vin_token_is_truncated(self):
        """VIN token is truncated to … + last-6 in examples."""
        trip_table = f"cms-{STAGE}-storage-trips"
        # Use VIN_A as the "old id" and VIN_B as the mapped-to VIN (both valid VINs).
        items = [{"vehicleId": _s(VIN_A)}]
        report = self._run_report({trip_table: items}, {VIN_A: VIN_B})
        ex = report["hits"][trip_table]["vehicleId"]["examples"][0]
        token_field = ex.get("token", "")
        assert token_field == f"…{VIN_A[-6:]}", (
            f"expected '…{VIN_A[-6:]}', got '{token_field}'"
        )


# ---------------------------------------------------------------------------
# Test 17: Item 4 — stdout summary per mode
# ---------------------------------------------------------------------------

class TestStdoutSummary:
    """SC17 — each mode prints a human-readable summary to stdout."""

    def test_expect_gone_prints_table_and_path(self, capsys):
        """--expect-gone prints the table name and path of each hit."""
        trip_table = f"cms-{STAGE}-storage-trips"
        items = [{"vehicleId": _s(OLD_A)}]
        ids_path = _ids_file({OLD_A: VIN_A})
        vis.main(
            ["--stage", STAGE, "--expect-gone", ids_path],
            _client_factory=_factory({trip_table: items}),
        )
        out = capsys.readouterr().out
        assert trip_table in out, f"table name missing from stdout:\n{out}"
        assert "vehicleId" in out, f"path 'vehicleId' missing from stdout:\n{out}"

    def test_expect_gone_prints_count(self, capsys):
        """--expect-gone prints the hit count per (table, path)."""
        trip_table = f"cms-{STAGE}-storage-trips"
        items = [{"vehicleId": _s(OLD_A)}, {"vehicleId": _s(OLD_A)}]
        ids_path = _ids_file({OLD_A: VIN_A})
        vis.main(
            ["--stage", STAGE, "--expect-gone", ids_path],
            _client_factory=_factory({trip_table: items}),
        )
        out = capsys.readouterr().out
        assert "2" in out, f"hit count '2' missing from stdout:\n{out}"

    def test_invariant_prints_divergent_count(self, capsys):
        """--invariant prints the divergent row count before exiting 1."""
        items = [
            _vehicle("VEH-A", "MRDN0000001001001"),
            _vehicle("VEH-B", "MRDN0000001001002"),
        ]
        vis.main(
            ["--stage", STAGE, "--invariant"],
            _client_factory=_factory({VEH_TABLE: items}),
        )
        out = capsys.readouterr().out
        assert "2" in out, f"divergent count '2' missing from stdout:\n{out}"

    def test_invariant_clean_prints_ok(self, capsys):
        """--invariant with no divergent rows prints something indicating clean."""
        vin = "MRDN0000001001001"
        vis.main(
            ["--stage", STAGE, "--invariant"],
            _client_factory=_factory({VEH_TABLE: [_vehicle(vin, vin)]}),
        )
        out = capsys.readouterr().out
        assert out.strip(), "stdout must not be empty for --invariant clean run"

    def test_counts_prints_summary(self, capsys):
        """--counts prints per-table per-car summary to stdout."""
        trip_table = f"cms-{STAGE}-storage-trips"
        items = [{"vehicleId": _s(OLD_A)}]
        ids_path = _ids_file({OLD_A: VIN_A})
        fd, out_path = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        vis.main(
            ["--stage", STAGE, "--counts", out_path, "--ids", ids_path],
            _client_factory=_factory({trip_table: items, VEH_TABLE: []}),
        )
        out = capsys.readouterr().out
        assert trip_table in out, f"table name missing from --counts stdout:\n{out}"


# ---------------------------------------------------------------------------
# Test 18: Item 5 — orphan reports in --report JSON
# ---------------------------------------------------------------------------

# An arbitrary VIN-shaped string that belongs to no vehicle in the vehicles table.
_ORPHAN_VIN = "ZZZZ0000000000001"     # 17 chars, [A-HJ-NPR-Z0-9]{17}
_ORPHAN_VEH = "VEH-UNKNOWN-9999"


class TestOrphanReports:
    """SC18 — --report includes 'orphans' section; orphans never affect exit code."""

    def _run_with_report(
        self,
        table_items: dict,
        ids: dict,
        vehicles: list | None = None,
    ) -> tuple[int, dict]:
        ids_path = _ids_file(ids)
        fd, rpath = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        veh_table = f"cms-{STAGE}-storage-vehicles"
        all_tables = dict(table_items)
        if vehicles is not None:
            all_tables[veh_table] = vehicles
        rc = vis.main(
            ["--stage", STAGE, "--expect-gone", ids_path, "--report", rpath],
            _client_factory=_factory(all_tables),
        )
        with open(rpath) as f:
            report = json.load(f)
        return rc, report

    def test_orphan_vin_appears_in_report(self):
        """A VIN-shaped token in a non-vehicles table that isn't a known vehicle is an orphan."""
        trip_table = f"cms-{STAGE}-storage-trips"
        items = [{"vehicleId": _s(VIN_A), "someAttr": _s(_ORPHAN_VIN)}]
        # vehicles table has VIN_A; ORPHAN_VIN is unknown
        veh_items = [_vehicle(VIN_A, VIN_A)]
        rc, report = self._run_with_report(
            {trip_table: items},
            {OLD_A: VIN_A},
            vehicles=veh_items,
        )
        orphans = report.get("orphans", {})
        assert trip_table in orphans, (
            f"orphan VIN-shaped token must appear in orphans section: {report}"
        )

    def test_known_vin_not_in_orphans(self):
        """A VIN that belongs to a known vehicle must NOT appear under orphans."""
        trip_table = f"cms-{STAGE}-storage-trips"
        items = [{"vehicleId": _s(VIN_A)}]
        veh_items = [_vehicle(VIN_A, VIN_A)]
        rc, report = self._run_with_report(
            {trip_table: items},
            {OLD_A: VIN_A},
            vehicles=veh_items,
        )
        orphans = report.get("orphans", {})
        # VIN_A is a known vehicle — must not be flagged as orphan
        for table, paths in orphans.items():
            for path, entry in paths.items():
                for ex in entry.get("examples", []):
                    assert VIN_A[-6:] not in ex.get("token", ""), (
                        f"known VIN must not appear as orphan: {ex}"
                    )

    def test_orphan_veh_id_appears_in_report(self):
        """A VEH- id that isn't a known vehicleId is an orphan."""
        trip_table = f"cms-{STAGE}-storage-trips"
        items = [{"vehicleId": _s(VIN_A), "refId": _s(_ORPHAN_VEH)}]
        veh_items = [_vehicle(VIN_A, VIN_A)]
        rc, report = self._run_with_report(
            {trip_table: items},
            {OLD_A: VIN_A},
            vehicles=veh_items,
        )
        orphans = report.get("orphans", {})
        assert trip_table in orphans, (
            f"orphan VEH- id must appear in orphans section: {report}"
        )

    def test_orphan_does_not_change_exit_code(self):
        """Orphan hits must not change the exit code (information only)."""
        trip_table = f"cms-{STAGE}-storage-trips"
        # Only orphan VIN present — no old_ids → clean run except orphans
        items = [{"vehicleId": _s(VIN_A), "someAttr": _s(_ORPHAN_VIN)}]
        veh_items = [_vehicle(VIN_A, VIN_A)]
        rc, report = self._run_with_report(
            {trip_table: items},
            {OLD_A: VIN_A},
            vehicles=veh_items,
        )
        # No old ids present, so hits is empty → exit 0 even with orphans
        assert rc == 0, (
            f"orphan detection must not affect exit code, got rc={rc}"
        )

    def test_orphan_count_and_examples_shape(self):
        """Orphan entries have count and examples (same shape as hits)."""
        trip_table = f"cms-{STAGE}-storage-trips"
        items = [{"vehicleId": _s(VIN_A), "someAttr": _s(_ORPHAN_VIN)} for _ in range(5)]
        veh_items = [_vehicle(VIN_A, VIN_A)]
        rc, report = self._run_with_report(
            {trip_table: items},
            {OLD_A: VIN_A},
            vehicles=veh_items,
        )
        orphans = report.get("orphans", {})
        found_entry = None
        for paths in orphans.values():
            for path, entry in paths.items():
                found_entry = entry
        assert found_entry is not None, f"orphan entry not found: {report}"
        assert "count" in found_entry, f"orphan entry missing 'count': {found_entry}"
        assert len(found_entry.get("examples", [])) <= 3, (
            f"orphan examples exceed 3: {found_entry}"
        )


# ---------------------------------------------------------------------------
# Test 19: Critical — _load_ids validation (item 1)
# ---------------------------------------------------------------------------

_COHORTS_JSON = {
    "measured_at": "2026-10-28T00:00:00Z",
    "note": "test cohorts",
    "cohorts": {
        "1": [{"old": OLD_A, "new": VIN_A, "fleetId": "fleet-a",
               "certificate": False, "login": False, "liveTier": False}],
        "2": [{"old": OLD_B, "new": VIN_B, "fleetId": "fleet-b",
               "certificate": False, "login": False, "liveTier": False}],
    },
}


class TestLoadIdsValidation:
    """SC19 — _load_ids refuses invalid inputs with exit 2."""

    def _run_expect_gone(self, ids_content: Any, extra_args: list | None = None) -> int:
        ids_path = _json_file(ids_content)
        args = ["--stage", STAGE, "--expect-gone", ids_path] + (extra_args or [])
        return vis.main(args, _client_factory=_factory({VEH_TABLE: []}))

    # --- empty dict ---
    def test_empty_dict_exits_2(self):
        """An empty {} ids map is refused with exit 2."""
        rc = self._run_expect_gone({})
        assert rc == 2, f"expected exit 2 for empty dict, got {rc}"

    # --- cohorts.json without --cohort ---
    def test_cohorts_json_without_cohort_flag_exits_2(self):
        """cohorts.json format without --cohort flag is refused with exit 2."""
        rc = self._run_expect_gone(_COHORTS_JSON)
        assert rc == 2, f"expected exit 2 for cohorts.json without --cohort, got {rc}"

    # --- cohorts.json with --cohort N ---
    def test_cohorts_json_with_cohort_n_works(self):
        """cohorts.json with --cohort 1 extracts that cohort and runs the scan."""
        trip_table = f"cms-{STAGE}-storage-trips"
        factory = _factory({trip_table: [{"vehicleId": _s(OLD_A)}], VEH_TABLE: []})
        ids_path = _json_file(_COHORTS_JSON)
        rc = vis.main(
            ["--stage", STAGE, "--expect-gone", ids_path, "--cohort", "1"],
            _client_factory=factory,
        )
        assert rc == 1, f"cohort 1 old id found in table; expected exit 1, got {rc}"

    # --- cohorts.json with --cohort all ---
    def test_cohorts_json_with_cohort_all_merges(self):
        """--cohort all merges all cohorts; old id from cohort 1 (not last) is a violation.

        Catches N5: if --cohort all keeps only the last cohort, OLD_A from cohort 1
        would be missed and the test would get rc=0 instead of rc=1.
        """
        trip_table = f"cms-{STAGE}-storage-trips"
        factory = _factory({trip_table: [{"vehicleId": _s(OLD_A)}], VEH_TABLE: []})
        ids_path = _json_file(_COHORTS_JSON)
        rc = vis.main(
            ["--stage", STAGE, "--expect-gone", ids_path, "--cohort", "all"],
            _client_factory=factory,
        )
        assert rc == 1, f"cohort 1 old id must be caught with --cohort all; expected exit 1, got {rc}"

    def test_real_cohorts_json_with_cohort_1_is_parseable(self):
        """Load the real spec cohorts.json; a cohort-1 old id in the table is a violation."""
        import os
        real_cohorts = os.path.join(
            os.path.dirname(__file__), "..", "..", "..", ".kiro", "specs",
            "2026-10-28-vehicleid-equals-vin", "cohorts.json",
        )
        if not os.path.exists(real_cohorts):
            import pytest
            pytest.skip("cohorts.json not found at expected path")
        trip_table = f"cms-{STAGE}-storage-trips"
        # VEH-CS-DEMO-0001 is old id #1 from cohort 1 in the real file
        factory = _factory({trip_table: [{"vehicleId": _s("VEH-CS-DEMO-0001")}], VEH_TABLE: []})
        rc = vis.main(
            ["--stage", STAGE, "--expect-gone", real_cohorts, "--cohort", "1"],
            _client_factory=factory,
        )
        assert rc == 1, (
            f"real cohorts.json cohort-1 old id must be a violation; expected exit 1, got {rc}"
        )

    # --- flat list [{old, new}] ---
    def test_flat_list_with_valid_vins_is_accepted(self):
        """[{old, new}] flat list with valid VIN values is accepted and old id is violation."""
        flat = [{"old": OLD_A, "new": VIN_A}]
        trip_table = f"cms-{STAGE}-storage-trips"
        factory = _factory({trip_table: [{"vehicleId": _s(OLD_A)}], VEH_TABLE: []})
        ids_path = _json_file(flat)
        rc = vis.main(
            ["--stage", STAGE, "--expect-gone", ids_path],
            _client_factory=factory,
        )
        assert rc == 1, f"flat list: old id in table must be violation; got {rc}"

    # --- non-VIN value ---
    def test_non_vin_value_exits_2(self):
        """A dict whose value is not a 17-char uppercase VIN is refused with exit 2."""
        rc = self._run_expect_gone({OLD_A: "not-a-vin"})
        assert rc == 2, f"expected exit 2 for non-VIN value, got {rc}"

    def test_lowercase_value_exits_2(self):
        """A VIN containing lowercase letters is refused with exit 2."""
        rc = self._run_expect_gone({OLD_A: "mrdn0000001000001"})
        assert rc == 2, f"expected exit 2 for lowercase VIN, got {rc}"

    def test_16_char_vin_exits_2(self):
        """A 16-char VIN (too short) is refused with exit 2."""
        rc = self._run_expect_gone({OLD_A: "MRDN000000100000"})
        assert rc == 2, f"expected exit 2 for 16-char VIN, got {rc}"

    # --- malformed list entries ---
    def test_flat_list_missing_old_key_exits_2(self):
        """A flat-list entry without 'old' is malformed — exit 2."""
        bad = [{"new": VIN_A}]
        rc = self._run_expect_gone(bad)
        assert rc == 2, f"expected exit 2 for missing 'old', got {rc}"

    def test_flat_list_missing_new_key_exits_2(self):
        """A flat-list entry without 'new' is malformed — exit 2."""
        bad = [{"old": OLD_A}]
        rc = self._run_expect_gone(bad)
        assert rc == 2, f"expected exit 2 for missing 'new', got {rc}"

    def test_cohort_with_non_iterable_entry_exits_2(self):
        """A cohort whose value is not iterable (e.g. a number) — exit 2."""
        bad_cohorts = {
            "measured_at": "2026-10-28T00:00:00Z",
            "cohorts": {"1": 42},
        }
        rc = self._run_expect_gone(bad_cohorts, extra_args=["--cohort", "1"])
        assert rc == 2, f"expected exit 2 for non-iterable cohort, got {rc}"

    # --- --cohort on non-cohorts file ---
    def test_cohort_flag_on_plain_dict_exits_2(self):
        """--cohort on a plain {old: vin} dict is refused with exit 2."""
        rc = self._run_expect_gone({OLD_A: VIN_A}, extra_args=["--cohort", "1"])
        assert rc == 2, f"expected exit 2 for --cohort on plain dict, got {rc}"

    def test_cohort_flag_on_flat_list_exits_2(self):
        """--cohort on a flat-list ids file is refused with exit 2."""
        flat = [{"old": OLD_A, "new": VIN_A}]
        rc = self._run_expect_gone(flat, extra_args=["--cohort", "1"])
        assert rc == 2, f"expected exit 2 for --cohort on flat list, got {rc}"

    # --- --report outside --expect-gone ---
    def test_report_without_expect_gone_exits_2(self):
        """--report without --expect-gone is refused with exit 2."""
        import tempfile
        ids_path = _json_file({OLD_A: VIN_A})
        out = tempfile.mktemp(suffix=".json")
        rc = vis.main(
            ["--stage", STAGE, "--invariant", "--report", out],
            _client_factory=_factory({VEH_TABLE: []}),
        )
        assert rc == 2, f"expected exit 2 for --report without --expect-gone, got {rc}"


# ---------------------------------------------------------------------------
# Test 20: Warning 1(a) — opaque behavioural tests per entry
# ---------------------------------------------------------------------------

class TestOpaqueHistoryBehavioral:
    """SC20 — one behavioural test per OPAQUE_HISTORY_ATTRS entry (W1a)."""

    def _run(self, table_name: str, item: dict) -> int:
        ids_path = _ids_file(_IDS)
        return vis.main(
            ["--stage", STAGE, "--expect-gone", ids_path],
            _client_factory=_factory({table_name: [item]}),
        )

    def test_simulations_config_attr_is_tolerated(self):
        """config attr in a simulations table embedding old id is opaque — exit 0."""
        sim_table = f"cms-{STAGE}-simulations"
        # config holds a JSON blob with the old id embedded
        item = {"PK": _s("plan-001"), "config": _s(f'["{OLD_A}","/route/start"]')}
        rc = self._run(sim_table, item)
        assert rc == 0, (
            f"simulations.config embedding old id must be tolerated; got rc={rc}"
        )

    def test_config_attr_outside_simulations_is_violation(self):
        """config attr in a non-simulations table is NOT opaque — exit 1.

        Catches N1: if the table-suffix qualifier on config is dropped, this
        old id would be silently tolerated and the scanner would exit 0.
        """
        # Use a trips table (ends with -trips, not -simulations)
        trips_table = f"cms-{STAGE}-storage-trips"
        item = {"PK": _s("trip-001"), "config": _s(f'["{OLD_A}","/route"]')}
        rc = self._run(trips_table, item)
        assert rc == 1, (
            f"config with old id outside a simulations table must be a violation; got rc={rc}"
        )

    def test_event_id_attr_is_tolerated(self):
        """eventId embedding old id is opaque history — exit 0."""
        events_table = f"cms-{STAGE}-storage-events"
        item = {"eventId": _s(f"{OLD_A}|2026-event"), "vehicleId": _s(VIN_A)}
        rc = self._run(events_table, item)
        assert rc == 0, f"eventId opaque embedding must be tolerated; got rc={rc}"

    def test_plan_id_attr_is_tolerated(self):
        """planId embedding old id is opaque history — exit 0."""
        plans_table = f"cms-{STAGE}-storage-live-plans"
        item = {"planId": _s(f"{OLD_A}#001"), "vehicleId": _s(VIN_A)}
        rc = self._run(plans_table, item)
        assert rc == 0, f"planId opaque embedding must be tolerated; got rc={rc}"

    def test_cert_secret_arn_attr_is_tolerated(self):
        """certSecretArn embedding old id is opaque history — exit 0."""
        certs_table = f"cms-{STAGE}-storage-vehicle-certificates"
        item = {"certSecretArn": _s(f"arn:aws:secretsmanager:us-west-2:123456789012:secret:{OLD_A}-abc"), "vehicleId": _s(VIN_A)}
        rc = self._run(certs_table, item)
        assert rc == 0, f"certSecretArn opaque embedding must be tolerated; got rc={rc}"


# ---------------------------------------------------------------------------
# Test 21: Warning 2 — count each row once per car
# ---------------------------------------------------------------------------

class TestCountsPerCar:
    """SC21 — W2: a row with both old id and VIN counts as 'old' only, not both."""

    def _run_counts(self, table_items: dict, ids: dict) -> dict:
        ids_path = _ids_file(ids)
        fd, out_path = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        all_tables = {VEH_TABLE: [], **table_items}
        vis.main(
            ["--stage", STAGE, "--counts", out_path, "--ids", ids_path],
            _client_factory=_factory(all_tables),
        )
        with open(out_path) as f:
            return json.load(f)

    def test_two_attr_row_old_and_vin_counts_as_old_only(self):
        """Row naming old id in one attr AND VIN in another counts as old=1, new=0."""
        dms_table = f"dms-{STAGE}-telematics-events"
        items = [{"vehicle_id": _s(OLD_A), "vehicle_vin": _s(VIN_A)}]
        data = self._run_counts({dms_table: items}, {OLD_A: VIN_A})
        entry = data.get(dms_table, {}).get(OLD_A, {})
        assert entry.get("old") == 1, f"expected old=1, got {entry}"
        assert entry.get("new", 0) == 0, f"expected new=0 (old takes priority), got {entry}"

    def test_fleet_enrollment_row_old_in_vehicle_id_and_sk_counts_once(self):
        """Fleet-enrollment row with old id in vehicleId AND SK counts as old=1, not 2."""
        enroll_table = f"cms-{STAGE}-storage-fleet-enrollment"
        items = [{"vehicleId": _s(OLD_A), "SK": _s(OLD_A)}]
        data = self._run_counts({enroll_table: items}, {OLD_A: VIN_A})
        entry = data.get(enroll_table, {}).get(OLD_A, {})
        assert entry.get("old") == 1, f"expected old=1 (set dedup), got {entry}"

    def test_vin_only_row_counts_as_new(self):
        """Row with only the VIN (no old id) counts as new=1, old=0."""
        trip_table = f"cms-{STAGE}-storage-trips"
        items = [{"vehicleId": _s(VIN_A)}]
        data = self._run_counts({trip_table: items}, {OLD_A: VIN_A})
        entry = data.get(trip_table, {}).get(OLD_A, {})
        assert entry.get("new") == 1, f"expected new=1, got {entry}"
        assert entry.get("old", 0) == 0, f"expected old=0, got {entry}"


# ---------------------------------------------------------------------------
# Test 22: Warning 3 — walk_item handles String Sets
# ---------------------------------------------------------------------------

class TestWalkStringSet:
    """SC22 — W3: walk_item yields each element of SS (and NS as string)."""

    def _ss(self, *values: str) -> dict:
        return {"SS": list(values)}

    def _ns(self, *values: str) -> dict:
        return {"NS": list(values)}

    def test_string_set_yields_each_element(self):
        """SS attribute yields (path, element) for each element."""
        item = {"scopes": self._ss("VEH-A", "VEH-B", "VEH-C")}
        results = vis.walk_item(item)
        values = sorted(v for p, v in results if p == "scopes")
        assert values == ["VEH-A", "VEH-B", "VEH-C"], f"SS values: {values}"

    def test_number_set_yields_each_as_string(self):
        """NS attribute yields (path, str(element)) for each element."""
        item = {"counts": self._ns("1", "2", "3")}
        results = vis.walk_item(item)
        paths = [p for p, _ in results]
        assert "counts" in paths, f"NS attr path missing: {paths}"

    def test_old_id_in_string_set_caught_by_expect_gone(self):
        """An old id inside an SS attribute is caught by --expect-gone (exit 1)."""
        subs_table = f"cms-{STAGE}-storage-subscriptions"
        items = [{"userId": _s("user-1"), "vehicle_scope": self._ss(OLD_A, "OTHER-UNRELATED")}]
        ids_path = _ids_file({OLD_A: VIN_A})
        factory = _factory({subs_table: items})
        rc = vis.main(
            ["--stage", STAGE, "--expect-gone", ids_path],
            _client_factory=factory,
        )
        assert rc == 1, f"old id in SS must be caught by --expect-gone; got rc={rc}"


# ---------------------------------------------------------------------------
# Test 23: Warning 4 — gate-property mutation tests (Mu1–Mu5)
# ---------------------------------------------------------------------------

class TestGateMutations:
    """SC23 — W4: properties that gate D10 pass/fail are pinned against mutations."""

    # --- Mu1: row with no vin is divergent ---
    def test_invariant_row_with_no_vin_is_divergent(self):
        """A vehicles row with vehicleId set but no vin attribute is divergent (catches Mu1).

        Mutation Mu1 adds `and vin is not None` guard, making such rows look clean.
        """
        items = [{"vehicleId": _s("VEH-TEST-NOVIC")}]   # no "vin" attribute
        factory = _factory({VEH_TABLE: items})
        rc = vis.main(["--stage", STAGE, "--invariant"], _client_factory=factory)
        assert rc == 1, (
            "row with vehicleId but no vin must be divergent (exit 1); "
            f"got rc={rc}"
        )

    # --- Mu2: dms- tables are scanned ---
    def test_dms_tables_are_scanned_by_expect_gone(self):
        """--expect-gone scans dms- prefixed tables (catches Mu2).

        Mutation Mu2 removes 'dms-' from _TABLE_PREFIXES, causing dms- tables
        to be silently skipped.
        """
        dms_table = f"dms-{STAGE}-telematics-events"
        items = [{"vehicle_id": _s(OLD_A)}]
        ids_path = _ids_file({OLD_A: VIN_A})
        factory = _factory({dms_table: items})
        rc = vis.main(
            ["--stage", STAGE, "--expect-gone", ids_path],
            _client_factory=factory,
        )
        assert rc == 1, (
            f"dms- table with old id must cause exit 1; got rc={rc}"
        )

    # --- Mu4: flat-list old/new mapping is correct ---
    def test_flat_list_old_id_in_table_is_violation(self):
        """flat-list ids: table holding the OLD id is a violation, not the VIN (catches Mu4).

        Mutation Mu4 swaps old/new so the scan looks for the VIN instead of old id.
        """
        flat = [{"old": OLD_A, "new": VIN_A}]
        ids_path = _json_file(flat)
        trip_table = f"cms-{STAGE}-storage-trips"
        # Table has OLD_A; if Mu4 is active the scan looks for VIN_A → exit 0
        factory = _factory({trip_table: [{"vehicleId": _s(OLD_A)}], VEH_TABLE: []})
        rc = vis.main(
            ["--stage", STAGE, "--expect-gone", ids_path],
            _client_factory=factory,
        )
        assert rc == 1, (
            f"flat-list: old id in table must be violation (exit 1); got rc={rc}"
        )

    def test_flat_list_new_vin_alone_is_not_violation(self):
        """flat-list ids: table holding only the VIN is clean (catches Mu4 from other side)."""
        flat = [{"old": OLD_A, "new": VIN_A}]
        ids_path = _json_file(flat)
        trip_table = f"cms-{STAGE}-storage-trips"
        # Table has VIN_A only — should be clean
        factory = _factory({trip_table: [{"vehicleId": _s(VIN_A)}], VEH_TABLE: []})
        rc = vis.main(
            ["--stage", STAGE, "--expect-gone", ids_path],
            _client_factory=factory,
        )
        assert rc == 0, (
            f"flat-list: new VIN alone must not be a violation (exit 0); got rc={rc}"
        )

    # --- Mu5: vin attribute is scanned by --expect-gone ---
    def test_vin_attr_holding_old_id_is_violation(self):
        """--expect-gone: old id in the 'vin' attribute is a violation (catches Mu5).

        Mutation Mu5 adds `or path == 'vin'` skip to _run_expect_gone,
        causing old ids in vin attributes to pass silently.
        Note: _run_counts legitimately skips 'vin'; _run_expect_gone must not.
        """
        trip_table = f"cms-{STAGE}-storage-trips"
        # Row where vin attribute holds the old VEH- id (pre-migration anomaly)
        items = [{"vehicleId": _s(VIN_A), "vin": _s(OLD_A)}]
        ids_path = _ids_file({OLD_A: VIN_A})
        factory = _factory({trip_table: items})
        rc = vis.main(
            ["--stage", STAGE, "--expect-gone", ids_path],
            _client_factory=factory,
        )
        assert rc == 1, (
            f"old id in 'vin' attribute must be violation (exit 1); got rc={rc}"
        )


# ---------------------------------------------------------------------------
# Test 24: Suggestions taken (item 6)
# ---------------------------------------------------------------------------

class TestSuggestions:
    """SC24 — Suggestions taken: Config, --counts guards, mutually exclusive modes."""

    # --- Config pool + adaptive retries ---
    def test_make_client_uses_large_connection_pool(self):
        """_make_client builds a client with max_pool_connections=32 (botocore Config)."""
        import boto3.session
        from botocore.config import Config as BotocoreConfig
        configs_seen: list = []
        original_client = boto3.session.Session.client

        def _capture_client(self, service_name, **kw):
            if "config" in kw:
                configs_seen.append(kw["config"])
            return original_client(self, service_name, **kw)

        import unittest.mock as mock
        with mock.patch.object(boto3.session.Session, "client", _capture_client):
            vis._make_client("us-east-1")

        assert configs_seen, "_make_client must pass a botocore Config"
        cfg = configs_seen[0]
        assert cfg.max_pool_connections == 32, (
            f"expected max_pool_connections=32, got {cfg.max_pool_connections}"
        )

    def test_make_client_uses_adaptive_retries(self):
        """_make_client builds a client with retries mode=adaptive."""
        import boto3.session
        retries_seen: list = []
        original_client = boto3.session.Session.client

        def _capture_client(self, service_name, **kw):
            if "config" in kw and hasattr(kw["config"], "retries"):
                retries_seen.append(kw["config"].retries)
            return original_client(self, service_name, **kw)

        import unittest.mock as mock
        with mock.patch.object(boto3.session.Session, "client", _capture_client):
            vis._make_client("us-east-1")

        assert retries_seen, "_make_client must pass retries config"
        retries = retries_seen[0]
        assert retries.get("mode") == "adaptive", (
            f"expected retries mode=adaptive, got {retries}"
        )

    # --- --counts refuses when vehicles table not listed ---
    def test_counts_refuses_without_vehicles_table(self):
        """--counts exits 2 when the stage's vehicles table is not among discovered tables."""
        trip_table = f"cms-{STAGE}-storage-trips"
        items = [{"vehicleId": _s(OLD_A)}]
        ids_path = _ids_file({OLD_A: VIN_A})
        fd, out_path = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        # vehicles table is NOT in the factory — guard should trigger
        factory = _factory({trip_table: items})
        rc = vis.main(
            ["--stage", STAGE, "--counts", out_path, "--ids", ids_path],
            _client_factory=factory,
        )
        assert rc == 2, (
            f"--counts must exit 2 when vehicles table is absent; got rc={rc}"
        )

    # --- --counts refuses output == ids path ---
    def test_counts_refuses_output_equals_ids_path(self):
        """--counts exits 2 when output path equals ids path (would overwrite input)."""
        ids_path = _ids_file({OLD_A: VIN_A})
        factory = _factory({VEH_TABLE: []})
        rc = vis.main(
            ["--stage", STAGE, "--counts", ids_path, "--ids", ids_path],
            _client_factory=factory,
        )
        assert rc == 2, (
            f"--counts must exit 2 when output path equals ids path; got rc={rc}"
        )

    # --- mutually exclusive modes ---
    def test_invariant_and_expect_gone_together_are_rejected(self):
        """--invariant and --expect-gone together exit 2 (argparse error)."""
        ids_path = _ids_file({OLD_A: VIN_A})
        with pytest.raises(SystemExit) as exc:
            vis.main(["--stage", STAGE, "--invariant", "--expect-gone", ids_path])
        assert exc.value.code == 2, (
            f"expected SystemExit(2) for combined modes; got {exc.value.code}"
        )

    def test_invariant_and_counts_together_are_rejected(self):
        """--invariant and --counts together exit 2 (argparse error)."""
        ids_path = _ids_file({OLD_A: VIN_A})
        fd, out_path = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        with pytest.raises(SystemExit) as exc:
            vis.main(
                ["--stage", STAGE, "--invariant", "--counts", out_path, "--ids", ids_path]
            )
        assert exc.value.code == 2

    # --- orphan boundary uses [A-Za-z0-9] ---
    def test_orphan_vin_inside_base64_not_reported(self):
        """A VIN-shaped run inside a base64 string is NOT reported as an orphan.

        With [^A-Za-z0-9] boundaries, a 17-char uppercase run flanked by lowercase
        letters does not match (lowercase is NOT a boundary).
        """
        # Construct a value where a VIN-shaped 17-char run is surrounded by lowercase
        orphan_candidate = "ZZZZ0000000000001"  # valid VIN shape
        base64_like = f"abc{orphan_candidate}xyz"  # lowercase flanks — not a boundary
        trip_table = f"cms-{STAGE}-storage-trips"
        items = [{"vehicleId": _s(VIN_A), "pemData": _s(base64_like)}]
        ids_path = _ids_file({OLD_A: VIN_A})
        fd, rpath = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        veh_items = [_vehicle(VIN_A, VIN_A)]
        vis.main(
            ["--stage", STAGE, "--expect-gone", ids_path, "--report", rpath],
            _client_factory=_factory({trip_table: items, VEH_TABLE: veh_items}),
        )
        with open(rpath) as f:
            report = json.load(f)
        orphans = report.get("orphans", {})
        # pemData path must not be in orphans (flanked by lowercase → not a boundary)
        for table, paths in orphans.items():
            assert "pemData" not in paths, (
                f"VIN inside base64 (lowercase flanks) must not be an orphan: {report}"
            )


# ---------------------------------------------------------------------------
# Test 18: Fix 12 — four opaque-history entries outside D2
# ---------------------------------------------------------------------------

class TestFix12OpaqueEntries:
    """SC18 — Fix 12: table-qualified opaque entries for iot-topics, iot-subscriptions,
    simulations.planItem, telematics-events.alert_id.

    Per entry (3 expect-gone checks + 1 counts check):
      (1) old id embedded in the opaque attr in the correct table → exit 0 (tolerated)
      (2) same attr name in a DIFFERENT table → exit 1 (table qualification enforced)
      (3) old id in a DIFFERENT attr of the same table → exit 1
      (4) --counts does not count the opaque attr as 'old'
    """

    def _run_eg(self, table_items: dict) -> int:
        ids_path = _ids_file({OLD_A: VIN_A})
        factory = _factory(table_items)
        return vis.main(
            ["--stage", STAGE, "--expect-gone", ids_path],
            _client_factory=factory,
        )

    def _run_counts(self, table_items: dict) -> dict:
        ids_path = _ids_file({OLD_A: VIN_A})
        fd, out = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        all_tables = {VEH_TABLE: [], **table_items}
        factory = _factory(all_tables)
        vis.main(["--stage", STAGE, "--counts", out, "--ids", ids_path],
                 _client_factory=factory)
        with open(out) as f:
            return json.load(f)

    # ── iot-iot-topics / topic_name ────────────────────────────────────────

    def test_iot_topic_name_in_correct_table_tolerated(self):
        """topic_name embedding old id in cms-<stage>-iot-iot-topics is opaque → exit 0."""
        table = f"cms-{STAGE}-iot-iot-topics"
        items = [{"topic_name": _s(f"cms/commands/{OLD_A}/request"), "client": _s("sim-1")}]
        assert self._run_eg({table: items}) == 0

    def test_iot_topic_name_in_wrong_table_is_violation(self):
        """topic_name in a table that does not end 'iot-iot-topics' is not opaque → exit 1."""
        table = f"cms-{STAGE}-storage-trips"
        items = [{"topic_name": _s(f"cms/commands/{OLD_A}/request")}]
        assert self._run_eg({table: items}) == 1

    def test_iot_topics_other_attr_is_violation(self):
        """An old id in a non-opaque attr of cms-<stage>-iot-iot-topics is still a violation."""
        table = f"cms-{STAGE}-iot-iot-topics"
        items = [{"topic_name": _s("clean-topic"), "client_ref": _s(OLD_A)}]
        assert self._run_eg({table: items}) == 1

    def test_iot_topic_name_not_counted_as_old(self):
        """--counts must not count topic_name-only match as old."""
        table = f"cms-{STAGE}-iot-iot-topics"
        items = [{"topic_name": _s(f"cms/commands/{OLD_A}/request"), "ts": _s("t")}]
        data = self._run_counts({table: items})
        assert OLD_A not in data.get(table, {}), (
            f"topic_name opaque match must not appear in counts: {data}"
        )

    # ── iot-iot-subscriptions / topic_filter ──────────────────────────────

    def test_iot_topic_filter_in_correct_table_tolerated(self):
        """topic_filter embedding old id in cms-<stage>-iot-iot-subscriptions → exit 0."""
        table = f"cms-{STAGE}-iot-iot-subscriptions"
        items = [{"topic_filter": _s(f"cms/commands/{OLD_A}/request"), "status": _s("SUBSCRIBED")}]
        assert self._run_eg({table: items}) == 0

    def test_iot_topic_filter_in_wrong_table_is_violation(self):
        """topic_filter in a table not ending 'iot-iot-subscriptions' is not opaque → exit 1."""
        table = f"cms-{STAGE}-storage-trips"
        items = [{"topic_filter": _s(f"cms/commands/{OLD_A}/request")}]
        assert self._run_eg({table: items}) == 1

    def test_iot_subscriptions_other_attr_is_violation(self):
        """An old id in a non-opaque attr of cms-<stage>-iot-iot-subscriptions → exit 1."""
        table = f"cms-{STAGE}-iot-iot-subscriptions"
        items = [{"topic_filter": _s("clean-filter"), "client_id": _s(OLD_A)}]
        assert self._run_eg({table: items}) == 1

    def test_iot_topic_filter_not_counted_as_old(self):
        """--counts must not count topic_filter-only match as old."""
        table = f"cms-{STAGE}-iot-iot-subscriptions"
        items = [{"topic_filter": _s(f"cms/commands/{OLD_A}/request"), "ts": _s("t")}]
        data = self._run_counts({table: items})
        assert OLD_A not in data.get(table, {}), (
            f"topic_filter opaque match must not appear in counts: {data}"
        )

    # ── simulations / planItem ─────────────────────────────────────────────

    def test_simulations_plan_item_in_correct_table_tolerated(self):
        """planItem embedding old id in cms-<stage>-simulations → exit 0."""
        table = f"cms-{STAGE}-simulations"
        items = [{"planItem": _s(f"2026-10-29#{OLD_A}#001"), "status": _s("running")}]
        assert self._run_eg({table: items}) == 0

    def test_simulations_plan_item_in_wrong_table_is_violation(self):
        """planItem in a table not ending 'simulations' is not opaque → exit 1."""
        table = f"cms-{STAGE}-storage-trips"
        items = [{"planItem": _s(f"2026-10-29#{OLD_A}#001")}]
        assert self._run_eg({table: items}) == 1

    def test_simulations_other_attr_is_violation(self):
        """An old id in a non-opaque attr of cms-<stage>-simulations → exit 1."""
        table = f"cms-{STAGE}-simulations"
        items = [{"planItem": _s("clean-plan"), "vehicle_ref": _s(OLD_A)}]
        assert self._run_eg({table: items}) == 1

    def test_simulations_plan_item_not_counted_as_old(self):
        """--counts must not count planItem-only match as old."""
        table = f"cms-{STAGE}-simulations"
        items = [{"planItem": _s(f"2026-10-29#{OLD_A}#001"), "ts": _s("t")}]
        data = self._run_counts({table: items})
        assert OLD_A not in data.get(table, {}), (
            f"planItem opaque match must not appear in counts: {data}"
        )

    # ── telematics-events / alert_id ──────────────────────────────────────

    def test_telematics_alert_id_in_correct_table_tolerated(self):
        """alert_id embedding old id in dms-<stage>-telematics-events → exit 0."""
        table = f"dms-{STAGE}-telematics-events"
        items = [{"alert_id": _s(f"{OLD_A}|1792426127177|P0301|MEDIUM"), "ts": _s("t")}]
        assert self._run_eg({table: items}) == 0

    def test_telematics_alert_id_in_wrong_table_is_violation(self):
        """alert_id in a table not ending 'telematics-events' is not opaque → exit 1."""
        table = f"cms-{STAGE}-storage-trips"
        items = [{"alert_id": _s(f"{OLD_A}|1792426127177|P0301|MEDIUM")}]
        assert self._run_eg({table: items}) == 1

    def test_telematics_other_attr_is_violation(self):
        """An old id in a non-opaque attr of dms-<stage>-telematics-events → exit 1."""
        table = f"dms-{STAGE}-telematics-events"
        items = [{"alert_id": _s("clean-alert"), "vehicle_ref": _s(OLD_A)}]
        assert self._run_eg({table: items}) == 1

    def test_telematics_alert_id_not_counted_as_old(self):
        """--counts must not count alert_id-only match as old."""
        table = f"dms-{STAGE}-telematics-events"
        items = [{"alert_id": _s(f"{OLD_A}|1792426127177|P0301|MEDIUM"), "ts": _s("t")}]
        data = self._run_counts({table: items})
        assert OLD_A not in data.get(table, {}), (
            f"alert_id opaque match must not appear in counts: {data}"
        )


# ---------------------------------------------------------------------------
# Test 19: two cms-<stage>-simulations run-record attrs (user, 2026-11-04, PO prompt 253)
# ---------------------------------------------------------------------------

class TestSimulationsRunRecordOpaque:
    """SC19 — simulations.vehicleIdForTrips and simulations.simulationId are opaque history.

    Same four checks per entry as Fix 12. VEH-CS-DEMO-0067's live-tier runs wrote rows
    naming its old id in these attrs: vehicleIdForTrips holds the id itself (a whole-value
    match), simulationId embeds it (live-agent-<vin>-<planItem>).
    """

    _run_eg = TestFix12OpaqueEntries._run_eg
    _run_counts = TestFix12OpaqueEntries._run_counts

    def _sim_table(self) -> str:
        return f"cms-{STAGE}-simulations"

    # ── simulations / vehicleIdForTrips (whole value) ─────────────────────

    def test_vehicle_id_for_trips_in_simulations_tolerated(self):
        """vehicleIdForTrips == old id in cms-<stage>-simulations is opaque → exit 0."""
        items = [{"simulationId": _s("4dd12595"), "vehicleIdForTrips": _s(OLD_A),
                  "status": _s("completed")}]
        assert self._run_eg({self._sim_table(): items}) == 0

    def test_vehicle_id_for_trips_in_wrong_table_is_violation(self):
        """vehicleIdForTrips in a table not ending 'simulations' is not opaque → exit 1."""
        table = f"cms-{STAGE}-storage-trips"
        items = [{"tripId": _s("t1"), "vehicleIdForTrips": _s(OLD_A)}]
        assert self._run_eg({table: items}) == 1

    def test_vehicle_id_for_trips_table_other_attr_is_violation(self):
        """An old id in a non-opaque attr of cms-<stage>-simulations → exit 1."""
        items = [{"simulationId": _s("4dd12595"), "vehicleIdForTrips": _s(VIN_A),
                  "vehicleId": _s(OLD_A)}]
        assert self._run_eg({self._sim_table(): items}) == 1

    def test_vehicle_id_for_trips_not_counted_as_old(self):
        """--counts must not count a vehicleIdForTrips-only match as old."""
        items = [{"simulationId": _s("4dd12595"), "vehicleIdForTrips": _s(OLD_A)}]
        data = self._run_counts({self._sim_table(): items})
        assert OLD_A not in data.get(self._sim_table(), {}), (
            f"vehicleIdForTrips opaque match must not appear in counts: {data}"
        )

    # ── simulations / simulationId (embedded) ─────────────────────────────

    def test_simulation_id_in_simulations_tolerated(self):
        """simulationId embedding the old id in cms-<stage>-simulations is opaque → exit 0."""
        items = [{"simulationId": _s(f"live-agent-{VIN_A}-2026-11-03-{OLD_A}#901"),
                  "source": _s("live-tier")}]
        assert self._run_eg({self._sim_table(): items}) == 0

    def test_simulation_id_in_wrong_table_is_violation(self):
        """simulationId in a table not ending 'simulations' is not opaque → exit 1."""
        table = f"cms-{STAGE}-storage-commands"
        items = [{"simulationId": _s(f"live-agent-{VIN_A}-2026-11-03-{OLD_A}#901")}]
        assert self._run_eg({table: items}) == 1

    def test_simulation_id_table_other_attr_is_violation(self):
        """An old id in another attr of a simulations row with a clean simulationId → exit 1."""
        items = [{"simulationId": _s("live-agent-clean"), "agentVehicle": _s(OLD_A)}]
        assert self._run_eg({self._sim_table(): items}) == 1

    def test_simulation_id_not_counted_as_old(self):
        """--counts must not count a simulationId-only match as old."""
        items = [{"simulationId": _s(f"live-agent-{VIN_A}-2026-11-03-{OLD_A}#901"),
                  "source": _s("live-tier")}]
        data = self._run_counts({self._sim_table(): items})
        assert OLD_A not in data.get(self._sim_table(), {}), (
            f"simulationId opaque match must not appear in counts: {data}"
        )


# ---------------------------------------------------------------------------
# Test 21: the Connected Services feed cache's payload (user, 2026-11-04, PO prompt 266)
# ---------------------------------------------------------------------------

class TestCsFeedCacheOpaque:
    """SC21 — cms-<stage>-storage-cs-feed-cache-<region>-<account> `payload` is opaque history.

    Same four checks per entry as Fix 12, plus two on the -<region>-<account> name handling.
    The row is one JSON string per subscription (connected_services_proxy.py put_item) that
    names the feed's cars; it expires after 60 s and is rewritten from the live feed.
    """

    _run_eg = TestFix12OpaqueEntries._run_eg
    _run_counts = TestFix12OpaqueEntries._run_counts

    # 123456789012 is the AWS docs placeholder account.
    CACHE = f"cms-{STAGE}-storage-cs-feed-cache-us-west-2-123456789012"

    def _payload_item(self, payload_id: str = OLD_A, **extra) -> dict:
        body = json.dumps({"subscription": "sub-1", "vehicles": [{"vehicleId": payload_id, "status": "ok"}]})
        return {"subscription_id": _s("sub-1"), "record_key": _s("latest"), "payload": _s(body),
                "cached_at": _s("2026-11-04T19:20:00Z"), **extra}

    def test_payload_in_feed_cache_tolerated(self):
        """payload embedding the old id in the region-account-named feed cache → exit 0."""
        assert self._run_eg({self.CACHE: [self._payload_item()]}) == 0

    def test_payload_in_wrong_table_is_violation(self):
        """payload in a table not named ...storage-cs-feed-cache[-<region>-<account>] → exit 1."""
        table = f"cms-{STAGE}-storage-trips"
        assert self._run_eg({table: [self._payload_item()]}) == 1

    def test_payload_in_other_region_account_table_is_violation(self):
        """Removing -<region>-<account> doesn't make an unrelated table match → exit 1."""
        table = f"cms-{STAGE}-storage-cs-feed-cache-archive-us-west-2-123456789012"
        assert self._run_eg({table: [self._payload_item()]}) == 1

    def test_feed_cache_other_attr_is_violation(self):
        """An old id in another attr of the feed cache, with a clean payload → exit 1."""
        item = self._payload_item(payload_id=VIN_A, note=_s(OLD_A))
        assert self._run_eg({self.CACHE: [item]}) == 1

    def test_payload_not_counted_as_old(self):
        """--counts must not count a payload-only match as old."""
        data = self._run_counts({self.CACHE: [self._payload_item()]})
        assert OLD_A not in data.get(self.CACHE, {}), (
            f"payload opaque match must not appear in counts: {data}"
        )

    def test_region_account_suffix_strip_is_exact(self):
        """Only a real -<region>-<12-digit account> tail is removed before the suffix check."""
        assert vis._is_opaque_path(self.CACHE, "payload")
        assert vis._is_opaque_path(f"cms-{STAGE}-storage-cs-feed-cache-us-gov-west-1-123456789012", "payload")
        assert not vis._is_opaque_path(f"cms-{STAGE}-storage-cs-feed-cache-us-west-2-12345", "payload")
        assert not vis._is_opaque_path(f"cms-{STAGE}-storage-cs-feed-cache-x-123456789012", "payload")

    # S1: strip is scoped — other table-qualified entries do NOT get the strip.

    def test_tail_named_other_tables_not_treated_as_opaque(self):
        """The -<region>-<account> strip is NOT applied to other table-qualified entries.

        cms-<stage>-simulations-<r>-<a> is NOT the simulations table; its 'config' attr
        must not be treated as opaque.  Same for iot-iot-subscriptions and telematics-events.
        (S1: pin the "does-not-match" direction so a later change to the strip scope is a
        decision and not an accident.)
        """
        account = "123456789012"
        sim_with_suffix = f"cms-{STAGE}-simulations-us-west-2-{account}"
        assert not vis._is_opaque_path(sim_with_suffix, "config"), (
            "simulations-<r>-<a> must NOT match the simulations.config entry (strip is cs-feed-cache-only)"
        )
        iot_sub_with_suffix = f"cms-{STAGE}-iot-iot-subscriptions-us-west-2-{account}"
        assert not vis._is_opaque_path(iot_sub_with_suffix, "topic_filter"), (
            "iot-iot-subscriptions-<r>-<a> must NOT match the iot-iot-subscriptions.topic_filter entry"
        )
        telem_with_suffix = f"dms-{STAGE}-telematics-events-us-west-2-{account}"
        assert not vis._is_opaque_path(telem_with_suffix, "alert_id"), (
            "telematics-events-<r>-<a> must NOT match the telematics-events.alert_id entry"
        )

    def test_region_account_strip_set_is_exactly_the_cache_entry(self):
        """Pin the strip scope like TestOpaqueHistoryAttrs.EXPECTED pins the main set
        (review-scan-s1s4-cycle1 S1: adding another entry must be a decision)."""
        assert vis._REGION_ACCOUNT_OPAQUE_ATTRS == frozenset({("storage-cs-feed-cache", "payload")})

    # S2: non-payload attrs of the cache are still counted as old.

    def test_cache_non_payload_attr_counted_as_old(self):
        """An old id in a non-payload attr of the feed cache IS counted as old by --counts.

        The 'payload' attr is opaque and skipped; other attrs (subscription_id, etc.) are not.
        (S2: pin the non-opaque-counted direction so a future change to the entry scope is explicit.)
        """
        item = {"subscription_id": _s(OLD_A), "record_key": _s("latest"),
                "payload": _s("{}"), "cached_at": _s("2026-11-04T19:20:00Z")}
        data = self._run_counts({self.CACHE: [item]})
        assert data.get(self.CACHE, {}).get(OLD_A, {}).get("old", 0) == 1, (
            f"subscription_id in feed cache must be counted as old: {data}"
        )

    # S3: opaque path skips orphan detection — pin the loop order.

    def test_opaque_path_skips_orphan_detection(self):
        """An unknown VIN inside an opaque payload attr must not appear in the orphan report.

        The 'continue' on an opaque path fires before the orphan loops; this test pins
        that order so a later reordering is a decision, not an accident.  (S3)
        """
        # A well-formed VIN that is not in the ids map or the vehicles table.
        unknown_vin = "1HGCM82633A004352"
        body = json.dumps({"vehicles": [{"vehicleId": unknown_vin, "status": "active"}]})
        item = {"subscription_id": _s("sub-1"), "payload": _s(body),
                "cached_at": _s("2026-11-04T19:20:00Z")}
        ids_path = _ids_file({OLD_A: VIN_A})
        fd, report_path = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        # VEH_TABLE is empty → known_vins and known_vehicle_ids are both frozenset();
        # unknown_vin is therefore a genuine orphan candidate on a non-opaque path.
        factory = _factory({VEH_TABLE: [], self.CACHE: [item]})
        vis.main(["--stage", STAGE, "--expect-gone", ids_path, "--report", report_path],
                 _client_factory=factory)
        with open(report_path) as f:
            report = json.load(f)
        orphans = report.get("orphans", {})
        assert self.CACHE not in orphans, (
            f"opaque payload path must not contribute orphan entries: {orphans}"
        )
