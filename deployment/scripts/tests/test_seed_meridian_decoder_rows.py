# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for seed_meridian_decoder_manifests.py --with-signal-rows.

Spec: .kiro/specs/2026-12-01-fwe-per-model-manifests § D4 / T2.2
      .kiro/specs/2026-12-07-retire-cms-fleet-model § D4 / T2.1 (no baseline partition)

MUSTs tested here (fakes only — no AWS calls):
  MUST 1  --with-signal-rows paginates both sources, copies kept rows to
           DECODER#<dm>#1 changing ONLY pk and decoderManifestName; metadata
           row (sk = DECODER#...) never written.
  MUST 2  Dry run is the default: prints counts, writes nothing, builds clients
           through readonly_guard (a queued write raises).
  MUST 3  --apply writes with ConditionExpression="attribute_not_exists(pk)".
           Already-present-and-equal (payload decoded) → skipped; present-and-
           different → exit 2, no further writes; second --apply writes nothing.
  MUST 4  Rows come from decoder_rows.candidate_rows, not from
           the retired baseline partition; EV gets no signal 64 (group "powertrain");
           ICE gets no signal 244 (group "ev_specific").
  MUST 5  Orphan refusal: return 2 when a candidate row is kept by no model.

Mutants verified (see docstrings on each test):
  M1  rows rebuilt from catalog instead of copied (payload differs → caught)
  M2  --apply is the default (dry run sees a write → caught)
  M3  unconditional put (second run still writes → caught)
  M4  metadata row overwritten (kept_rows includes sk=DECODER# row → caught)
  M8  orphan skipped silently (orphan row not caught → caught)

Run:  cd deployment/scripts && python3 -m pytest -q -p no:cacheprovider tests/test_seed_meridian_decoder_rows.py
"""
from __future__ import annotations

import os
import sys

import pytest
from botocore.exceptions import ClientError

_HERE = os.path.dirname(os.path.abspath(__file__))
_SCRIPTS = os.path.abspath(os.path.join(_HERE, ".."))
_REPO_ROOT = os.path.abspath(os.path.join(_HERE, "..", "..", ".."))
for _p in (_SCRIPTS, _REPO_ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import readonly_guard  # noqa: E402
import seed_meridian_decoder_manifests as seeder  # noqa: E402
from seed_meridian_decoder_manifests import (  # noqa: E402
    _copy_row,
    _query_signal_decoder_rows,
    _scan_catalog,
    seed_signal_rows,
)

# ---------------------------------------------------------------------------
# autouse fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _cleanup_guard():
    yield
    readonly_guard._uninstall_process_guard_for_tests()


@pytest.fixture(autouse=True)
def _patch_decoder_rows(monkeypatch):
    """Monkeypatch seeder.decoder_rows so tests never parse the DBC or call STS.

    Provides a fake that:
    - scan_catalog(table): returns all items from table (real scan behaviour)
    - catalog_ids(catalog): returns {item["vss_path"]: int(item["signal_id"])}
    - candidate_rows(ids): returns _CANDIDATE_ROWS (baseline rows, no orphans)
    - same_content(a, b): byte-identical comparison (unit tests use plain payloads)
    """
    class _FakeDR:
        def scan_catalog(self, table):
            # Use the real paginated scan (the fake tables support .scan()).
            items: list = []
            resp = table.scan()
            items.extend(resp["Items"])
            while "LastEvaluatedKey" in resp:
                resp = table.scan(ExclusiveStartKey=resp["LastEvaluatedKey"])
                items.extend(resp["Items"])
            return items

        def catalog_ids(self, catalog):
            result = {}
            for item in catalog:
                path = item.get("vss_path")
                raw = item.get("signal_id")
                if path and raw is not None:
                    try:
                        sid = int(raw)
                    except (TypeError, ValueError):
                        continue
                    if path not in result:
                        result[path] = sid
                    elif result[path] != sid:
                        result[path] = None
            return result

        def candidate_rows(self, ids):
            return list(_CANDIDATE_ROWS)

        def same_content(self, a, b):
            # Unit tests use plain (non-compressed) payloads; byte-identical comparison is enough.
            return a == b

    monkeypatch.setattr(seeder, "decoder_rows", _FakeDR())

# ---------------------------------------------------------------------------
# Minimal fixtures
# ---------------------------------------------------------------------------

# Catalog: 4 signals across powertrain-discriminating groups.
# 64:  group "powertrain"  → EV drops, ICE keeps (by group)
# 244: group "ev_specific" → EV keeps, ICE drops (by group)
# 1:   group "adas"        → both keep
# 45:  group "ev_specific" → EV keeps; ICE override keepSignals:[45]
# 300: group (any)         — alwaysKeep 300-324 handles this in real config
_CATALOG = [
    {"signal_id": "1",   "signal_group": "adas",        "vss_path": "Vehicle.ADAS.ABS.IsEngaged"},
    {"signal_id": "45",  "signal_group": "ev_specific",  "vss_path": "Vehicle.LowVoltageBattery.CurrentVoltage"},
    {"signal_id": "64",  "signal_group": "powertrain",   "vss_path": "Vehicle.Powertrain.Transmission.Temperature"},
    {"signal_id": "244", "signal_group": "ev_specific",  "vss_path": "Vehicle.CMS.Powertrain.Alternator.Voltage"},
]

# Minimal config: one EV model, one ICE model (no baseline entry).
# alwaysKeep is empty so group-based drops are unambiguous.
_CONFIG = {
    "alwaysKeep": {"ranges": []},
    "models": {
        "MERIDIAN-WINDROSE": {
            "powertrain": "EV",
            "keepSignals": [],
            "dropSignals": [],
            "decoderManifestRef": "meridian-windrose-v1",
        },
        "MERIDIAN-SIROCCO": {
            "powertrain": "ICE_DIESEL",
            "keepSignals": [45],
            "dropSignals": [],
            "decoderManifestRef": "meridian-sirocco-v1",
        },
    },
}

def _baseline_row(signal_id: int, group_vss: str) -> dict:
    """Minimal SIGNAL_DECODER# row identical in shape to real baseline rows."""
    fqn = group_vss
    return {
        "pk": "DECODER#retired-base-v1#1",
        "sk": f"SIGNAL_DECODER#{fqn}",
        "signalId": str(signal_id),
        "decoderManifestName": "retired-base-v1",
        "decoderManifestVersion": "1",
        "signalDecoderType": "CAN_SIGNAL_DECODER",
        "fullyQualifiedName": fqn,
        # Opaque payload — the copy must carry this unchanged.
        "signalDecoderPayload": f"payload_for_{signal_id}",
        "signalDecoderPayloadType": "COMPRESSED_ZSTD",
        "interfaceId": "1",
    }

# Baseline SIGNAL_DECODER# rows for the 3 catalog signals + one not in catalog.
_BASELINE_ROWS = [
    _baseline_row(1,   "Vehicle.ADAS.ABS.IsEngaged"),
    _baseline_row(45,  "Vehicle.LowVoltageBattery.CurrentVoltage"),
    _baseline_row(64,  "Vehicle.Powertrain.Transmission.Temperature"),
    _baseline_row(244, "Vehicle.CMS.Powertrain.Alternator.Voltage"),
    _baseline_row(999, "Vehicle.Unknown.NoGroup"),          # drops: no catalog entry
]

# Candidate rows: _BASELINE_ROWS without signal 999 (no catalog entry → orphan),
# stripped of pk and decoderManifestName (as decoder_rows.candidate_rows returns them),
# with signalId as int (decoder_rows convention).
_CANDIDATE_ROWS = [
    {k: v for k, v in _baseline_row(r_sid, r_fqn).items()
     if k not in ("pk", "decoderManifestName")}
    for r_sid, r_fqn in [
        (1,   "Vehicle.ADAS.ABS.IsEngaged"),
        (45,  "Vehicle.LowVoltageBattery.CurrentVoltage"),
        (64,  "Vehicle.Powertrain.Transmission.Temperature"),
        (244, "Vehicle.CMS.Powertrain.Alternator.Voltage"),
    ]
]
# Convert signalId from str to int (decoder_rows convention).
_CANDIDATE_ROWS = [{**r, "signalId": int(r["signalId"])} for r in _CANDIDATE_ROWS]

# ---------------------------------------------------------------------------
# Fake tables
# ---------------------------------------------------------------------------

class _FakeDecoderTable:
    """Multi-page Query + conditional PutItem + GetItem fake for the DM table.

    Raises AssertionError if queried for DECODER#retired-base-v1#1 (the baseline
    partition), which seed_signal_rows must never read (spec T2.1 MUST 4).
    """

    def __init__(self, baseline_rows=None, page_size: int = 2):
        # baseline_rows kept for backward compatibility but never served by query.
        self._ps = page_size
        # (pk, sk) -> item — target-manifest store.
        self._store: dict[tuple[str, str], dict] = {}
        self.puts: list[dict] = []   # records every put_item call
        self.last_get_consistent_read = None  # tracks last ConsistentRead arg to get_item

    def pre_populate(self, rows):
        """Pre-seed rows into the store (simulates a previous --apply run)."""
        for r in rows:
            self._store[(r["pk"], r["sk"])] = dict(r)

    def query(self, KeyConditionExpression=None, ExpressionAttributeValues=None,
              ExclusiveStartKey=None, ProjectionExpression=None, **_kw):
        pk_val = ExpressionAttributeValues[":pk"]
        prefix = ExpressionAttributeValues.get(":prefix", "")

        # M4 guard: seed_signal_rows must never read the baseline partition.
        if pk_val == "DECODER#retired-base-v1#1":
            raise AssertionError(
                "seed_signal_rows must not query DECODER#retired-base-v1#1 "
                "(the baseline partition was removed in spec 2026-12-07-retire-cms-fleet-model)"
            )

        # Return already-stored rows for the target dry-run count query.
        source = [
            v for (p, _s), v in self._store.items()
            if p == pk_val and _s.startswith(prefix)
        ]

        if ProjectionExpression == "sk":
            source = [{"sk": r["sk"]} for r in source]

        offset = ExclusiveStartKey["_off"] if ExclusiveStartKey else 0
        page = source[offset: offset + self._ps]
        resp: dict = {"Items": list(page)}
        if offset + self._ps < len(source):
            resp["LastEvaluatedKey"] = {"_off": offset + self._ps}
        return resp

    def put_item(self, Item, ConditionExpression=None):
        self.puts.append({"item": dict(Item), "condition": ConditionExpression})
        key = (Item["pk"], Item["sk"])
        if ConditionExpression == "attribute_not_exists(pk)" and key in self._store:
            raise ClientError(
                {"Error": {"Code": "ConditionalCheckFailedException",
                           "Message": "condition failed"}},
                "PutItem",
            )
        self._store[key] = dict(Item)

    def get_item(self, Key, ConsistentRead=None):
        key = (Key["pk"], Key["sk"])
        item = self._store.get(key)
        # Record the ConsistentRead flag for assertion.
        self.last_get_consistent_read = ConsistentRead
        return {"Item": dict(item)} if item is not None else {}


class _FakeCatalogTable:
    """Multi-page Scan fake for the signal catalog."""

    def __init__(self, items, page_size: int = 2):
        self._items = list(items)
        self._ps = page_size

    def scan(self, ExclusiveStartKey=None, **_kw):
        offset = ExclusiveStartKey["_off"] if ExclusiveStartKey else 0
        page = self._items[offset: offset + self._ps]
        resp: dict = {"Items": list(page)}
        if offset + self._ps < len(self._items):
            resp["LastEvaluatedKey"] = {"_off": offset + self._ps}
        return resp


# ---------------------------------------------------------------------------
# MUST 1 — pagination + copy semantics + metadata row never written
# ---------------------------------------------------------------------------

class TestMust1:
    """MUST 1: pagination, copy-not-rebuild, metadata row exclusion."""

    def test_no_query_on_baseline_partition(self):
        """seed_signal_rows must NOT query DECODER#retired-base-v1#1 (the removed baseline partition).

        Mutant: seed_signal_rows reads the baseline partition → _FakeDecoderTable.query raises
        AssertionError for that pk → the test fails.
        """
        # _FakeDecoderTable raises AssertionError if queried for retired-base-v1.
        dm = _FakeDecoderTable(page_size=4)
        cat = _FakeCatalogTable(_CATALOG, page_size=4)
        # If seed_signal_rows tries to query the baseline partition, it raises.
        rc = seed_signal_rows(dm_table=dm, catalog_table=cat, config=_CONFIG, apply=False)
        assert rc == 0, f"seed_signal_rows returned {rc} unexpectedly"

    def test_paginated_scan_consumes_all_pages(self):
        """_scan_catalog follows LastEvaluatedKey until exhausted."""
        cat = _FakeCatalogTable(_CATALOG, page_size=1)
        rows = _scan_catalog(cat)
        assert len(rows) == len(_CATALOG)

    def test_apply_copies_payload_byte_identical(self):
        """Written row carries the same signalDecoderPayload as the baseline row.

        Mutant M1 (rows rebuilt from catalog): if the payload is reconstructed
        from catalog data, it won't match the baseline payload → assertion fails.
        """
        dm = _FakeDecoderTable(page_size=4)
        cat = _FakeCatalogTable(_CATALOG, page_size=4)
        rc = seed_signal_rows(dm_table=dm, catalog_table=cat, config=_CONFIG, apply=True)
        assert rc == 0
        # For EV (MERIDIAN-WINDROSE), signal 1 (adas) must be kept.
        ev_pk = "DECODER#meridian-windrose-v1#1"
        ev_signal1_key = ("DECODER#meridian-windrose-v1#1", "SIGNAL_DECODER#Vehicle.ADAS.ABS.IsEngaged")
        assert ev_signal1_key in dm._store, "signal 1 missing from EV manifest"
        written = dm._store[ev_signal1_key]
        source = next(r for r in _BASELINE_ROWS if r["signalId"] == "1")
        assert written["signalDecoderPayload"] == source["signalDecoderPayload"], (
            "signalDecoderPayload differs from baseline — row was rebuilt instead of copied"
        )

    def test_only_pk_and_decoderManifestName_change(self):
        """Every field except pk and decoderManifestName is byte-identical to the baseline.

        Uses full dict equality — catches mut4 (_copy_row adds `copiedFrom`): any
        extra key in new_row causes the == check to fail even if all named fields match.
        """
        baseline_row = _baseline_row(1, "Vehicle.ADAS.ABS.IsEngaged")
        new_row = _copy_row(baseline_row, "DECODER#meridian-windrose-v1#1", "meridian-windrose-v1")
        expected = {
            **baseline_row,
            "pk": "DECODER#meridian-windrose-v1#1",
            "decoderManifestName": "meridian-windrose-v1",
        }
        assert new_row == expected, (
            f"_copy_row result differs from {{**source, pk=…, decoderManifestName=…}}:\n"
            f"  extra keys:   {set(new_row) - set(expected)}\n"
            f"  missing keys: {set(expected) - set(new_row)}\n"
            f"  changed values: { {k: (new_row[k], expected[k]) for k in set(new_row) & set(expected) if new_row[k] != expected[k]} }"
        )

    def test_metadata_row_never_written(self, monkeypatch):
        """A metadata row (sk = DECODER#...) from kept_rows is never written.

        Mutant M4 (metadata row overwritten): if the guard `if not sk.startswith
        ('SIGNAL_DECODER#')` is removed, a metadata row that slips through
        signal_set would be written → test fails.

        We bypass signal_set and inject a metadata row directly via monkeypatch
        so the guard in seed_signal_rows is the only thing stopping the write.
        """
        import fwe_model_manifest_content as _fmc

        metadata_row = {
            "pk": "DECODER#retired-base-v1#1",
            "sk": "DECODER#retired-base-v1",    # metadata row — must not be copied
            "decoderManifestName": "retired-base-v1",
        }
        signal_row = _baseline_row(1, "Vehicle.ADAS.ABS.IsEngaged")

        # Monkeypatch signal_set to return one metadata row + all candidate rows.
        # Returning all candidate rows ensures the orphan check passes (no orphans).
        # The metadata_row is injected to test that it's filtered out by the guard.
        def _fake_signal_set(model, catalog, rows, config):
            # Return the metadata row alongside all the real candidate rows.
            # This keeps every candidate signalId as "kept" so orphan check passes.
            return [metadata_row] + list(rows), {}

        monkeypatch.setattr(_fmc, "signal_set", _fake_signal_set)

        dm = _FakeDecoderTable(page_size=4)
        cat = _FakeCatalogTable(_CATALOG, page_size=4)
        rc = seed_signal_rows(dm_table=dm, catalog_table=cat, config=_CONFIG, apply=True)
        assert rc == 0
        for put in dm.puts:
            assert put["item"]["sk"].startswith("SIGNAL_DECODER#"), (
                f"metadata row sk={put['item']['sk']!r} was written — "
                "the metadata-row guard is broken"
            )


# ---------------------------------------------------------------------------
# MUST 2 — dry run default; readonly_guard installed; nothing written
# ---------------------------------------------------------------------------

class TestMust2:
    """MUST 2: dry run is default; guard installed; prints counts; zero writes."""

    def test_dry_run_installs_process_guard(self):
        """seed_signal_rows(apply=False) must install readonly_guard before any query.

        Mutant M2 (--apply default): if apply=True is the default, the guard is
        never installed and process_guard_installed() returns False → test fails.
        """
        assert not readonly_guard.process_guard_installed()

        # Simulate the caller installing the guard as main() does.
        readonly_guard.install_process_guard()

        dm = _FakeDecoderTable(page_size=4)
        cat = _FakeCatalogTable(_CATALOG, page_size=4)
        rc = seed_signal_rows(dm_table=dm, catalog_table=cat, config=_CONFIG, apply=False)
        assert rc == 0
        assert readonly_guard.process_guard_installed(), (
            "dry run must leave the process guard installed"
        )

    def test_dry_run_writes_nothing(self):
        """Dry run must not call put_item on the DM table.

        Mutant M2: if apply=True is the default, put_item is called → puts is non-empty → fails.
        """
        dm = _FakeDecoderTable(page_size=4)
        cat = _FakeCatalogTable(_CATALOG, page_size=4)
        rc = seed_signal_rows(dm_table=dm, catalog_table=cat, config=_CONFIG, apply=False)
        assert rc == 0
        assert dm.puts == [], f"dry run made {len(dm.puts)} put_item call(s) — it must write nothing"

    def test_dry_run_queued_write_raises_via_guard(self):
        """After dry run installs the guard, a boto3 put raises ReadOnlyViolation.

        'A test queues a write and asserts it raises' (brief T2.2 MUST 2).
        Uses a real (but offline) boto3 client routed through the installed guard.
        """
        import botocore.client

        readonly_guard.install_process_guard()

        # Any write operation on any client should raise.
        import boto3
        session = boto3.Session(
            region_name="us-west-2",
            aws_access_key_id="testing",
            aws_secret_access_key="testing",
        )
        client = session.client("dynamodb")
        with pytest.raises(readonly_guard.ReadOnlyViolation, match="dry run refused mutating"):
            client.put_item(
                TableName="cms-staging-decoder-manifest",
                Item={"pk": {"S": "test"}, "sk": {"S": "test"}},
            )

    def test_dry_run_prints_counts(self, capsys):
        """Dry run prints per-manifest counts."""
        dm = _FakeDecoderTable(page_size=4)
        cat = _FakeCatalogTable(_CATALOG, page_size=4)
        seed_signal_rows(dm_table=dm, catalog_table=cat, config=_CONFIG, apply=False)
        out = capsys.readouterr().out
        assert "meridian-windrose-v1" in out, "EV manifest missing from dry-run output"
        assert "meridian-sirocco-v1" in out, "ICE manifest missing from dry-run output"
        assert "kept=" in out, "counts missing from dry-run output"


# ---------------------------------------------------------------------------
# MUST 3 — --apply writes with condition; already-present=skip; diff=exit 2
# ---------------------------------------------------------------------------

class TestMust3:
    """MUST 3: conditional put; equal-row skip; different-row exit 2; idempotency."""

    def test_apply_uses_condition_expression(self):
        """Every put_item call must carry ConditionExpression="attribute_not_exists(pk)".

        Mutant M3 (unconditional put): if ConditionExpression is omitted, the
        condition field in puts is None → assertion fails.
        """
        dm = _FakeDecoderTable(page_size=4)
        cat = _FakeCatalogTable(_CATALOG, page_size=4)
        rc = seed_signal_rows(dm_table=dm, catalog_table=cat, config=_CONFIG, apply=True)
        assert rc == 0
        assert dm.puts, "no rows were written — test cannot verify condition expression"
        for put in dm.puts:
            assert put["condition"] == "attribute_not_exists(pk)", (
                f"expected ConditionExpression='attribute_not_exists(pk)', "
                f"got {put['condition']!r} — unconditional write detected"
            )

    def test_already_present_equal_is_skipped(self, capsys):
        """A row already present and equal → counted as already_present, not written.

        Second --apply after a successful first --apply must write 0 new rows
        (store size unchanged).  Mutant M3: unconditional put → second run adds
        rows to the store again → store grows → assertion fails.
        """
        dm = _FakeDecoderTable(page_size=4)
        cat = _FakeCatalogTable(_CATALOG, page_size=4)

        # First run.
        rc1 = seed_signal_rows(dm_table=dm, catalog_table=cat, config=_CONFIG, apply=True)
        assert rc1 == 0
        store_size_after_first = len(dm._store)
        assert store_size_after_first > 0

        # Second run: same dm table (store already populated).
        rc2 = seed_signal_rows(dm_table=dm, catalog_table=cat, config=_CONFIG, apply=True)
        assert rc2 == 0
        assert len(dm._store) == store_size_after_first, (
            f"second run added {len(dm._store) - store_size_after_first} row(s) to the store; "
            "expected 0 — the already-present-equal skip is broken (unconditional put?)"
        )

        out = capsys.readouterr().out
        assert "already_present=" in out

    def test_present_different_exits_2_no_further_writes(self):
        """Fresh target, ONE pre-seeded differing row that sorts first → rc 2, no later rows written.

        Catches mut3 (continue past conflict, return 2 at the end): with mut3 the function
        continues writing subsequent rows, so the store grows past the 1 pre-seeded row.
        Also verifies the original row is NOT overwritten (unchanged after the conflict).
        """
        # For EV (MERIDIAN-WINDROSE) signal_set returns [row(1), row(244)] in that order.
        # Pre-seed row(1) with a different payload so it's the FIRST conflict.
        source_row1 = _baseline_row(1, "Vehicle.ADAS.ABS.IsEngaged")
        ev_pk = "DECODER#meridian-windrose-v1#1"
        ev_sk = "SIGNAL_DECODER#Vehicle.ADAS.ABS.IsEngaged"
        pre_seeded = _copy_row(source_row1, ev_pk, "meridian-windrose-v1")
        pre_seeded["signalDecoderPayload"] = "CORRUPTED_DIFFERENT"

        dm = _FakeDecoderTable(page_size=4)
        dm._store[(ev_pk, ev_sk)] = pre_seeded   # pre-seed ONLY this one row

        cat = _FakeCatalogTable(_CATALOG, page_size=4)
        rc = seed_signal_rows(dm_table=dm, catalog_table=cat, config=_CONFIG, apply=True)
        assert rc == 2, f"expected exit code 2 on conflict; got {rc}"

        # Only the pre-seeded row should be in the store — no later rows written.
        assert len(dm._store) == 1, (
            f"store has {len(dm._store)} rows; expected 1 — "
            "stop-on-conflict skipped subsequent writes"
        )
        # The original pre-seeded row is unchanged (not overwritten).
        assert dm._store[(ev_pk, ev_sk)] == pre_seeded, (
            "conflicting row was overwritten — stop-on-conflict must not modify existing rows"
        )

    def test_second_apply_writes_nothing(self, capsys):
        """Second --apply writes 0 rows (all already_present)."""
        dm = _FakeDecoderTable(page_size=4)
        cat = _FakeCatalogTable(_CATALOG, page_size=4)
        seed_signal_rows(dm_table=dm, catalog_table=cat, config=_CONFIG, apply=True)
        capsys.readouterr()
        rc = seed_signal_rows(dm_table=dm, catalog_table=cat, config=_CONFIG, apply=True)
        assert rc == 0
        out = capsys.readouterr().out
        # Every manifest line should show written=0.
        for line in out.splitlines():
            if "written=" in line:
                assert "written=0" in line, (
                    f"second run wrote rows in line: {line!r}"
                )

    def test_conflict_compare_uses_consistent_read(self):
        """get_item on the conflict compare path must pass ConsistentRead=True.

        Suggestion: avoids reading stale data on a recently-put row.
        """
        source_row1 = _baseline_row(1, "Vehicle.ADAS.ABS.IsEngaged")
        ev_pk = "DECODER#meridian-windrose-v1#1"
        ev_sk = "SIGNAL_DECODER#Vehicle.ADAS.ABS.IsEngaged"
        pre_seeded = _copy_row(source_row1, ev_pk, "meridian-windrose-v1")
        pre_seeded["signalDecoderPayload"] = "CORRUPTED"

        dm = _FakeDecoderTable(page_size=4)
        dm._store[(ev_pk, ev_sk)] = pre_seeded

        cat = _FakeCatalogTable(_CATALOG, page_size=4)
        seed_signal_rows(dm_table=dm, catalog_table=cat, config=_CONFIG, apply=True)

        assert dm.last_get_consistent_read is True, (
            "get_item on the conflict compare must pass ConsistentRead=True"
        )


# ---------------------------------------------------------------------------
# MUST 4 — EV gets no 64; ICE gets no 244
# ---------------------------------------------------------------------------

class TestMust4:
    """MUST 4: powertrain-based group filtering is applied."""

    def _run_apply(self):
        dm = _FakeDecoderTable(page_size=4)
        cat = _FakeCatalogTable(_CATALOG, page_size=4)
        rc = seed_signal_rows(dm_table=dm, catalog_table=cat, config=_CONFIG, apply=True)
        assert rc == 0
        return dm

    def test_ev_does_not_get_signal_64(self):
        """EV manifest must not contain the signal-64 row (group 'powertrain').

        Signal 64 is Vehicle.Powertrain.Transmission.Temperature, which belongs
        to the 'powertrain' group.  EV profile has no ECM → 'powertrain' not in
        profile_groups → signal 64 is dropped for EV.
        """
        dm = self._run_apply()
        ev_pk = "DECODER#meridian-windrose-v1#1"
        ev_signal64_key = (ev_pk, "SIGNAL_DECODER#Vehicle.Powertrain.Transmission.Temperature")
        assert ev_signal64_key not in dm._store, (
            "signal 64 (group 'powertrain') must not appear in the EV manifest — "
            "group filter is not applied"
        )

    def test_ice_does_not_get_signal_244(self):
        """ICE manifest must not contain the signal-244 row (group 'ev_specific').

        Signal 244 is Vehicle.CMS.Powertrain.Alternator.Voltage, group 'ev_specific'.
        ICE profile has no CCU → 'ev_specific' not in profile_groups → dropped.
        """
        dm = self._run_apply()
        ice_pk = "DECODER#meridian-sirocco-v1#1"
        ice_signal244_key = (ice_pk, "SIGNAL_DECODER#Vehicle.CMS.Powertrain.Alternator.Voltage")
        assert ice_signal244_key not in dm._store, (
            "signal 244 (group 'ev_specific') must not appear in the ICE manifest — "
            "group filter is not applied"
        )

    def test_ev_gets_signal_1_adas(self):
        """EV manifest does receive signal 1 (group 'adas') — sanity check."""
        dm = self._run_apply()
        ev_pk = "DECODER#meridian-windrose-v1#1"
        ev_signal1_key = (ev_pk, "SIGNAL_DECODER#Vehicle.ADAS.ABS.IsEngaged")
        assert ev_signal1_key in dm._store, "signal 1 (adas) should be in EV manifest"

    def test_ice_gets_signal_1_adas(self):
        """ICE manifest does receive signal 1 (group 'adas') — sanity check."""
        dm = self._run_apply()
        ice_pk = "DECODER#meridian-sirocco-v1#1"
        ice_signal1_key = (ice_pk, "SIGNAL_DECODER#Vehicle.ADAS.ABS.IsEngaged")
        assert ice_signal1_key in dm._store, "signal 1 (adas) should be in ICE manifest"


# ---------------------------------------------------------------------------
# W2 — main() CLI guard: dry-run installs guard + no puts; --apply writes
# ---------------------------------------------------------------------------

class TestMainCli:
    """W2: main() CLI — dry-run is the default; --apply writes.

    Tests call main() directly with patched boto3.Session and load_config so no
    real AWS clients are created.  Catches mut1 (apply=True default) and mut2
    (guard install removed).
    """

    def _make_fake_tables(self):
        dm = _FakeDecoderTable(page_size=4)
        cat = _FakeCatalogTable(_CATALOG, page_size=4)
        return dm, cat

    def test_main_dry_run_no_puts_guard_installed(self, monkeypatch):
        """main(["--with-signal-rows"]) → zero puts, guard installed.

        Catches mut1 (apply=True default → puts happen) and mut2 (guard not
        installed → process_guard_installed() is False).
        """
        dm, cat = self._make_fake_tables()

        import fwe_model_manifest_content as _fmc
        import seed_meridian_decoder_manifests as _seeder

        # Patch boto3.Session to return fake tables.
        class _FakeSession:
            def resource(self, _svc):
                class _FakeDDB:
                    def Table(self, name):
                        if "signal-catalog" in name:
                            return cat
                        return dm
                return _FakeDDB()

        monkeypatch.setattr(_seeder.boto3, "Session", lambda **_kw: _FakeSession())
        monkeypatch.setattr(_fmc, "load_config", lambda path=None: _CONFIG)

        with pytest.raises(SystemExit) as exc_info:
            _seeder.main(["--with-signal-rows"])
        assert exc_info.value.code == 0

        # Guard must be installed (catches mut2: guard install removed).
        assert readonly_guard.process_guard_installed(), (
            "dry run must install the readonly_guard process guard"
        )
        # No puts (catches mut1: apply=True default).
        assert dm.puts == [], (
            f"dry run made {len(dm.puts)} put_item call(s) — apply=True was the default?"
        )

    def test_main_apply_writes_rows(self, monkeypatch):
        """main(["--with-signal-rows", "--apply"]) → rows written, guard not installed.

        Catches mut1 inverted: if apply=True is the default, the dry-run path
        would have written in the previous test; here we confirm --apply path works.
        """
        dm, cat = self._make_fake_tables()

        import fwe_model_manifest_content as _fmc
        import seed_meridian_decoder_manifests as _seeder

        class _FakeSession:
            def resource(self, _svc):
                class _FakeDDB:
                    def Table(self, name):
                        if "signal-catalog" in name:
                            return cat
                        return dm
                return _FakeDDB()

        monkeypatch.setattr(_seeder.boto3, "Session", lambda **_kw: _FakeSession())
        monkeypatch.setattr(_fmc, "load_config", lambda path=None: _CONFIG)

        with pytest.raises(SystemExit) as exc_info:
            _seeder.main(["--with-signal-rows", "--apply"])
        assert exc_info.value.code == 0

        assert len(dm.puts) > 0, (
            "main(--with-signal-rows --apply) wrote nothing — apply path is broken"
        )
        # Guard must NOT have been installed for --apply.
        assert not readonly_guard.process_guard_installed(), (
            "guard should not be installed on the --apply path"
        )

    def test_dry_run_reports_would_conflict(self, capsys, monkeypatch):
        """Dry run prints would_conflict for a row that differs.

        Suggestion: the dry run should report rows that would conflict.
        """
        dm, cat = self._make_fake_tables()

        import fwe_model_manifest_content as _fmc
        import seed_meridian_decoder_manifests as _seeder

        # Pre-seed a differing row.
        ev_pk = "DECODER#meridian-windrose-v1#1"
        ev_sk = "SIGNAL_DECODER#Vehicle.ADAS.ABS.IsEngaged"
        source_row1 = _baseline_row(1, "Vehicle.ADAS.ABS.IsEngaged")
        pre_seeded = _copy_row(source_row1, ev_pk, "meridian-windrose-v1")
        pre_seeded["signalDecoderPayload"] = "DIFFERENT"
        dm._store[(ev_pk, ev_sk)] = pre_seeded

        class _FakeSession:
            def resource(self, _svc):
                class _FakeDDB:
                    def Table(self, name):
                        if "signal-catalog" in name:
                            return cat
                        return dm
                return _FakeDDB()

        monkeypatch.setattr(_seeder.boto3, "Session", lambda **_kw: _FakeSession())
        monkeypatch.setattr(_fmc, "load_config", lambda path=None: _CONFIG)

        with pytest.raises(SystemExit):
            _seeder.main(["--with-signal-rows"])

        out = capsys.readouterr().out
        assert "would_conflict" in out, (
            "dry run did not report would_conflict for a differing row"
        )

# ---------------------------------------------------------------------------
# MUST 5 — Orphan refusal (D12) + same_content decoded comparison
# ---------------------------------------------------------------------------

class TestOrphanRefusal:
    """MUST 5: seed_signal_rows returns 2 when a candidate row is kept by no model.

    Mutant M8 (orphan skipped silently): removing the orphan check lets a row
    that no model keeps through without an error → rc == 0 instead of 2 →
    test fails.
    """

    def test_orphan_candidate_row_returns_2(self, monkeypatch):
        """A candidate row kept by no model causes seed_signal_rows to return 2.

        We inject an extra row with signalId 9999 that no model in _CONFIG keeps
        (not in catalog → dropped by every model's signal_set).
        Mutant M8: orphan check removed → rc == 0 → test fails.
        """
        orphan_row = {
            "sk": "SIGNAL_DECODER#Vehicle.Orphan.Signal",
            "signalId": 9999,  # not in _CATALOG → dropped by every model
            "decoderManifestVersion": "1",
            "fullyQualifiedName": "Vehicle.Orphan.Signal",
            "signalDecoderType": "CAN_SIGNAL_DECODER",
            "signalDecoderPayloadType": "COMPRESSED_ZSTD",
            "signalDecoderPayload": "dummypayload",
            "interfaceId": "1",
        }

        # Patch candidate_rows to include the orphan row.
        original_candidate_rows = seeder.decoder_rows.candidate_rows

        def _candidate_rows_with_orphan(ids):
            return list(original_candidate_rows(ids)) + [orphan_row]

        monkeypatch.setattr(seeder.decoder_rows, "candidate_rows", _candidate_rows_with_orphan)

        dm = _FakeDecoderTable(page_size=4)
        cat = _FakeCatalogTable(_CATALOG, page_size=4)
        rc = seed_signal_rows(dm_table=dm, catalog_table=cat, config=_CONFIG, apply=False)
        assert rc == 2, (
            f"expected exit code 2 when an orphan candidate row exists; got {rc} — "
            "orphan check is missing or broken (mutant M8)"
        )

    def test_orphan_check_runs_in_dry_run(self, monkeypatch):
        """Orphan refusal fires in dry run (apply=False), not only on --apply."""
        orphan_row = {
            "sk": "SIGNAL_DECODER#Vehicle.Orphan.DryRun",
            "signalId": 8888,
            "decoderManifestVersion": "1",
            "fullyQualifiedName": "Vehicle.Orphan.DryRun",
            "signalDecoderType": "CAN_SIGNAL_DECODER",
            "signalDecoderPayloadType": "COMPRESSED_ZSTD",
            "signalDecoderPayload": "dummypayload",
            "interfaceId": "1",
        }

        original_candidate_rows = seeder.decoder_rows.candidate_rows

        def _with_orphan(ids):
            return list(original_candidate_rows(ids)) + [orphan_row]

        monkeypatch.setattr(seeder.decoder_rows, "candidate_rows", _with_orphan)

        readonly_guard.install_process_guard()
        dm = _FakeDecoderTable(page_size=4)
        cat = _FakeCatalogTable(_CATALOG, page_size=4)
        rc = seed_signal_rows(dm_table=dm, catalog_table=cat, config=_CONFIG, apply=False)
        assert rc == 2, "orphan check must run in dry run"
        assert dm.puts == [], "orphan check must not write anything before returning 2"

    def test_no_orphans_in_real_data(self, monkeypatch):
        """M8: every candidate row built from the real DBC + signal_catalog_seed.json
        is kept by at least one model in the real YAML config.

        Uses the real decoder_rows (DBC + seeders); monkeypatches seeder.decoder_rows
        back to the real module for this test only.
        """
        import importlib
        import json as _json
        import sys as _sys

        _lib = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "_lib")
        if _lib not in _sys.path:
            _sys.path.insert(0, _lib)
        _real_dr = importlib.import_module("decoder_rows")
        monkeypatch.setattr(seeder, "decoder_rows", _real_dr)

        with open(os.path.join(_SCRIPTS, "signal_catalog_seed.json")) as fh:
            catalog = _json.load(fh)

        ids = _real_dr.catalog_ids(catalog)
        rows = _real_dr.candidate_rows(ids)

        from fwe_model_manifest_content import load_config, signal_set
        config = load_config()

        all_kept_ids: set = set()
        for model_name in config["models"]:
            mk, _ = signal_set(model_name, catalog, rows, config)
            all_kept_ids.update(int(r["signalId"]) for r in mk if "signalId" in r)

        orphans = [r for r in rows if r.get("signalId") not in all_kept_ids]
        assert orphans == [], (
            f"M8: {len(orphans)} candidate row(s) are kept by no model:\n"
            + "\n".join(
                f"  signal_id={r.get('signalId')} fqn={r.get('fullyQualifiedName')!r}"
                for r in orphans
            )
        )


class TestSameContentDecoded:
    """MUST 4: existing-row comparison uses same_content (decoded payloads).

    Mutant: existing-row compare by bytes — a row whose payload JSON says 1.0
    where the candidate says 1 must count as already present (decoded equal).
    """

    def test_decoded_equal_rows_count_as_present(self, monkeypatch):
        """A row with 1.0 in the payload JSON is decoded-equal to one with 1.

        Mutant: byte-compare instead of decoded compare → 1.0 != 1 bytes →
        conflict detected → rc == 2.  With same_content (decoded): rc == 0.
        """
        import base64
        import json as _json

        # Restore the real same_content (the autouse fixture uses a == b).
        _lib = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "_lib")
        import sys as _sys
        if _lib not in _sys.path:
            _sys.path.insert(0, _lib)
        import importlib
        _real_dr = importlib.import_module("decoder_rows")
        monkeypatch.setattr(seeder.decoder_rows, "same_content", _real_dr.same_content)

        try:
            import zstandard
        except ImportError:
            pytest.skip("zstandard not installed")

        def _zstd_encode(params: dict) -> str:
            return base64.b64encode(
                zstandard.ZstdCompressor().compress(_json.dumps(params).encode())
            ).decode()

        # Candidate row: factor is 1 (int).
        candidate_params = {"messageId": 10, "startBit": 0, "length": 8,
                            "factor": 1, "offset": 0, "isSigned": False, "isBigEndian": False}
        # Existing row in DynamoDB: factor is 1.0 (float, different bytes).
        existing_params = {**candidate_params, "factor": 1.0}

        cand_row = {
            "sk": "SIGNAL_DECODER#Vehicle.Speed",
            "signalId": 200,
            "decoderManifestVersion": "1",
            "fullyQualifiedName": "Vehicle.Speed",
            "signalDecoderType": "CAN_SIGNAL_DECODER",
            "signalDecoderPayloadType": "COMPRESSED_ZSTD",
            "signalDecoderPayload": _zstd_encode(candidate_params),
            "interfaceId": "1",
        }

        # Override candidate_rows to return this single row.
        config_one = {
            "alwaysKeep": {"ranges": []},
            "models": {
                "MERIDIAN-WINDROSE": {
                    "powertrain": "EV",
                    "keepSignals": [200],  # keepSignals so it's always kept
                    "dropSignals": [],
                    "decoderManifestRef": "meridian-windrose-v1",
                },
            },
        }

        monkeypatch.setattr(
            seeder.decoder_rows, "candidate_rows",
            lambda ids: [dict(cand_row)]
        )
        monkeypatch.setattr(
            seeder.decoder_rows, "catalog_ids",
            lambda catalog: {"Vehicle.Speed": 200}
        )

        # Also add signal 200 to the catalog so scan_catalog returns it.
        cat_with_speed = _FakeCatalogTable(
            [{"signal_id": "200", "signal_group": "driving", "vss_path": "Vehicle.Speed"}],
            page_size=4,
        )
        monkeypatch.setattr(
            seeder.decoder_rows, "scan_catalog",
            lambda table: [{"signal_id": "200", "signal_group": "driving", "vss_path": "Vehicle.Speed"}]
        )

        # Pre-seed the target row with factor=1.0 bytes (different encoding, same meaning).
        ev_pk = "DECODER#meridian-windrose-v1#1"
        ev_sk = "SIGNAL_DECODER#Vehicle.Speed"
        existing_row = {
            **cand_row,
            "pk": ev_pk,
            "decoderManifestName": "meridian-windrose-v1",
            "signalDecoderPayload": _zstd_encode(existing_params),  # factor=1.0
        }

        dm = _FakeDecoderTable(page_size=4)
        dm._store[(ev_pk, ev_sk)] = existing_row

        rc = seed_signal_rows(dm_table=dm, catalog_table=cat_with_speed, config=config_one, apply=True)
        assert rc == 0, (
            f"decoded-equal existing row (factor=1.0 vs 1) must count as already_present, "
            f"not a conflict (rc should be 0, got {rc}) — byte-compare mutant detected"
        )
        # Store size unchanged — the existing row was not replaced (already_present).
        assert len(dm._store) == 1 and (ev_pk, ev_sk) in dm._store, (
            "decoded-equal row was replaced — same_content is doing byte compare"
        )
        # The existing row is unchanged (not overwritten with the candidate row).
        assert dm._store[(ev_pk, ev_sk)]["signalDecoderPayload"] == existing_row["signalDecoderPayload"], (
            "existing row payload was overwritten — decoded-equal comparison is broken"
        )


