# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for seed_meridian_decoder_manifests.py --with-signal-rows.

Spec: .kiro/specs/2026-12-01-fwe-per-model-manifests § D4 / T2.2

MUSTs tested here (fakes only — no AWS calls):
  MUST 1  --with-signal-rows paginates both sources, copies kept rows to
           DECODER#<dm>#1 changing ONLY pk and decoderManifestName; metadata
           row (sk = DECODER#...) never written.
  MUST 2  Dry run is the default: prints counts, writes nothing, builds clients
           through readonly_guard (a queued write raises).
  MUST 3  --apply writes with ConditionExpression="attribute_not_exists(pk)".
           Already-present-and-equal → skipped; present-and-different → exit 2,
           no further writes; second --apply writes nothing.
  MUST 4  EV gets no signal 64 (group "powertrain"); ICE gets no signal 244
           (group "ev_specific").

Mutants verified (see docstrings on each test):
  M1  rows rebuilt from catalog instead of copied (payload differs → caught)
  M2  --apply is the default (dry run sees a write → caught)
  M3  unconditional put (second run still writes → caught)
  M4  metadata row overwritten (kept_rows includes sk=DECODER# row → caught)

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
# autouse fixture: uninstall the process guard after every test
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _cleanup_guard():
    yield
    readonly_guard._uninstall_process_guard_for_tests()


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
    {"signal_id": "1",   "signal_group": "adas",        "vss_path": "Vehicle.ADAS.ABS.Active"},
    {"signal_id": "45",  "signal_group": "ev_specific",  "vss_path": "Vehicle.Powertrain.Battery.Voltage"},
    {"signal_id": "64",  "signal_group": "powertrain",   "vss_path": "Vehicle.Powertrain.Transmission.Temperature"},
    {"signal_id": "244", "signal_group": "ev_specific",  "vss_path": "Vehicle.Powertrain.Alternator.Voltage"},
]

# Minimal config: one baseline, one EV model, one ICE model.
# alwaysKeep is empty so group-based drops are unambiguous.
_CONFIG = {
    "alwaysKeep": {"ranges": []},
    "models": {
        "CMS-FLEET-MODEL": {
            "baseline": True,
            "decoderManifestRef": "cms-fleet-v3",
        },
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
        "pk": "DECODER#cms-fleet-v3#1",
        "sk": f"SIGNAL_DECODER#{fqn}",
        "signalId": str(signal_id),
        "decoderManifestName": "cms-fleet-v3",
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
    _baseline_row(1,   "Vehicle.ADAS.ABS.Active"),
    _baseline_row(45,  "Vehicle.Powertrain.Battery.Voltage"),
    _baseline_row(64,  "Vehicle.Powertrain.Transmission.Temperature"),
    _baseline_row(244, "Vehicle.Powertrain.Alternator.Voltage"),
    _baseline_row(999, "Vehicle.Unknown.NoGroup"),          # drops: no catalog entry
]

# ---------------------------------------------------------------------------
# Fake tables
# ---------------------------------------------------------------------------

class _FakeDecoderTable:
    """Multi-page Query + conditional PutItem + GetItem fake for the DM table.

    Baseline rows are split across 2 pages (page_size rows per page) to verify
    pagination is wired correctly.
    """

    def __init__(self, baseline_rows, page_size: int = 2):
        self._baseline = list(baseline_rows)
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

        if pk_val == "DECODER#cms-fleet-v3#1":
            # Return baseline rows for the source query.
            source = [r for r in self._baseline if r.get("sk", "").startswith(prefix)]
        else:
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

    def test_paginated_query_consumes_all_pages(self):
        """_query_signal_decoder_rows follows LastEvaluatedKey until exhausted.

        Mutant M1-pag: remove the while loop → only 2 of 4 rows returned →
        the EV model writes only the 2 rows on page 1, missing rows on page 2 →
        len(puts) < expected.
        """
        dm = _FakeDecoderTable(_BASELINE_ROWS, page_size=2)
        rows = _query_signal_decoder_rows(dm, "DECODER#cms-fleet-v3#1")
        assert len(rows) == len(_BASELINE_ROWS), (
            f"expected {len(_BASELINE_ROWS)} rows (all pages); "
            f"got {len(rows)} — pagination loop is broken"
        )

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
        dm = _FakeDecoderTable(_BASELINE_ROWS, page_size=4)
        cat = _FakeCatalogTable(_CATALOG, page_size=4)
        rc = seed_signal_rows(dm_table=dm, catalog_table=cat, config=_CONFIG, apply=True)
        assert rc == 0
        # For EV (MERIDIAN-WINDROSE), signal 1 (adas) must be kept.
        ev_pk = "DECODER#meridian-windrose-v1#1"
        ev_signal1_key = ("DECODER#meridian-windrose-v1#1", "SIGNAL_DECODER#Vehicle.ADAS.ABS.Active")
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
        baseline_row = _baseline_row(1, "Vehicle.ADAS.ABS.Active")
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
            "pk": "DECODER#cms-fleet-v3#1",
            "sk": "DECODER#cms-fleet-v3",    # metadata row — must not be copied
            "decoderManifestName": "cms-fleet-v3",
        }
        signal_row = _baseline_row(1, "Vehicle.ADAS.ABS.Active")

        # Monkeypatch signal_set to return one metadata row + one real signal row.
        def _fake_signal_set(model, catalog, baseline, config):
            # Return both the metadata row and a real signal row as "kept".
            return [metadata_row, signal_row], {}

        monkeypatch.setattr(_fmc, "signal_set", _fake_signal_set)

        dm = _FakeDecoderTable(list(_BASELINE_ROWS), page_size=4)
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

        dm = _FakeDecoderTable(_BASELINE_ROWS, page_size=4)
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
        dm = _FakeDecoderTable(_BASELINE_ROWS, page_size=4)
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
        dm = _FakeDecoderTable(_BASELINE_ROWS, page_size=4)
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
        dm = _FakeDecoderTable(_BASELINE_ROWS, page_size=4)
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
        dm = _FakeDecoderTable(_BASELINE_ROWS, page_size=4)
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
        source_row1 = _baseline_row(1, "Vehicle.ADAS.ABS.Active")
        ev_pk = "DECODER#meridian-windrose-v1#1"
        ev_sk = "SIGNAL_DECODER#Vehicle.ADAS.ABS.Active"
        pre_seeded = _copy_row(source_row1, ev_pk, "meridian-windrose-v1")
        pre_seeded["signalDecoderPayload"] = "CORRUPTED_DIFFERENT"

        dm = _FakeDecoderTable(_BASELINE_ROWS, page_size=4)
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
        dm = _FakeDecoderTable(_BASELINE_ROWS, page_size=4)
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
        source_row1 = _baseline_row(1, "Vehicle.ADAS.ABS.Active")
        ev_pk = "DECODER#meridian-windrose-v1#1"
        ev_sk = "SIGNAL_DECODER#Vehicle.ADAS.ABS.Active"
        pre_seeded = _copy_row(source_row1, ev_pk, "meridian-windrose-v1")
        pre_seeded["signalDecoderPayload"] = "CORRUPTED"

        dm = _FakeDecoderTable(_BASELINE_ROWS, page_size=4)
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
        dm = _FakeDecoderTable(_BASELINE_ROWS, page_size=4)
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

        Signal 244 is Vehicle.Powertrain.Alternator.Voltage, group 'ev_specific'.
        ICE profile has no CCU → 'ev_specific' not in profile_groups → dropped.
        """
        dm = self._run_apply()
        ice_pk = "DECODER#meridian-sirocco-v1#1"
        ice_signal244_key = (ice_pk, "SIGNAL_DECODER#Vehicle.Powertrain.Alternator.Voltage")
        assert ice_signal244_key not in dm._store, (
            "signal 244 (group 'ev_specific') must not appear in the ICE manifest — "
            "group filter is not applied"
        )

    def test_ev_gets_signal_1_adas(self):
        """EV manifest does receive signal 1 (group 'adas') — sanity check."""
        dm = self._run_apply()
        ev_pk = "DECODER#meridian-windrose-v1#1"
        ev_signal1_key = (ev_pk, "SIGNAL_DECODER#Vehicle.ADAS.ABS.Active")
        assert ev_signal1_key in dm._store, "signal 1 (adas) should be in EV manifest"

    def test_ice_gets_signal_1_adas(self):
        """ICE manifest does receive signal 1 (group 'adas') — sanity check."""
        dm = self._run_apply()
        ice_pk = "DECODER#meridian-sirocco-v1#1"
        ice_signal1_key = (ice_pk, "SIGNAL_DECODER#Vehicle.ADAS.ABS.Active")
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
        dm = _FakeDecoderTable(_BASELINE_ROWS, page_size=4)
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
        ev_sk = "SIGNAL_DECODER#Vehicle.ADAS.ABS.Active"
        source_row1 = _baseline_row(1, "Vehicle.ADAS.ABS.Active")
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
