#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for scripts/sim_realistic_bus.py — spec T3.3 (§ D11, mutants M15, M28)."""
from __future__ import annotations

import importlib.util
import json
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Optional

import pytest

UTC = timezone.utc

# ---------------------------------------------------------------------------
# Load the script as a module once
# ---------------------------------------------------------------------------
_SCRIPT_PATH = Path(__file__).parent.parent / "sim_realistic_bus.py"
_spec = importlib.util.spec_from_file_location("sim_realistic_bus_cli", _SCRIPT_PATH)
assert _spec and _spec.loader, f"cannot load {_SCRIPT_PATH}"
_script = importlib.util.module_from_spec(_spec)
sys.modules["sim_realistic_bus_cli"] = _script
_spec.loader.exec_module(_script)  # type: ignore[union-attr]


# ---------------------------------------------------------------------------
# Fake DynamoDB + STS helpers
# ---------------------------------------------------------------------------

class _FakeSettingsTable:
    """Minimal fake for the settings DynamoDB Table (high-level resource)."""

    def __init__(
        self,
        current_item: Optional[dict] = None,
        audit_items: Optional[dict] = None,
    ):
        self._current = current_item
        self._audit: dict = audit_items or {}
        self.query_calls: list = []

    def get_item(self, **kw):
        key = kw.get("Key", {})
        sk = key.get("sk", "")
        if sk == "CURRENT":
            return {"Item": self._current} if self._current else {}
        if sk.startswith("AUDIT#"):
            item = self._audit.get(sk)
            return {"Item": item} if item else {}
        return {}

    def query(self, **kw):
        self.query_calls.append(kw)
        items = sorted(
            self._audit.values(),
            key=lambda x: x.get("sk", ""),
            reverse=True,
        )
        return {"Items": items}


class _FakeVehiclesTable:
    """Fake for paginated Scan of vehicles table."""

    def __init__(self, pages: list):
        # pages: list of (items_list, last_evaluated_key_or_None)
        self._pages = pages
        self.scan_calls: list = []

    def scan(self, **kw):
        self.scan_calls.append(dict(kw))
        idx = len(self.scan_calls) - 1
        if idx < len(self._pages):
            items, lek = self._pages[idx]
        else:
            items, lek = [], None
        resp: dict = {"Items": items}
        if lek is not None:
            resp["LastEvaluatedKey"] = lek
        return resp


class _FakeRosterTable:
    def __init__(self, items: Optional[list] = None):
        self._items = items or []

    def query(self, **kw):
        return {"Items": self._items}


class _FakeConflictError(Exception):
    """Fake TransactionCanceledException with ConditionalCheckFailed."""

    def __init__(self):
        super().__init__("TransactionCanceledException")
        self.response = {
            "Error": {"Code": "TransactionCanceledException", "Message": "test"},
            "CancellationReasons": [
                {"Code": "ConditionalCheckFailed", "Message": ""},
                {"Code": "None", "Message": ""},
            ],
        }


class _FakeDynamoClient:
    def __init__(self, raise_exc: Optional[Exception] = None):
        self.transact_calls: list = []
        self._raise = raise_exc

    def transact_write_items(self, **kw):
        self.transact_calls.append(kw)
        if self._raise is not None:
            raise self._raise


class _FakeSTS:
    def __init__(self, arn: str = "arn:aws:iam::123456789012:user/alice"):
        self._arn = arn

    def get_caller_identity(self):
        import re
        m = re.search(r"::(\d{12}):", self._arn)
        return {
            "Arn": self._arn,
            "Account": m.group(1) if m else "000000000000",
            "UserId": "AIDAXYZ",
        }


def _make_clients(
    current_item=None,
    audit_items=None,
    vehicle_pages=None,
    roster_items=None,
    raise_exc=None,
    sts_arn="arn:aws:iam::123456789012:user/alice",
):
    if vehicle_pages is None:
        vehicle_pages = [([], None)]
    return SimpleNamespace(
        settings=_FakeSettingsTable(current_item=current_item, audit_items=audit_items),
        vehicles=_FakeVehiclesTable(pages=vehicle_pages),
        roster=_FakeRosterTable(items=roster_items),
        dynamo=_FakeDynamoClient(raise_exc=raise_exc),
        sts=_FakeSTS(arn=sts_arn),
    )