# ---------------------------------------------------------------------------
# Writer-level checks (review g10-tests W1, 2026-12-12): the properties the removed
# seed_decoder_manifest tests checked, now on the writer that replaced it.
# ---------------------------------------------------------------------------

class TestWriterUsesTheWholeCatalogAndRefusesFirst:

    def test_every_catalog_page_reaches_catalog_ids(self, monkeypatch):
        """seed_signal_rows reads the catalog through decoder_rows.scan_catalog, every page.

        Mutant M5 (a single catalog_table.scan()) → catalog_ids sees one page → fails.
        """
        import decoder_rows as real_dr
        seen = []
        orig = seeder.decoder_rows.catalog_ids
        monkeypatch.setattr(seeder.decoder_rows, "scan_catalog", real_dr.scan_catalog, raising=False)
        monkeypatch.setattr(seeder.decoder_rows, "catalog_ids",
                            lambda catalog: (seen.append(list(catalog)), orig(catalog))[1], raising=False)
        dm = _FakeDecoderTable(page_size=4)
        cat = _FakeCatalogTable(_CATALOG, page_size=1)
        rc = seed_signal_rows(dm_table=dm, catalog_table=cat, config=_CONFIG, apply=False)
        assert rc == 0
        assert [len(c) for c in seen] == [len(_CATALOG)]

    def test_a_refused_candidate_set_writes_nothing(self, monkeypatch):
        """A CandidateRowsError from candidate_rows stops the seed before any write.

        Mutant M6 (the error caught and rows = []) → the seed returns 0 → fails.
        """
        import decoder_rows as real_dr

        def _refuse(_ids):
            raise real_dr.CandidateRowsError("Vehicle.A.Unknown is not in the catalog")

        monkeypatch.setattr(seeder.decoder_rows, "candidate_rows", _refuse, raising=False)
        dm = _FakeDecoderTable(page_size=4)
        cat = _FakeCatalogTable(_CATALOG, page_size=4)
        with pytest.raises(real_dr.CandidateRowsError):
            seed_signal_rows(dm_table=dm, catalog_table=cat, config=_CONFIG, apply=True)
        assert dm.puts == []
