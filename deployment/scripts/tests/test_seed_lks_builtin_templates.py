# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for seed_lks_builtin_templates.py (spec T2.5).

All tests run offline (no real AWS calls).  Tests that exercise main() use
monkeypatching to inject fake tables into run(); tests that exercise run()
directly pass fake tables via the ``_tables`` keyword argument.

Coverage:
  - Dry run makes zero writes; guard is installed before first client.
  - Catalog refusals: unknown signal, string-typed signal.
  - Each refusal test has a must-succeed control (same config with the bad
    signal replaced) to prove the check is specific, not always-fail.
  - Manifest check: missing signal refuses; missing CURRENT_BUILD warns, does
    not refuse.
  - Idempotence: second apply with identical content prints "unchanged",
    writes nothing.
  - Content change with new signals → update + contentUpdatedAt bumped.

Mutant table (each mutant must cause exactly one test to fail):
  M1  String type accepted (skip data_type=="string" check)
      → test_refusal_string_type FAILS
  M2  Write before manifest check (phase 4 moved before phase 3)
      → test_manifest_missing_signal_refuses FAILS
  M3  Dry run writes (remove `if apply` guard in _seed_template)
      → test_dry_run_zero_writes_guard_before_client FAILS
  M4  unchanged rewritten anyway (remove _same_content early-return)
      → test_idempotence_second_apply_unchanged FAILS
  M5  Missing CURRENT_BUILD treated as refusal (return error instead of warning)
      → test_manifest_missing_current_build_warns_not_refuses FAILS
  M6  Every string-typed ID exempted (VSS 6.1 value maps, spec 2026-12-07 U3b)
      → test_refusal_string_type, test_value_map_string_id_accepted (217 leg) FAIL
  M7  Value-map exemption removed
      → test_value_map_string_id_accepted (140 leg) FAILS