def _current_item(version: int = 5, settings_doc: Optional[dict] = None) -> dict:
    """Build a fake CURRENT DynamoDB item."""
    from _shared.sim_realistic_bus import canonical
    item: dict = {
        "settingId": "realistic-bus",
        "sk": "CURRENT",
        "version": Decimal(str(version)),
        "updatedAt": "2026-01-01T00:00:00Z",
        "updatedBy": {"name": "user/alice", "source": "script"},
    }
    if settings_doc is not None:
        item["settings"] = canonical(settings_doc)
    return item


def _base(*extra):
    """['--stage', 'staging', '--region', 'us-west-2', *extra]"""
    return ["--stage", "staging", "--region", "us-west-2"] + list(extra)


def _until(days: int) -> str:
    return (datetime.now(UTC) + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


VIN = "MRDCW01H8PC000001"


# ---------------------------------------------------------------------------
# 1. Dry run writes nothing (M15a mutant base)
# ---------------------------------------------------------------------------

def test_dry_run_writes_nothing(monkeypatch, capsys):
    fake = _make_clients()
    monkeypatch.setattr(_script, "_clients", lambda a: fake)

    with pytest.raises(SystemExit) as exc:
        _script.main(_base("car", VIN, "on", "--until", _until(2)))
    assert exc.value.code in (None, 0)
    assert fake.dynamo.transact_calls == []
    assert "dry run, nothing written" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# 2. --apply writes one transaction whose two items match change_items
# ---------------------------------------------------------------------------

def test_apply_writes_two_items(monkeypatch):
    fake = _make_clients()
    monkeypatch.setattr(_script, "_clients", lambda a: fake)

    with pytest.raises(SystemExit):
        _script.main(_base("--apply", "car", VIN, "on", "--until", _until(2)))

    assert len(fake.dynamo.transact_calls) == 1
    items = fake.dynamo.transact_calls[0]["TransactItems"]
    assert len(items) == 2
    assert "Put" in items[0] and "Put" in items[1]


def test_apply_audit_item_has_attribute_not_exists_sk(monkeypatch):
    fake = _make_clients()
    monkeypatch.setattr(_script, "_clients", lambda a: fake)

    with pytest.raises(SystemExit):
        _script.main(_base("--apply", "car", VIN, "on", "--until", _until(2)))

    audit_put = fake.dynamo.transact_calls[0]["TransactItems"][1]["Put"]
    assert audit_put["ConditionExpression"] == "attribute_not_exists(sk)"
    assert audit_put["Item"]["sk"]["S"].startswith("AUDIT#")


def test_apply_current_item_stored(monkeypatch):
    fake = _make_clients()
    monkeypatch.setattr(_script, "_clients", lambda a: fake)

    with pytest.raises(SystemExit):
        _script.main(_base("--apply", "car", VIN, "on", "--until", _until(2)))

    current_put = fake.dynamo.transact_calls[0]["TransactItems"][0]["Put"]
    assert current_put["Item"]["sk"]["S"] == "CURRENT"
    assert current_put["Item"]["settingId"]["S"] == "realistic-bus"


# ---------------------------------------------------------------------------
# 3. First write (no CURRENT) uses attribute_not_exists(settingId)
# ---------------------------------------------------------------------------

def test_first_write_uses_attribute_not_exists_settingId(monkeypatch):
    fake = _make_clients(current_item=None)
    monkeypatch.setattr(_script, "_clients", lambda a: fake)

    with pytest.raises(SystemExit):
        _script.main(_base("--apply", "car", VIN, "on", "--until", _until(2)))

    current_put = fake.dynamo.transact_calls[0]["TransactItems"][0]["Put"]
    assert "attribute_not_exists(settingId)" in current_put["ConditionExpression"]


def test_subsequent_write_uses_version_condition(monkeypatch):
    fake = _make_clients(current_item=_current_item(version=3))
    monkeypatch.setattr(_script, "_clients", lambda a: fake)

    with pytest.raises(SystemExit):
        _script.main(_base("--apply", "car", VIN, "on", "--until", _until(2)))

    current_put = fake.dynamo.transact_calls[0]["TransactItems"][0]["Put"]
    assert "#v = :expected" in current_put["ConditionExpression"]


# ---------------------------------------------------------------------------
# 4. Refused settings exit 2 with no write
# ---------------------------------------------------------------------------

def test_until_too_far_exit2_no_write(monkeypatch, capsys):
    """--until 20 days ahead → expires_too_far → exit 2, nothing written."""
    fake = _make_clients()
    monkeypatch.setattr(_script, "_clients", lambda a: fake)

    with pytest.raises(SystemExit) as exc:
        _script.main(_base("--apply", "car", VIN, "on", "--until", _until(20)))

    assert exc.value.code == 2
    assert fake.dynamo.transact_calls == []
    assert "expires_too_far" in capsys.readouterr().out


def test_bad_window_exit2_no_write(monkeypatch, capsys):
    """Window with start == end → window_empty → exit 2, nothing written."""
    fake = _make_clients()
    monkeypatch.setattr(_script, "_clients", lambda a: fake)

    with pytest.raises(SystemExit) as exc:
        _script.main(_base(
            "--apply",
            "car", VIN, "on", "--until", _until(2),
            "--window", "02:00-02:00",
        ))

    assert exc.value.code == 2
    assert fake.dynamo.transact_calls == []
    assert "window_empty" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# 5. Version conflict exits 3 with no committed write, prints current version
# ---------------------------------------------------------------------------

def test_version_conflict_exit3_prints_version(monkeypatch, capsys):
    class _ConflictSettings(_FakeSettingsTable):
        def __init__(self):
            super().__init__(current_item=_current_item(version=7))
            self._calls = 0

        def get_item(self, **kw):
            self._calls += 1
            if self._calls >= 2:
                return {"Item": _current_item(version=8)}
            return super().get_item(**kw)

    fake = _make_clients(raise_exc=_FakeConflictError())
    fake.settings = _ConflictSettings()
    monkeypatch.setattr(_script, "_clients", lambda a: fake)

    with pytest.raises(SystemExit) as exc:
        _script.main(_base("--apply", "car", VIN, "on", "--until", _until(2)))

    assert exc.value.code == 3
    # transact was called (the transaction failed server-side), but nothing committed
    assert len(fake.dynamo.transact_calls) == 1
    out = capsys.readouterr().out
    assert "version conflict" in out.lower() or "current version" in out.lower()
    assert "8" in out


# ---------------------------------------------------------------------------
# 6. restore writes AUDIT#N's `new` settings as a new version
# ---------------------------------------------------------------------------

def test_restore_writes_audit_new_settings(monkeypatch):
    from _shared.sim_realistic_bus import canonical

    audit_doc = {"schemaVersion": 1, "maxConcurrentCars": 2}
    audit_sk = "AUDIT#0000000003"
    audit_item = {
        "settingId": "realistic-bus",
        "sk": audit_sk,
        "version": Decimal("3"),
        "when": "2026-01-01T12:00:00Z",
        "who": {"name": "user/bob", "source": "script"},
        "oldVersion": Decimal("2"),
        "new": canonical(audit_doc),
    }
    fake = _make_clients(
        current_item=_current_item(version=5),
        audit_items={audit_sk: audit_item},
    )
    monkeypatch.setattr(_script, "_clients", lambda a: fake)

    with pytest.raises(SystemExit) as exc:
        _script.main(_base("--apply", "restore", "--version", "3"))

    assert exc.value.code in (None, 0)
    assert len(fake.dynamo.transact_calls) == 1
    items = fake.dynamo.transact_calls[0]["TransactItems"]
    stored_settings = json.loads(items[0]["Put"]["Item"]["settings"]["S"])
    assert stored_settings == audit_doc


def test_restore_null_new_writes_null(monkeypatch):
    """An AUDIT entry with no 'new' field restores null (clear)."""
    audit_sk = "AUDIT#0000000002"
    audit_item = {
        "settingId": "realistic-bus",
        "sk": audit_sk,
        "version": Decimal("2"),
        "when": "2026-01-01T12:00:00Z",
        "who": {"name": "user/bob", "source": "script"},
        "oldVersion": Decimal("1"),
        # no 'new' key → null
    }
    fake = _make_clients(
        current_item=_current_item(version=5),
        audit_items={audit_sk: audit_item},
    )
    monkeypatch.setattr(_script, "_clients", lambda a: fake)

    with pytest.raises(SystemExit) as exc:
        _script.main(_base("--apply", "restore", "--version", "2"))

    assert exc.value.code in (None, 0)
    assert len(fake.dynamo.transact_calls) == 1
    # CURRENT item should have no 'settings' key (null means omitted)
    current_item_stored = fake.dynamo.transact_calls[0]["TransactItems"][0]["Put"]["Item"]
    assert "settings" not in current_item_stored


# ---------------------------------------------------------------------------
# 7. clear writes null
# ---------------------------------------------------------------------------

def test_clear_writes_null_settings(monkeypatch):
    fake = _make_clients(current_item=_current_item(version=2))
    monkeypatch.setattr(_script, "_clients", lambda a: fake)

    with pytest.raises(SystemExit) as exc:
        _script.main(_base("--apply", "clear"))

    assert exc.value.code in (None, 0)
    assert len(fake.dynamo.transact_calls) == 1
    current_item_stored = fake.dynamo.transact_calls[0]["TransactItems"][0]["Put"]["Item"]
    assert "settings" not in current_item_stored


# ---------------------------------------------------------------------------
# 8. Principal mapping — account ID never stored (M28 mutant base)
# ---------------------------------------------------------------------------

ACCT = "123456789012"

@pytest.mark.parametrize("arn,expected", [
    # IAM user with path
    (
        f"arn:aws:iam::{ACCT}:user/division/team/alice",
        "user/alice",
    ),
    # IAM user without path
    (
        f"arn:aws:iam::{ACCT}:user/bob",
        "user/bob",
    ),
    # Assumed role session
    (
        f"arn:aws:sts::{ACCT}:assumed-role/MyRole/my-session",
        "assumed-role/MyRole/my-session",
    ),
    # SSO role (AWSReservedSSO_ shape)
    (
        f"arn:aws:sts::{ACCT}:assumed-role/AWSReservedSSO_AdministratorAccess_abc123/alice@example.com",
        "assumed-role/AWSReservedSSO_AdministratorAccess_abc123/alice@example.com",
    ),
    # Federated user
    (
        f"arn:aws:sts::{ACCT}:federated-user/carol",
        "federated-user/carol",
    ),
    # Root / unexpected → unknown-principal
    (
        f"arn:aws:iam::{ACCT}:root",
        "unknown-principal",
    ),
    # Group ARN (not user/assumed-role/federated) → unknown-principal
    (
        f"arn:aws:iam::{ACCT}:group/admins",
        "unknown-principal",
    ),
])
def test_extract_principal(arn, expected):
    result = _script._extract_principal(arn)
    assert result == expected
    # Account ID must never appear
    assert ACCT not in result


def test_who_dict_no_account_id(monkeypatch):
    """The who dict stored in audit never contains the account ID."""
    fake = _make_clients(sts_arn=f"arn:aws:iam::{ACCT}:user/division/alice")
    monkeypatch.setattr(_script, "_clients", lambda a: fake)

    with pytest.raises(SystemExit):
        _script.main(_base("--apply", "car", VIN, "on", "--until", _until(2)))

    items = fake.dynamo.transact_calls[0]["TransactItems"]
    audit_item = items[1]["Put"]["Item"]
    who_m = audit_item["who"]["M"]
    principal_stored = who_m.get("principal", {}).get("S", "")
    name_stored = who_m.get("name", {}).get("S", "")
    assert ACCT not in principal_stored
    assert ACCT not in name_stored


# ---------------------------------------------------------------------------
# 9. Output never contains the account ID
# ---------------------------------------------------------------------------

def test_output_no_account_id(monkeypatch, capsys):
    fake = _make_clients(
        current_item=_current_item(version=3),
        sts_arn=f"arn:aws:iam::{ACCT}:user/ops/alice",
    )
    monkeypatch.setattr(_script, "_clients", lambda a: fake)

    with pytest.raises(SystemExit):
        _script.main(_base("--apply", "cap", "2"))

    out = capsys.readouterr().out
    assert ACCT not in out


# ---------------------------------------------------------------------------
# 10. Missing --stage or --region exits non-zero
# ---------------------------------------------------------------------------

def test_missing_stage_exits_nonzero():
    with pytest.raises(SystemExit) as exc:
        _script.main(["--region", "us-west-2", "clear"])
    assert exc.value.code != 0


def test_missing_region_exits_nonzero():
    with pytest.raises(SystemExit) as exc:
        _script.main(["--stage", "staging", "clear"])
    assert exc.value.code != 0


# ---------------------------------------------------------------------------
# 11. Paginated vehicle scan (two-page fake, ExclusiveStartKey followed)
# ---------------------------------------------------------------------------

def test_paginated_vehicle_scan_follows_last_evaluated_key(monkeypatch):
    lek = {"vehicleId": {"S": "v099"}}
    page1 = [{"vehicleId": "v001", "vin": VIN, "dataSource": "vehicle-telemetry"}]
    page2 = [{"vehicleId": "v002", "vin": "MRDCW01H8PC000002", "dataSource": "vehicle-telemetry"}]

    fake = _make_clients(
        vehicle_pages=[
            (page1, lek),   # first page has LastEvaluatedKey
            (page2, None),  # second page is last
        ],
    )
    monkeypatch.setattr(_script, "_clients", lambda a: fake)

    with pytest.raises(SystemExit):
        _script.main(_base("show"))

    scan_calls = fake.vehicles.scan_calls
    assert len(scan_calls) == 2, "expected exactly 2 scan calls (paginated)"
    # First call must NOT have ExclusiveStartKey
    assert "ExclusiveStartKey" not in scan_calls[0]
    # Second call MUST carry the LastEvaluatedKey from page 1
    assert scan_calls[1].get("ExclusiveStartKey") == lek


# ---------------------------------------------------------------------------
# 12. restore: expired scope → exit 2 with scope list (W3 fix)
# ---------------------------------------------------------------------------

_EXPIRED_ISO = "2026-01-01T00:00:00Z"  # definitely past today


def _audit_item_expired_car(version: int, vin: str = VIN) -> dict:
    """Audit item whose 'new' settings has an expired enabled car."""
    from _shared.sim_realistic_bus import canonical
    settings = {
        "schemaVersion": 1,
        "cars": {vin: {"enabled": True, "expiresAt": _EXPIRED_ISO}},
    }
    sk = "AUDIT#%010d" % version
    return {
        "settingId": "realistic-bus",
        "sk": sk,
        "version": Decimal(str(version)),
        "when": "2026-01-01T12:00:00Z",
        "who": {"name": "user/bob", "source": "script"},
        "oldVersion": Decimal(str(version - 1)),
        "new": canonical(settings),
    }


def _audit_item_expired_fleet(version: int) -> dict:
    """Audit item whose 'new' settings has an expired enabled fleetWide."""
    from _shared.sim_realistic_bus import canonical
    settings = {
        "schemaVersion": 1,
        "fleetWide": {"enabled": True, "expiresAt": _EXPIRED_ISO},
    }
    sk = "AUDIT#%010d" % version
    return {
        "settingId": "realistic-bus",
        "sk": sk,
        "version": Decimal(str(version)),
        "when": "2026-01-01T12:00:00Z",
        "who": {"name": "user/bob", "source": "script"},
        "oldVersion": Decimal(str(version - 1)),
        "new": canonical(settings),
    }


def test_restore_expired_car_exits_2(monkeypatch, capsys):
    """restore --version N with expired car scope → exit 2, prints VIN."""
    audit_sk = "AUDIT#0000000003"
    fake = _make_clients(
        current_item=_current_item(version=5),
        audit_items={audit_sk: _audit_item_expired_car(3)},
    )
    monkeypatch.setattr(_script, "_clients", lambda a: fake)

    with pytest.raises(SystemExit) as exc:
        _script.main(_base("restore", "--version", "3"))

    assert exc.value.code == 2
    out = capsys.readouterr().out
    assert VIN in out
    assert fake.dynamo.transact_calls == []


def test_restore_drop_expired_car_writes_without_car(monkeypatch, capsys):
    """restore --apply --drop-expired turns expired car to excluded (enabled:false)."""
    audit_sk = "AUDIT#0000000003"
    fake = _make_clients(
        current_item=_current_item(version=5),
        audit_items={audit_sk: _audit_item_expired_car(3)},
    )
    monkeypatch.setattr(_script, "_clients", lambda a: fake)

    with pytest.raises(SystemExit) as exc:
        _script.main(_base("--apply", "restore", "--version", "3", "--drop-expired"))

    assert exc.value.code in (None, 0)
    out = capsys.readouterr().out
    assert "dropped" in out.lower()
    assert len(fake.dynamo.transact_calls) == 1
    settings_stored = json.loads(
        fake.dynamo.transact_calls[0]["TransactItems"][0]["Put"]["Item"]["settings"]["S"]
    )
    # car must be excluded (enabled:false), never removed
    assert settings_stored.get("cars", {}).get(VIN, {}).get("enabled") is False


def test_restore_drop_expired_fleet_disables(monkeypatch, capsys):
    """restore --apply --drop-expired with expired fleetWide → sets enabled:false."""
    audit_sk = "AUDIT#0000000003"
    fake = _make_clients(
        current_item=_current_item(version=5),
        audit_items={audit_sk: _audit_item_expired_fleet(3)},
    )
    monkeypatch.setattr(_script, "_clients", lambda a: fake)

    with pytest.raises(SystemExit) as exc:
        _script.main(_base("--apply", "restore", "--version", "3", "--drop-expired"))

    assert exc.value.code in (None, 0)
    assert len(fake.dynamo.transact_calls) == 1
    settings_stored = json.loads(
        fake.dynamo.transact_calls[0]["TransactItems"][0]["Put"]["Item"]["settings"]["S"]
    )
    assert settings_stored["fleetWide"]["enabled"] is False
    out = capsys.readouterr().out
    assert "dropped" in out.lower()


# ---------------------------------------------------------------------------
# 13. restore: pre-check skips unchanged expired scopes (W3 fix, cycle 2)
# ---------------------------------------------------------------------------

def _current_item_expired_car(version: int = 5) -> dict:
    """CURRENT item whose settings already holds the expired car (unchanged)."""
    from _shared.sim_realistic_bus import canonical
    settings = {
        "schemaVersion": 1,
        "cars": {VIN: {"enabled": True, "expiresAt": _EXPIRED_ISO}},
    }
    item = {
        "settingId": "realistic-bus",
        "sk": "CURRENT",
        "version": Decimal(str(version)),
        "updatedAt": "2026-01-01T00:00:00Z",
        "updatedBy": {"name": "user/alice", "source": "script"},
        "settings": canonical(settings),
    }
    return item


def test_restore_unchanged_expired_car_succeeds_without_drop(monkeypatch, capsys):
    """restore without --drop-expired: expired car unchanged vs CURRENT → succeeds (pre-check passes).

    The expired car scope is NOT new-or-changed, so it is excluded from the pre-check's
    expired list; change_items accepts it because scope_changed returns False → eff_wt=None.
    """
    audit_sk = "AUDIT#0000000003"
    fake = _make_clients(
        current_item=_current_item_expired_car(version=5),
        audit_items={audit_sk: _audit_item_expired_car(3)},
    )
    monkeypatch.setattr(_script, "_clients", lambda a: fake)

    # dry run → no SystemExit(2); exits cleanly (None/0 or any non-2 code)
    with pytest.raises(SystemExit) as exc:
        _script.main(_base("restore", "--version", "3"))

    assert exc.value.code != 2, "pre-check must not refuse an unchanged expired car"
    out = capsys.readouterr().out
    assert "expires_in_past" not in out


def _audit_item_fleet_on_expired_car(version: int) -> dict:
    """Audit item: fleet-wide on (FAR future) + expired car — same as CURRENT so fleet-wide unchanged."""
    from _shared.sim_realistic_bus import canonical
    from decimal import Decimal
    settings = {
        "schemaVersion": 1,
        "fleetWide": {"enabled": True, "expiresAt": "2099-01-01T00:00:00Z"},
        "cars": {VIN: {"enabled": True, "expiresAt": _EXPIRED_ISO}},
    }
    sk = "AUDIT#%010d" % version
    return {
        "settingId": "realistic-bus",
        "sk": sk,
        "version": Decimal(str(version)),
        "when": "2026-01-01T12:00:00Z",
        "who": {"name": "user/bob", "source": "script"},
        "oldVersion": Decimal(str(version - 1)),
        "new": canonical(settings),
    }


def _current_item_fleet_on_expired_car(version: int = 5) -> dict:
    """CURRENT item with fleet-wide on (same FAR future) + expired car — matches the audit item."""
    from _shared.sim_realistic_bus import canonical
    from decimal import Decimal
    settings = {
        "schemaVersion": 1,
        "fleetWide": {"enabled": True, "expiresAt": "2099-01-01T00:00:00Z"},
        "cars": {VIN: {"enabled": True, "expiresAt": _EXPIRED_ISO}},
    }
    return {
        "settingId": "realistic-bus",
        "sk": "CURRENT",
        "version": Decimal(str(version)),
        "updatedAt": "2026-01-01T00:00:00Z",
        "updatedBy": {"name": "user/alice", "source": "script"},
        "settings": canonical(settings),
    }


def test_restore_drop_expired_fleet_on_car_excluded_not_fleet_on(monkeypatch, capsys):
    """restore --drop-expired with fleet-wide on: expired car becomes excluded (car_excluded), not fleet_on.

    If --drop-expired removed the car entry instead of setting enabled:false, the car
    would fall through to fleet-wide and resolve fleet_on.  The fix keeps the car as
    {"enabled": false} → resolve() returns car_excluded.
    """
    from _shared.sim_realistic_bus import resolve
    audit_sk = "AUDIT#0000000003"
    fake = _make_clients(
        current_item=_current_item_fleet_on_expired_car(version=5),
        audit_items={audit_sk: _audit_item_fleet_on_expired_car(3)},
    )
    monkeypatch.setattr(_script, "_clients", lambda a: fake)

    with pytest.raises(SystemExit) as exc:
        _script.main(_base("--apply", "restore", "--version", "3", "--drop-expired"))

    assert exc.value.code in (None, 0)
    assert len(fake.dynamo.transact_calls) == 1
    settings_stored = json.loads(
        fake.dynamo.transact_calls[0]["TransactItems"][0]["Put"]["Item"]["settings"]["S"]
    )
    # Car must be {"enabled": false} so it resolves car_excluded, not fleet_on
    car_entry = settings_stored.get("cars", {}).get(VIN)
    assert car_entry is not None, "car entry must remain in settings"
    assert car_entry.get("enabled") is False, "car must be excluded, not removed"
    # Verify resolution: car_excluded (not fleet_on)
    from datetime import datetime, timezone as _tz
    now = datetime.now(_tz.utc)
    d = resolve(settings_stored, VIN, on_roster=False, now=now)
    assert d.reason == "car_excluded"