"""
from __future__ import annotations

import json
import sys
import os
from decimal import Decimal
from pathlib import Path

import boto3
import pytest

# ── import path setup ─────────────────────────────────────────────────────────
# conftest.py (in this directory) already adds services/ and the repo root to
# sys.path.  We also need the scripts directory on the path so the script can
# import its sibling modules (readonly_guard).
_HERE = Path(__file__).resolve().parent
_SCRIPTS = _HERE.parent
for _p in (str(_SCRIPTS), str(_HERE)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import readonly_guard  # noqa: E402
import seed_lks_builtin_templates as smod  # noqa: E402
from _shared import lks_items as li  # noqa: E402


# ── Minimal fixtures shared across tests ──────────────────────────────────────

_T1 = "2026-12-01T10:00:00+00:00"
_T2 = "2026-12-01T12:00:00+00:00"

# Two signals that are numeric (non-string) — used as the "good" catalog entries.
_SIG_A = 10
_SIG_B = 20
_SIG_C = 30  # used in a second template / for content-change tests

_MINIMAL_CATALOG: dict[int, dict] = {
    _SIG_A: {"signal_id": str(_SIG_A), "data_type": "float",   "vss_path": "V.Speed"},
    _SIG_B: {"signal_id": str(_SIG_B), "data_type": "boolean", "vss_path": "V.IgnitionOn"},
    _SIG_C: {"signal_id": str(_SIG_C), "data_type": "integer", "vss_path": "V.Gear"},
    99:     {"signal_id": "99",         "data_type": "string",  "vss_path": "V.SoftwareVersion"},
}

_MANIFEST_NAME = "cms-fleet-v3"
_MANIFEST_SIGNAL_IDS: set[int] = {_SIG_A, _SIG_B, _SIG_C}

_ONE_TEMPLATE_CONFIG = {
    "settings": {},
    "builtInTemplates": [
        {
            "name": "vehicle-status",
            "description": "Speed and ignition.",
            "signalIds": [_SIG_A, _SIG_B],
            "defaultStrategy": {"periodic": {"periodMs": 5000}},
        }
    ],
}

_TWO_TEMPLATE_CONFIG = {
    "settings": {},
    "builtInTemplates": [
        {
            "name": "vehicle-status",
            "description": "Speed and ignition.",
            "signalIds": [_SIG_A, _SIG_B],
            "defaultStrategy": {"periodic": {"periodMs": 5000}},
        },
        {
            "name": "vehicle-location",
            "description": "Location only.",
            "signalIds": [_SIG_C],
            "defaultStrategy": {"periodic": {"periodMs": 5000}},
        },
    ],
}


# ── Fake DynamoDB table ────────────────────────────────────────────────────────

class _FakeTable:
    """In-memory stand-in for a boto3 ``Table`` resource object.

    Tracks ``put_item`` calls for assertion.  Keyed by (pk, sk).
    """

    def __init__(self, items: list[dict] | None = None) -> None:
        # Stored items: keyed by (pk_value, sk_value)
        self._store: dict[tuple[str, str], dict] = {}
        self.put_calls: list[dict] = []
        for item in items or []:
            self._store_item(item)

    def _store_item(self, item: dict) -> None:
        pk_val = item[li.TEMPLATES_PK]
        sk_val = item[li.TEMPLATES_SK]
        self._store[(pk_val, sk_val)] = dict(item)

    def get_item(self, Key: dict, **_kwargs) -> dict:  # noqa: N803
        pk_val = Key[li.TEMPLATES_PK]
        sk_val = Key[li.TEMPLATES_SK]
        item = self._store.get((pk_val, sk_val))
        return {"Item": item} if item is not None else {}

    def put_item(self, Item: dict, **_kwargs) -> dict:  # noqa: N803
        self.put_calls.append(dict(Item))
        self._store_item(Item)
        return {}

    def all_items(self) -> list[dict]:
        return list(self._store.values())


class _FakeDecoderTable:
    """Fake decoder-manifest table.  Uses (pk, sk) as the composite key."""

    def __init__(self, items: list[dict] | None = None) -> None:
        self._store: dict[tuple[str, str], dict] = {}
        for item in items or []:
            self._store[(item["pk"], item["sk"])] = dict(item)

    def get_item(self, Key: dict, **_kwargs) -> dict:  # noqa: N803
        pk_val = Key["pk"]
        sk_val = Key["sk"]
        item = self._store.get((pk_val, sk_val))
        return {"Item": item} if item is not None else {}


def _decoder_table_with_manifest(
    signal_ids: set[int], *, manifest_name: str = _MANIFEST_NAME
) -> _FakeDecoderTable:
    """Return a fake decoder table with CURRENT_BUILD + MANIFEST items."""
    sync_id = "test-sync-001"
    cb_pk = f"DECODER#{manifest_name}#1"
    mf_pk = f"DECODER#{sync_id}#1"
    return _FakeDecoderTable(
        items=[
            {"pk": cb_pk, "sk": "CURRENT_BUILD", "syncId": sync_id},
            {"pk": mf_pk, "sk": "MANIFEST",
             "signalIds": {Decimal(str(s)) for s in signal_ids}},
        ]
    )


class _FakeModelTable:
    """Fake model-manifest table: ``scan`` pages one row at a time (exercises pagination)."""

    def __init__(self, rows: list[tuple]) -> None:
        # rows: (modelManifestName, status, decoderManifestRef)
        self._items = [
            {"modelManifestName": n, "modelManifestVersion": "1", "status": st,
             **({"decoderManifestRef": ref} if ref else {})}
            for n, st, ref in rows
        ]

    def scan(self, ExclusiveStartKey=None, **_kwargs) -> dict:  # noqa: N803
        i = ExclusiveStartKey["i"] if ExclusiveStartKey else 0
        resp: dict = {"Items": self._items[i:i + 1]}
        if i + 1 < len(self._items):
            resp["LastEvaluatedKey"] = {"i": i + 1}
        return resp


def _models_on(manifest_name: str = _MANIFEST_NAME) -> _FakeModelTable:
    """One ACTIVE model on ``manifest_name``."""
    return _FakeModelTable([("TEST-MODEL", "ACTIVE", manifest_name)])


def _decoder_table_with_bases(bases: dict[str, set[int]]) -> _FakeDecoderTable:
    """Fake decoder table publishing each base with its own snapshot."""
    items: list[dict] = []
    for base, ids in bases.items():
        sync_id = f"{base}@000000000000"
        items.append({"pk": f"DECODER#{base}#1", "sk": "CURRENT_BUILD", "syncId": sync_id})
        items.append({"pk": f"DECODER#{sync_id}#1", "sk": "MANIFEST",
                      "signalIds": {Decimal(str(s)) for s in ids}})
    return _FakeDecoderTable(items=items)


# ── Global fixtures ───────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _offline(monkeypatch, tmp_path):
    """Isolate tests from real AWS credentials and clean up process guard."""
    for k in (
        "AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_SESSION_TOKEN",
        "AWS_ENDPOINT_URL", "AWS_ENDPOINT_URL_DYNAMODB",
    ):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-west-2")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "none"))
    yield
    # Always clean up the process guard so it doesn't bleed into the next test.
    readonly_guard._uninstall_process_guard_for_tests()
    boto3.DEFAULT_SESSION = None


# ── Helper: inject fake tables into main() calls ─────────────────────────────

def _run_main_with_fakes(
    monkeypatch,
    argv: list[str],
    templates_table: _FakeTable,
    decoder_table: _FakeDecoderTable | None = None,
    config: dict | None = None,
    catalog: dict | None = None,
) -> int:
    """Call smod.main(*argv) with injected fake tables via monkeypatched run().

    Returns the exit code (from SystemExit).
    """
    cfg = config if config is not None else _ONE_TEMPLATE_CONFIG
    cat = catalog if catalog is not None else _MINIMAL_CATALOG
    tables = {"templates": templates_table}
    if decoder_table is not None:
        tables["decoder"] = decoder_table

    real_run = smod.run
    def _patched_run(stage, region, profile, apply):
        return real_run(
            stage, region, profile, apply,
            _config=cfg,
            _catalog=cat,
            _tables=tables,
        )

    monkeypatch.setattr(smod, "run", _patched_run)
    with pytest.raises(SystemExit) as exc:
        smod.main(argv)
    return exc.value.code


# ═══════════════════════════════════════════════════════════════════════════════
# Tests
# ═══════════════════════════════════════════════════════════════════════════════

class TestDryRunGuard:
    """Dry-run mode: zero writes and guard installed before first client."""

    def test_dry_run_zero_writes_guard_before_client(self, monkeypatch):
        """main() without --apply must write nothing and install the guard first.

        Mutant M3 (dry run writes) causes put_calls to be non-empty → FAIL.
        """
        fake_tmpl = _FakeTable()
        call_log: list[str] = []

        # Track guard installation.
        real_install = smod.readonly_guard.install_process_guard
        def tracked_install():
            call_log.append("guard")
            real_install()
        monkeypatch.setattr(smod.readonly_guard, "install_process_guard", tracked_install)

        # Track when run() is entered (clients created inside run()).
        real_run = smod.run
        def tracked_run(stage, region, profile, apply):
            call_log.append("run")
            return real_run(
                stage, region, profile, apply,
                _config=_ONE_TEMPLATE_CONFIG,
                _catalog=_MINIMAL_CATALOG,
                _tables={"templates": fake_tmpl},
            )
        monkeypatch.setattr(smod, "run", tracked_run)

        with pytest.raises(SystemExit) as exc:
            smod.main(["--stage", "staging", "--region", "us-west-2"])

        assert exc.value.code == 0
        # Zero writes in dry-run.
        assert len(fake_tmpl.put_calls) == 0, (
            "Dry-run must not call put_item; "
            f"got {len(fake_tmpl.put_calls)} write(s)"
        )
        # Guard installed before run() (which is where the first client would be created).
        assert "guard" in call_log, "install_process_guard must be called in dry-run"
        assert "run" in call_log
        guard_idx = call_log.index("guard")
        run_idx = call_log.index("run")
        assert guard_idx < run_idx, (
            f"Guard must be installed before run(); got order {call_log}"
        )

    def test_apply_does_not_install_guard(self, monkeypatch):
        """--apply mode must NOT install the guard (writes must be allowed)."""
        fake_tmpl = _FakeTable()
        guard_called = []

        real_install = smod.readonly_guard.install_process_guard
        def tracked_install():
            guard_called.append(1)
            real_install()
        monkeypatch.setattr(smod.readonly_guard, "install_process_guard", tracked_install)

        rc = smod.run(
            "staging", "us-west-2", None, True,
            _config=_ONE_TEMPLATE_CONFIG,
            _catalog=_MINIMAL_CATALOG,
            _tables={"templates": fake_tmpl},
            _now_iso=_T1,
        )

        assert rc == 0
        assert not guard_called, "--apply must not install the process guard"
        assert len(fake_tmpl.put_calls) == 1, "--apply must write one item"


class TestCatalogRefusals:
    """Catalog pre-flight check: unknown signal and string-typed signal refuse."""

    def test_refusal_unknown_signal(self):
        """An unknown signal ID (not in catalog) must refuse with exit code 2.

        Verifies that the catalog membership check is active.
        """
        # Remove signal _SIG_B from catalog so it's unknown.
        bad_catalog = {k: v for k, v in _MINIMAL_CATALOG.items() if k != _SIG_B}
        fake_tmpl = _FakeTable()

        rc = smod.run(
            "staging", "us-west-2", None, True,
            _config=_ONE_TEMPLATE_CONFIG,
            _catalog=bad_catalog,
            _tables={"templates": fake_tmpl},
        )

        assert rc == 2, "Unknown signal must cause exit 2"
        assert len(fake_tmpl.put_calls) == 0, "Must write nothing on refusal"

    def test_refusal_unknown_signal_control(self):
        """Control: with all signals in catalog, run succeeds (rc 0)."""
        fake_tmpl = _FakeTable()
        rc = smod.run(
            "staging", "us-west-2", None, True,
            _config=_ONE_TEMPLATE_CONFIG,
            _catalog=_MINIMAL_CATALOG,
            _tables={"templates": fake_tmpl},
            _now_iso=_T1,
        )
        assert rc == 0
        assert len(fake_tmpl.put_calls) == 1

    def test_refusal_string_type(self):
        """A string-typed signal must refuse with exit code 2.

        Mutant M1 (string type accepted) causes this test to get rc 0 → FAIL.
        """
        # Config with signal 99, which is string-typed in _MINIMAL_CATALOG.
        config = {
            "settings": {},
            "builtInTemplates": [
                {
                    "name": "has-string",
                    "description": "Contains a string signal.",
                    "signalIds": [_SIG_A, 99],  # 99 is string-typed
                    "defaultStrategy": {"periodic": {"periodMs": 5000}},
                }
            ],
        }
        fake_tmpl = _FakeTable()
        rc = smod.run(
            "staging", "us-west-2", None, True,
            _config=config,
            _catalog=_MINIMAL_CATALOG,
            _tables={"templates": fake_tmpl},
        )
        assert rc == 2, "String-typed signal must cause exit 2"
        assert len(fake_tmpl.put_calls) == 0, "Must write nothing on refusal"

    def test_refusal_string_type_control(self):
        """Control: replace string signal with numeric one — run succeeds."""
        config = {
            "settings": {},
            "builtInTemplates": [
                {
                    "name": "all-numeric",
                    "description": "All signals are numeric.",
                    "signalIds": [_SIG_A, _SIG_B],  # both float/boolean
                    "defaultStrategy": {"periodic": {"periodMs": 5000}},
                }
            ],
        }
        fake_tmpl = _FakeTable()
        rc = smod.run(
            "staging", "us-west-2", None, True,
            _config=config,
            _catalog=_MINIMAL_CATALOG,
            _tables={"templates": fake_tmpl},
            _now_iso=_T1,
        )
        assert rc == 0
        assert len(fake_tmpl.put_calls) == 1


class TestValueMapStringIds:
    """VSS 6.1 (spec 2026-12-07 U3b): 140 and 271 are catalog ``string`` because their VSS type is a string value
    map, but the car sends the CMS integer, so FWE can collect them. Other string-typed IDs are still refused."""

    _CATALOG = {**_MINIMAL_CATALOG,
                140: {"signal_id": "140", "data_type": "string", "vss_path": "Vehicle.Body.Lights.LightSwitch"},
                217: {"signal_id": "217", "data_type": "string", "vss_path": "V.OtherString"}}

    @staticmethod
    def _config(ids):
        return {"settings": {"manifestName": _MANIFEST_NAME},
                "builtInTemplates": [{"name": "t", "description": "d", "signalIds": ids,
                                      "defaultStrategy": {"periodic": {"periodMs": 5000}}}]}

    def test_ids_read_from_file(self):
        assert smod._load_value_map_string_ids() == frozenset({140, 271})

    def test_value_map_string_id_accepted(self):
        ok = _FakeTable()
        assert smod.run("staging", "us-west-2", None, True, _config=self._config([_SIG_A, 140]),
                        _catalog=self._CATALOG, _tables={"templates": ok}, _now_iso=_T1) == 0
        assert len(ok.put_calls) == 1
        bad = _FakeTable()
        assert smod.run("staging", "us-west-2", None, True, _config=self._config([140, 217]),
                        _catalog=self._CATALOG, _tables={"templates": bad}) == 2
        assert bad.put_calls == []
        assert smod._check_catalog(self._config([140, 217])["builtInTemplates"], self._CATALOG) == [
            ("t", 217, "string-typed signal")]

    def test_file_drives_the_exemption(self, tmp_path):
        """Only an all-string map exempts: a numeric map (181) or a missing file does not."""
        p = tmp_path / "vm.json"
        p.write_text(json.dumps({"about": "x", "140": {"map": {"0": "OFF"}}, "181": {"map": {"0": 0, "1": 14}}}))
        assert smod._load_value_map_string_ids(p) == frozenset({140})
        with pytest.raises(OSError):
            smod._load_value_map_string_ids(tmp_path / "missing.json")


class TestManifestCheck:
    """Manifest snapshot check: missing signal refuses; missing CURRENT_BUILD warns."""

    def test_manifest_missing_signal_refuses(self):
        """A signal absent from the manifest must refuse with exit code 2.

        Mutant M2 (write before manifest check) causes put_calls to be
        non-empty → FAIL.
        """
        # Manifest only contains _SIG_A, not _SIG_B.
        decoder = _decoder_table_with_manifest({_SIG_A})
        fake_tmpl = _FakeTable()

        rc = smod.run(
            "staging", "us-west-2", None, True,
            _config=_ONE_TEMPLATE_CONFIG,
            _catalog=_MINIMAL_CATALOG,
            _tables={"templates": fake_tmpl, "decoder": decoder, "models": _models_on()},
        )

        assert rc == 2, "Signal not in manifest must cause exit 2"
        assert len(fake_tmpl.put_calls) == 0, "Must write nothing on manifest refusal"

    def test_manifest_missing_signal_control(self):
        """Control: all signals in manifest — run succeeds (rc 0)."""
        decoder = _decoder_table_with_manifest({_SIG_A, _SIG_B})
        fake_tmpl = _FakeTable()

        rc = smod.run(
            "staging", "us-west-2", None, True,
            _config=_ONE_TEMPLATE_CONFIG,
            _catalog=_MINIMAL_CATALOG,
            _tables={"templates": fake_tmpl, "decoder": decoder, "models": _models_on()},
            _now_iso=_T1,
        )

        assert rc == 0
        assert len(fake_tmpl.put_calls) == 1

    def test_manifest_missing_current_build_warns_not_refuses(self, capsys):
        """Missing CURRENT_BUILD must print a warning and proceed (not exit 2).

        Mutant M5 (treat missing CURRENT_BUILD as refusal) causes rc == 2 → FAIL.
        """
        # Decoder table with no CURRENT_BUILD item.
        empty_decoder = _FakeDecoderTable(items=[])
        fake_tmpl = _FakeTable()

        rc = smod.run(
            "staging", "us-west-2", None, True,
            _config=_ONE_TEMPLATE_CONFIG,
            _catalog=_MINIMAL_CATALOG,
            _tables={"templates": fake_tmpl, "decoder": empty_decoder, "models": _models_on()},
            _now_iso=_T1,
        )

        assert rc == 0, "Missing CURRENT_BUILD must not refuse the run"
        assert len(fake_tmpl.put_calls) == 1, "Must still write when manifest is skipped"
        # Warning must be printed to stdout.
        out = capsys.readouterr().out
        assert "manifest not checked" in out, (
            f"Expected 'manifest not checked' warning in output; got:\n{out}"
        )

    def test_no_decoder_table_skips_manifest_check(self):
        """When decoder table is not provided, manifest check is skipped."""
        fake_tmpl = _FakeTable()

        rc = smod.run(
            "staging", "us-west-2", None, True,
            _config=_ONE_TEMPLATE_CONFIG,
            _catalog=_MINIMAL_CATALOG,
            _tables={"templates": fake_tmpl},  # no 'decoder' key
            _now_iso=_T1,
        )

        assert rc == 0
        assert len(fake_tmpl.put_calls) == 1


class TestEveryActiveModel:
    """Retire CMS-FLEET-MODEL (spec D4 LKS row, M15a): the manifest check reads every
    ACTIVE model's base, not ``settings.manifestName``; a HYBRID-only signal passes."""

    _MODELS = [
        ("MERIDIAN-SIROCCO", "ACTIVE", "meridian-sirocco-v1"),
        ("MERIDIAN-ZEPHYR", "ACTIVE", "meridian-zephyr-v1"),
        ("MERIDIAN-MISTRAL", "ACTIVE", "meridian-mistral-v1"),
        ("CMS-FLEET-MODEL", "RETIRED", "cms-fleet-v3"),
    ]

    def _decoder(self, zephyr_ids: set[int]) -> _FakeDecoderTable:
        return _decoder_table_with_bases({
            "meridian-sirocco-v1": {_SIG_A},
            "meridian-zephyr-v1": zephyr_ids,
            "meridian-mistral-v1": {_SIG_A},
            "cms-fleet-v3": {_SIG_A, _SIG_B, _SIG_C},
        })

    def test_hybrid_only_signal_passes(self):
        """_SIG_B is decoded only by the HYBRID model's base: the seed proceeds.

        M15a (check one manifest, e.g. the first ACTIVE model's) refuses → FAIL.
        """
        fake_tmpl = _FakeTable()
        rc = smod.run(
            "staging", "us-west-2", None, True,
            _config=_ONE_TEMPLATE_CONFIG,
            _catalog=_MINIMAL_CATALOG,
            _tables={"templates": fake_tmpl, "decoder": self._decoder({_SIG_A, _SIG_B}),
                     "models": _FakeModelTable(self._MODELS)},
            _now_iso=_T1,
        )
        assert rc == 0
        assert len(fake_tmpl.put_calls) == 1

    def test_signal_no_active_model_decodes_refused_before_write(self, capsys):
        """_SIG_B only on the RETIRED cms-fleet-v3 base: refused, nothing written."""
        fake_tmpl = _FakeTable()
        rc = smod.run(
            "staging", "us-west-2", None, True,
            _config=_ONE_TEMPLATE_CONFIG,
            _catalog=_MINIMAL_CATALOG,
            _tables={"templates": fake_tmpl, "decoder": self._decoder({_SIG_A}),
                     "models": _FakeModelTable(self._MODELS)},
        )
        assert rc == 2
        assert fake_tmpl.put_calls == []
        assert f"signal={_SIG_B}" in capsys.readouterr().err

    def test_lks_json_has_no_manifest_name(self):
        assert "manifestName" not in smod._load_lks_config()["settings"]


class TestIdempotence:
    """Idempotent seeding: second run with same content is 'unchanged'."""

    def test_idempotence_second_apply_unchanged(self):
        """Running apply twice with the same config must write nothing on the second run.

        Mutant M4 (unchanged rewritten anyway) causes put_calls on second run → FAIL.
        """
        fake_tmpl = _FakeTable()

        # First apply: creates the item.
        rc1 = smod.run(
            "staging", "us-west-2", None, True,
            _config=_ONE_TEMPLATE_CONFIG,
            _catalog=_MINIMAL_CATALOG,
            _tables={"templates": fake_tmpl},
            _now_iso=_T1,
        )
        assert rc1 == 0
        assert len(fake_tmpl.put_calls) == 1, "First apply must create one item"
        fake_tmpl.put_calls.clear()

        # Second apply: same content → unchanged.
        rc2 = smod.run(
            "staging", "us-west-2", None, True,
            _config=_ONE_TEMPLATE_CONFIG,
            _catalog=_MINIMAL_CATALOG,
            _tables={"templates": fake_tmpl},
            _now_iso=_T2,
        )
        assert rc2 == 0
        assert len(fake_tmpl.put_calls) == 0, (
            "Second apply with identical content must not write (unchanged)"
        )

    def test_first_apply_prints_create(self, capsys):
        """First apply prints 'create' for each new template."""
        fake_tmpl = _FakeTable()
        smod.run(
            "staging", "us-west-2", None, True,
            _config=_ONE_TEMPLATE_CONFIG,
            _catalog=_MINIMAL_CATALOG,
            _tables={"templates": fake_tmpl},
            _now_iso=_T1,
        )
        out = capsys.readouterr().out
        assert "create" in out

    def test_second_apply_prints_unchanged(self, capsys):
        """Second apply with same content prints 'unchanged'."""
        fake_tmpl = _FakeTable()
        smod.run(
            "staging", "us-west-2", None, True,
            _config=_ONE_TEMPLATE_CONFIG,
            _catalog=_MINIMAL_CATALOG,
            _tables={"templates": fake_tmpl},
            _now_iso=_T1,
        )
        capsys.readouterr()  # consume first run output

        smod.run(
            "staging", "us-west-2", None, True,
            _config=_ONE_TEMPLATE_CONFIG,
            _catalog=_MINIMAL_CATALOG,
            _tables={"templates": fake_tmpl},
            _now_iso=_T2,
        )
        out = capsys.readouterr().out
        assert "unchanged" in out

    def test_two_templates_both_created(self):
        """All built-in templates are seeded in a single run."""
        fake_tmpl = _FakeTable()
        rc = smod.run(
            "staging", "us-west-2", None, True,
            _config=_TWO_TEMPLATE_CONFIG,
            _catalog=_MINIMAL_CATALOG,
            _tables={"templates": fake_tmpl},
            _now_iso=_T1,
        )
        assert rc == 0
        assert len(fake_tmpl.put_calls) == 2

    def test_two_templates_idempotent_on_second_run(self):
        """Two templates: second apply writes nothing."""
        fake_tmpl = _FakeTable()
        smod.run(
            "staging", "us-west-2", None, True,
            _config=_TWO_TEMPLATE_CONFIG,
            _catalog=_MINIMAL_CATALOG,
            _tables={"templates": fake_tmpl},
            _now_iso=_T1,
        )
        fake_tmpl.put_calls.clear()

        rc2 = smod.run(
            "staging", "us-west-2", None, True,
            _config=_TWO_TEMPLATE_CONFIG,
            _catalog=_MINIMAL_CATALOG,
            _tables={"templates": fake_tmpl},
            _now_iso=_T2,
        )
        assert rc2 == 0
        assert len(fake_tmpl.put_calls) == 0


class TestContentUpdate:
    """Content change triggers an update with contentUpdatedAt bumped."""

    def _config_with_signals(self, signal_ids: list[int]) -> dict:
        return {
            "settings": {},
            "builtInTemplates": [
                {
                    "name": "vehicle-status",
                    "description": "Speed and ignition.",
                    "signalIds": signal_ids,
                    "defaultStrategy": {"periodic": {"periodMs": 5000}},
                }
            ],
        }

    def test_signal_change_triggers_update(self, capsys):
        """Changing a template's signalIds must produce an 'update' result."""
        fake_tmpl = _FakeTable()
        # Create with [A, B].
        smod.run(
            "staging", "us-west-2", None, True,
            _config=self._config_with_signals([_SIG_A, _SIG_B]),
            _catalog=_MINIMAL_CATALOG,
            _tables={"templates": fake_tmpl},
            _now_iso=_T1,
        )
        capsys.readouterr()
        fake_tmpl.put_calls.clear()

        # Update to [A, B, C] — adds _SIG_C.
        rc = smod.run(
            "staging", "us-west-2", None, True,
            _config=self._config_with_signals([_SIG_A, _SIG_B, _SIG_C]),
            _catalog=_MINIMAL_CATALOG,
            _tables={"templates": fake_tmpl},
            _now_iso=_T2,
        )
        out = capsys.readouterr().out
        assert rc == 0
        assert "update" in out, f"Expected 'update' in output; got:\n{out}"
        assert len(fake_tmpl.put_calls) == 1, "Signal change must write one updated item"

    def test_signal_change_bumps_content_updated_at(self):
        """Signal change must set contentUpdatedAt to the new timestamp."""
        fake_tmpl = _FakeTable()
        # Create at T1.
        smod.run(
            "staging", "us-west-2", None, True,
            _config=self._config_with_signals([_SIG_A, _SIG_B]),
            _catalog=_MINIMAL_CATALOG,
            _tables={"templates": fake_tmpl},
            _now_iso=_T1,
        )
        created_item = fake_tmpl.all_items()[0]
        assert created_item[li.F_CONTENT_UPDATED_AT] == _T1

        # Update signals at T2.
        smod.run(
            "staging", "us-west-2", None, True,
            _config=self._config_with_signals([_SIG_A, _SIG_C]),
            _catalog=_MINIMAL_CATALOG,
            _tables={"templates": fake_tmpl},
            _now_iso=_T2,
        )
        updated_item = fake_tmpl.all_items()[0]
        assert updated_item[li.F_CONTENT_UPDATED_AT] == _T2, (
            "contentUpdatedAt must be bumped when signals change"
        )
        assert updated_item[li.F_UPDATED_AT] == _T2

    def test_no_signal_change_does_not_bump_content_updated_at(self):
        """A description-only change must NOT bump contentUpdatedAt."""
        fake_tmpl = _FakeTable()
        config_v1 = {
            "settings": {},
            "builtInTemplates": [
                {
                    "name": "vehicle-status",
                    "description": "Original description.",
                    "signalIds": [_SIG_A, _SIG_B],
                    "defaultStrategy": {"periodic": {"periodMs": 5000}},
                }
            ],
        }
        config_v2 = {
            "settings": {},
            "builtInTemplates": [
                {
                    "name": "vehicle-status",
                    "description": "Updated description.",  # description changed
                    "signalIds": [_SIG_A, _SIG_B],  # signals unchanged
                    "defaultStrategy": {"periodic": {"periodMs": 5000}},
                }
            ],
        }
        smod.run(
            "staging", "us-west-2", None, True,
            _config=config_v1,
            _catalog=_MINIMAL_CATALOG,
            _tables={"templates": fake_tmpl},
            _now_iso=_T1,
        )
        created = fake_tmpl.all_items()[0]
        assert created[li.F_CONTENT_UPDATED_AT] == _T1

        # Description change is not a "content" change for contentUpdatedAt purposes.
        # Actually _same_content() checks description → description change IS an update.
        # contentUpdatedAt only bumps when signals change, not for other fields.
        smod.run(
            "staging", "us-west-2", None, True,
            _config=config_v2,
            _catalog=_MINIMAL_CATALOG,
            _tables={"templates": fake_tmpl},
            _now_iso=_T2,
        )
        updated = fake_tmpl.all_items()[0]
        # signals same → contentUpdatedAt stays at T1
        assert updated[li.F_CONTENT_UPDATED_AT] == _T1, (
            "contentUpdatedAt must not change when only description differs"
        )
        assert updated[li.F_UPDATED_AT] == _T2


class TestItemShape:
    """Verify the DEF item written to the table has the correct fields."""

    def test_def_item_fields(self):
        """Created DEF item must have all required fields."""
        fake_tmpl = _FakeTable()
        smod.run(
            "staging", "us-west-2", None, True,
            _config=_ONE_TEMPLATE_CONFIG,
            _catalog=_MINIMAL_CATALOG,
            _tables={"templates": fake_tmpl},
            _now_iso=_T1,
        )
        assert len(fake_tmpl.put_calls) == 1
        item = fake_tmpl.put_calls[0]

        assert item[li.TEMPLATES_PK] == li.template_pk("vehicle-status")
        assert item[li.TEMPLATES_SK] == li.DEF_SK
        assert item[li.F_NAME] == "vehicle-status"
        assert item[li.F_BUILT_IN] is True
        assert item[li.F_AUTO_DEPLOY] is True
        assert item[li.F_OWNER] == "system"
        assert item[li.F_CREATED_AT] == _T1
        assert item[li.F_UPDATED_AT] == _T1
        assert item[li.F_CONTENT_UPDATED_AT] == _T1
        assert item[li.F_DEFAULT_STRATEGY] == {
            "periodic": {"periodMs": Decimal("5000")}
        }

    def test_signal_ids_stored_as_decimal(self):
        """Signal IDs in the DEF item must be Decimal (DynamoDB Number type)."""
        fake_tmpl = _FakeTable()
        smod.run(
            "staging", "us-west-2", None, True,
            _config=_ONE_TEMPLATE_CONFIG,
            _catalog=_MINIMAL_CATALOG,
            _tables={"templates": fake_tmpl},
            _now_iso=_T1,
        )
        item = fake_tmpl.put_calls[0]
        for sid in item[li.F_SIGNAL_IDS]:
            assert isinstance(sid, Decimal), f"Expected Decimal, got {type(sid)}: {sid!r}"

    def test_signal_ids_sorted(self):
        """Signal IDs must be stored sorted ascending."""
        config = {
            "settings": {},
            "builtInTemplates": [
                {
                    "name": "unsorted",
                    "description": "Signals in reverse order.",
                    "signalIds": [_SIG_C, _SIG_A, _SIG_B],  # intentionally unsorted
                    "defaultStrategy": {"periodic": {"periodMs": 5000}},
                }
            ],
        }
        fake_tmpl = _FakeTable()
        smod.run(
            "staging", "us-west-2", None, True,
            _config=config,
            _catalog=_MINIMAL_CATALOG,
            _tables={"templates": fake_tmpl},
            _now_iso=_T1,
        )
        stored_ids = fake_tmpl.put_calls[0][li.F_SIGNAL_IDS]
        assert stored_ids == sorted(stored_ids)


class TestNeverDeletes:
    """The seed script must never delete existing items."""

    def test_extra_existing_item_is_not_deleted(self):
        """An existing template not in the config must be left alone."""
        # Pre-populate the table with an extra template.
        extra_item = {
            li.TEMPLATES_PK: li.template_pk("custom-template"),
            li.TEMPLATES_SK: li.DEF_SK,
            li.F_NAME: "custom-template",
            li.F_DESCRIPTION: "User-created template.",
            li.F_SIGNAL_IDS: [Decimal("1")],
            li.F_BUILT_IN: False,
            li.F_AUTO_DEPLOY: False,
            li.F_DEFAULT_STRATEGY: {"onChange": {}},
            li.F_OWNER: "some-user",
            li.F_CREATED_AT: _T1,
            li.F_UPDATED_AT: _T1,
            li.F_CONTENT_UPDATED_AT: _T1,
        }
        fake_tmpl = _FakeTable(items=[extra_item])

        rc = smod.run(
            "staging", "us-west-2", None, True,
            _config=_ONE_TEMPLATE_CONFIG,
            _catalog=_MINIMAL_CATALOG,
            _tables={"templates": fake_tmpl},
            _now_iso=_T2,
        )

        assert rc == 0
        # Extra item must still be in the table.
        pk = li.template_pk("custom-template")
        surviving = fake_tmpl._store.get((pk, li.DEF_SK))
        assert surviving is not None, "Extra item must not be deleted"


class TestCliValidation:
    """--stage and --region are required; missing either must fail."""

    def test_missing_stage_exits_nonzero(self):
        with pytest.raises(SystemExit) as exc:
            smod.main(["--region", "us-west-2"])
        assert exc.value.code != 0

    def test_missing_region_exits_nonzero(self):
        with pytest.raises(SystemExit) as exc:
            smod.main(["--stage", "staging"])
        assert exc.value.code != 0


class TestNonBuiltinExistingDefRefused:
    """W4: seed refuses when an existing DEF shares a built-in name but is not builtIn.

    Probe P2 (reviewer): an existing ``fleet:fleet-a``-owned DEF named
    ``vehicle-status`` was silently overwritten (rc 0, printed 'update').
    The fix adds a Phase 4a pre-flight check that refuses before any write.

    Mutant caught: remove the Phase 4a ownership_errors check.
    With the mutant applied, test_refuse_non_builtin_existing_def gets
    rc 0 instead of 2 → FAIL.
    """

    def _make_non_builtin_def(self, name: str, owner: str) -> dict:
        """Build an existing DEF item that is NOT builtIn."""
        return {
            li.TEMPLATES_PK: li.template_pk(name),
            li.TEMPLATES_SK: li.DEF_SK,
            li.F_NAME: name,
            li.F_DESCRIPTION: "User-created template.",
            li.F_SIGNAL_IDS: [Decimal(str(_SIG_A))],
            li.F_BUILT_IN: False,
            li.F_AUTO_DEPLOY: False,
            li.F_DEFAULT_STRATEGY: {"onChange": {}},
            li.F_OWNER: owner,
            li.F_CREATED_AT: _T1,
            li.F_UPDATED_AT: _T1,
            li.F_CONTENT_UPDATED_AT: _T1,
        }

    def test_refuse_non_builtin_existing_def(self, capsys):
        """Existing non-builtIn DEF with built-in name → exit 2, zero writes.

        Error message must name the template and its owner.
        """
        fake_tmpl = _FakeTable(
            items=[self._make_non_builtin_def("vehicle-status", "fleet:fleet-a")]
        )

        rc = smod.run(
            "staging", "us-west-2", None, True,
            _config=_ONE_TEMPLATE_CONFIG,
            _catalog=_MINIMAL_CATALOG,
            _tables={"templates": fake_tmpl},
        )

        assert rc == 2, (
            "W4: non-builtIn existing DEF with built-in name must cause exit 2"
        )
        assert len(fake_tmpl.put_calls) == 0, (
            "W4: must write nothing when refusing a non-builtIn existing DEF"
        )
        err = capsys.readouterr().err
        assert "vehicle-status" in err, (
            f"W4: error message must name the template; got:\n{err}"
        )
        assert "fleet:fleet-a" in err, (
            f"W4: error message must name the owner; got:\n{err}"
        )

    def test_refuse_non_builtin_names_template_and_owner(self, capsys):
        """REFUSE message includes template name and owner for operator diagnosis."""
        fake_tmpl = _FakeTable(
            items=[self._make_non_builtin_def("vehicle-status", "oem")]
        )

        smod.run(
            "staging", "us-west-2", None, True,
            _config=_ONE_TEMPLATE_CONFIG,
            _catalog=_MINIMAL_CATALOG,
            _tables={"templates": fake_tmpl},
        )

        err = capsys.readouterr().err
        assert "vehicle-status" in err
        assert "oem" in err

    def test_refuse_non_builtin_existing_def_control(self):
        """Control: existing builtIn DEF with same name → update/unchanged (rc 0).

        Proves the check is specific to non-builtIn rows, not always-fail.
        """
        # An existing DEF that IS builtIn (the normal idempotent case).
        existing_builtin = {
            li.TEMPLATES_PK: li.template_pk("vehicle-status"),
            li.TEMPLATES_SK: li.DEF_SK,
            li.F_NAME: "vehicle-status",
            li.F_DESCRIPTION: "Speed and ignition.",
            li.F_SIGNAL_IDS: [Decimal(str(_SIG_A)), Decimal(str(_SIG_B))],
            li.F_BUILT_IN: True,
            li.F_AUTO_DEPLOY: True,
            li.F_DEFAULT_STRATEGY: {"periodic": {"periodMs": Decimal("5000")}},
            li.F_OWNER: "system",
            li.F_CREATED_AT: _T1,
            li.F_UPDATED_AT: _T1,
            li.F_CONTENT_UPDATED_AT: _T1,
        }
        fake_tmpl = _FakeTable(items=[existing_builtin])

        rc = smod.run(
            "staging", "us-west-2", None, True,
            _config=_ONE_TEMPLATE_CONFIG,
            _catalog=_MINIMAL_CATALOG,
            _tables={"templates": fake_tmpl},
            _now_iso=_T2,
        )

        assert rc == 0, (
            "W4 control: existing builtIn DEF must not be refused (update/unchanged)"
        )

    def test_refuse_non_builtin_zero_writes_across_all_templates(self):
        """With two built-ins and first's existing DEF is non-builtIn → exit 2,
        neither template is written."""
        # Pre-seed a non-builtIn item named "vehicle-status" (first template in config).
        fake_tmpl = _FakeTable(
            items=[self._make_non_builtin_def("vehicle-status", "fleet:fleet-x")]
        )

        rc = smod.run(
            "staging", "us-west-2", None, True,
            _config=_TWO_TEMPLATE_CONFIG,
            _catalog=_MINIMAL_CATALOG,
            _tables={"templates": fake_tmpl},
        )

        assert rc == 2
        # Neither template written (second template "vehicle-location" has no
        # conflicting existing row but is refused before the write loop runs).
        assert len(fake_tmpl.put_calls) == 0, (
            "W4: zero writes — refusal is before any write"
        )
