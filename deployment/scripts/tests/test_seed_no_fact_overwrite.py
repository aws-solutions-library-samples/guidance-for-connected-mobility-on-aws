# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Red tests: seeds and retired scripts must not overwrite starting facts.

Spec: `.kiro/specs/2026-10-22-vehicle-data-consistency/spec.md` § D1 write rules.
Implementation task: 2.2 (narrow seeds, retire backfill_vehicle_models.py and
reshape_demo_fleets.py).

GUARDED FIELDS on existing cars (spec § D1):
  startingFacts, make, model, year, vehicleType, fuelType, purchaseDate

CASES
-----
1. seed_driver_users.py (overwrite=True path, Marcus) must leave make/model/year/
   vehicleType/fuelType/purchaseDate unchanged on an existing row.
2. seed_driver_users.py must not delete or overwrite startingFacts on an existing row.
3. seed_demo_population.py _put_vehicle(force=True) must preserve startingFacts.
4. seed_demo_population.py _put_vehicle(force=True) must preserve make/model/year/
   vehicleType/fuelType/purchaseDate.
5. backfill_vehicle_models.py main() must have a retirement guard (sys.exit(2) at the
   top of main(), before argparse and before any boto3 call).
6. reshape_demo_fleets.py main() must have a retirement guard in the same position.

All cases are xfail(strict=True, reason="vehicle-data-consistency task 2.2") because
task 2.2 has not been applied yet.  Each test body is the correct acceptance criterion;
the failure today is the current code's un-guarded behavior.

Uses moto tables, not MagicMock, per spec constraints.
"""
from __future__ import annotations

import importlib
import os
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import boto3
import pytest
from moto import mock_aws

_HERE = os.path.dirname(os.path.abspath(__file__))
_SCRIPTS = os.path.abspath(os.path.join(_HERE, ".."))
_REPO_ROOT = os.path.abspath(os.path.join(_HERE, "..", "..", ".."))
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

# seed_driver_users.py is publish-excluded (a customer-tenant script), so it is absent on the
# public mirror; the tests that need it skip there (issue 2026-12-09-mirror-seed-test-imports).
try:
    import seed_driver_users as sdu  # noqa: E402
except ModuleNotFoundError as _exc:
    if _exc.name != "seed_driver_users":
        raise
    sdu = None
_NEEDS_SEED_DRIVER_USERS = pytest.mark.skipif(
    sdu is None, reason="seed_driver_users.py is not published (public mirror)")

_TABLE = "cms-test-storage-vehicles"
_NOW = "2026-10-22T14:00:00+00:00"

# The complete set of fields that seeds may not overwrite on an existing car.
_GUARDED_FIELDS = frozenset({
    "startingFacts",
    "make",
    "model",
    "year",
    "vehicleType",
    "fuelType",
    "purchaseDate",
})


@pytest.fixture
def table(monkeypatch):
    monkeypatch.delenv("AWS_ENDPOINT_URL", raising=False)
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name="us-west-2")
        ddb.create_table(
            TableName=_TABLE,
            KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "vehicleId", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        yield ddb.Table(_TABLE)


def _load_seed_demo_pop_via_moto(table: "boto3.resource") -> "module":
    """Import seed_demo_population inside the active mock_aws context and wire its
    vehicles_table to *table* (the moto table from the calling fixture).

    No MagicMock: the module-level boto3.Session/resource/Table setup in
    seed_demo_population.py makes no real network calls (lazy resources), so it
    succeeds inside mock_aws with fake credentials.  We then patch the module's
    vehicles_table attribute to the caller's moto table so that _put_vehicle writes
    go to the right table.

    Confirmed: _put_vehicle only touches vehicles_table (not manifests_table or
    fleets_table), so no additional patching is needed.
    """
    if "seed_demo_population" in sys.modules:
        del sys.modules["seed_demo_population"]
    mod = importlib.import_module("seed_demo_population")
    mod.vehicles_table = table
    return mod


# ── Helpers ───────────────────────────────────────────────────────────────

def _marcus_persona():
    return next(
        p for p in sdu.DEMO_PERSONAS
        if (p.get("vehicle") or {}).get("vehicleId") == "MRDN0000000000015"
    )


_STARTING_FACTS_FIXTURE = {
    "inServiceDate": "2023-05-20",
    "startOdometerMi": Decimal("7"),
    "batteryCapacityKwh": Decimal("118"),
    "batteryStartSohPct": Decimal("100"),
    "tireFitDate": "2023-05-20",
    "make": "Meridian",
    "model": "Azimuth",
    "modelYear": Decimal("2023"),
    "bodyType": "sedan",
    "powertrain": "electric",
}


# ── seed_driver_users.py ──────────────────────────────────────────────────

@_NEEDS_SEED_DRIVER_USERS
def test_seed_driver_users_overwrite_leaves_guarded_identity_fields_intact(table) -> None:
    """Marcus's overwrite path (overwrite=True) must NOT change make/model/year/
    vehicleType/fuelType/purchaseDate on an existing row.

    Anti-vacuity: all six guarded-identity values in the fixture differ from the seed,
    so a spurious pass is impossible.
    """
    existing = {
        "vehicleId": "MRDN0000000000015",
        "make": "NotMeridian",          # seed writes "Meridian"
        "model": "NotAzimuth",          # seed writes "Azimuth"
        "year": Decimal("2020"),        # seed writes 2023
        "vehicleType": "Van",           # initial-only: seed carries "Sedan"; existing row kept
        "fuelType": "gasoline",         # seed writes "electric"
        "purchaseDate": "2020-01-01",   # seed writes "2023-05-20"
        "sold_to": "CUST-LIVE",
        "lastSeenAt": "2026-10-22T12:00:00Z",
    }
    table.put_item(Item=existing)

    persona = _marcus_persona()
    assert persona["vehicle"].get("overwrite") is True, "anti-vacuity: must be overwrite path"

    sdu._put_demo_vehicle_row(table, persona, _NOW, dry_run=False)

    after = table.get_item(Key={"vehicleId": "MRDN0000000000015"}, ConsistentRead=True)["Item"]

    for field in ("make", "model", "year", "vehicleType", "fuelType", "purchaseDate"):
        assert after[field] == existing[field], (
            f"seed_driver_users overwrite must not change {field!r} on an existing row. "
            f"Got {after[field]!r}, expected {existing[field]!r}. "
            f"Task 2.2 adds {field!r} to SEED_INITIAL_ONLY_FIELDS."
        )


@_NEEDS_SEED_DRIVER_USERS
def test_seed_driver_users_overwrite_leaves_starting_facts_intact(table) -> None:
    """Marcus's overwrite path already preserves startingFacts (update_item does not touch
    unmentioned fields).  This test pins the property so a future change cannot
    accidentally break it — no xfail needed because the behavior is correct today.

    The SEED_INITIAL_ONLY_FIELDS membership check is deliberately omitted: the moto
    behaviour check here covers the property without pinning an implementation detail
    (per review.md W7 guidance).
    """
    existing = {
        "vehicleId": "MRDN0000000000015",
        "make": "Meridian",
        "model": "Azimuth",
        "year": Decimal("2023"),
        "vehicleType": "Pickup",
        "fuelType": "electric",
        "purchaseDate": "2023-05-20",
        "startingFacts": _STARTING_FACTS_FIXTURE,
        "sold_to": "CUST-LIVE",
    }
    table.put_item(Item=existing)

    persona = _marcus_persona()
    sdu._put_demo_vehicle_row(table, persona, _NOW, dry_run=False)

    after = table.get_item(Key={"vehicleId": "MRDN0000000000015"}, ConsistentRead=True)["Item"]
    assert after.get("startingFacts") == _STARTING_FACTS_FIXTURE, (
        "startingFacts must be preserved; seed_driver_users must not overwrite it. "
        "Task 2.2 ensures startingFacts is skipped on overwrite."
    )


# ── seed_demo_population.py — force=True ─────────────────────────────────

def test_seed_demo_population_force_leaves_starting_facts_intact(table) -> None:
    """_put_vehicle(force=True) must not delete or overwrite startingFacts.

    Currently force=True does vehicles_table.put_item(Item={...}) which REPLACES the
    row, deleting startingFacts because it is not in the new item dict.
    Task 2.2 changes force=True to a guarded update_item that skips startingFacts.

    No MagicMock: uses the moto table from the ``table`` fixture directly.
    _put_vehicle only touches vehicles_table; no other module-level table is involved.
    """
    mod = _load_seed_demo_pop_via_moto(table)

    existing_vid = "MRDN0000001000001"
    existing = {
        "vehicleId": existing_vid,
        "make": "Meridian",
        "model": "Azimuth",
        "year": Decimal("2025"),
        "vehicleType": "SUV",
        "fuelType": "electric",
        "purchaseDate": "2024-01-15",
        "startingFacts": _STARTING_FACTS_FIXTURE,
        "producer": "meridian",
        "sold_to": "CUST-LIVE",
    }
    table.put_item(Item=existing)

    new_vehicles = mod._new_onboard_vehicles(1)
    v = new_vehicles[0]
    assert v["vehicleId"] == existing_vid, "anti-vacuity: must target the existing row"

    mod._put_vehicle(v, dry_run=False, force=True)

    after = table.get_item(Key={"vehicleId": existing_vid}, ConsistentRead=True)["Item"]
    assert after.get("startingFacts") == _STARTING_FACTS_FIXTURE, (
        "force=True must not wipe startingFacts. "
        "Current put_item replacement deletes it; task 2.2 fixes this."
    )


def test_seed_demo_population_force_leaves_guarded_identity_fields_intact(table) -> None:
    """_put_vehicle(force=True) must not overwrite make/model/year/vehicleType/fuelType/
    purchaseDate on an existing row.

    Anti-vacuity: all six guarded values in the fixture differ from what the seed would write,
    so a spurious pass is impossible.

    No MagicMock: uses the moto table directly.
    """
    mod = _load_seed_demo_pop_via_moto(table)

    existing_vid = "MRDN0000001000001"
    existing = {
        "vehicleId": existing_vid,
        "make": "NotMeridian",        # seed writes "Meridian"
        "model": "NotAzimuth",        # seed writes a Meridian model
        "year": Decimal("2000"),      # seed writes a recent year
        "vehicleType": "Van",         # seed writes various types
        "fuelType": "gasoline",       # seed writes "electric" or "hybrid"
        "purchaseDate": "2000-01-01", # seed writes a recent date
        "producer": "meridian",
    }
    table.put_item(Item=existing)

    new_vehicles = mod._new_onboard_vehicles(1)
    v = new_vehicles[0]

    mod._put_vehicle(v, dry_run=False, force=True)

    after = table.get_item(Key={"vehicleId": existing_vid}, ConsistentRead=True)["Item"]
    for field in ("make", "model", "year", "vehicleType", "fuelType", "purchaseDate"):
        assert after[field] == existing[field], (
            f"force=True must not overwrite {field!r} on an existing row. "
            f"Got {after[field]!r}, expected {existing[field]!r}. "
            f"Task 2.2 adds {field!r} to the force-update guard."
        )


# ── backfill_vehicle_models.py — must have retirement guard ───────────────

def test_backfill_vehicle_models_refuses_with_2_and_touches_no_table(
    monkeypatch, capsys
) -> None:
    """backfill_vehicle_models.py main() must return / exit 2, print 'retired' to stderr,
    and never call any boto3 write — for every invocation.

    Copied from test_seed_meridian_fleet_retired.py (the spec's named precedent).
    Patches boto3.Session/client/resource to explode rather than module-level table
    attributes (which are lazy and may not be set when the retirement guard fires).

    Mutation: make main() return 0 → assert result == 2 fails.
    """
    import backfill_vehicle_models as mod

    calls: list[str] = []

    class _ExplodingBoto3:
        def __getattr__(self, attr):
            def _call(*args, **kwargs):
                calls.append(attr)
                raise AssertionError(f"boto3.{attr} called by a retired script")
            return _call

    _exploding = _ExplodingBoto3()
    monkeypatch.setattr("boto3.Session", lambda *a, **kw: _exploding)
    monkeypatch.setattr("boto3.client", lambda *a, **kw: (_ for _ in ()).throw(
        AssertionError("boto3.client called by a retired script")))
    monkeypatch.setattr("boto3.resource", lambda *a, **kw: (_ for _ in ()).throw(
        AssertionError("boto3.resource called by a retired script")))

    for argv in (
        [],
        ["--apply"],
        ["--stage", "staging"],
    ):
        monkeypatch.setattr(sys, "argv", ["backfill_vehicle_models.py", *argv])
        calls.clear()
        try:
            result = mod.main(argv)
        except SystemExit as exc:
            result = exc.code
        assert result == 2, (
            f"backfill_vehicle_models.py main({argv!r}) must return 2 (retired). "
            f"Got {result!r}. "
            "Task 2.2 adds a retirement guard at the top of main()."
        )
        assert not calls, (
            f"backfill_vehicle_models.py called boto3 for argv={argv!r}: "
            f"{calls}. Retired scripts must touch no AWS resource."
        )

    out_err = capsys.readouterr()
    assert "retired" in (out_err.out + out_err.err).lower(), (
        "backfill_vehicle_models.py must print 'retired' to stdout or stderr. "
        "Got neither. Task 2.2 adds the message."
    )

    _MAKEFILE = Path(_SCRIPTS).parent / "Makefile"
    if _MAKEFILE.exists():
        text = _MAKEFILE.read_text()
        assert "backfill_vehicle_models.py" not in text, (
            "Makefile still references backfill_vehicle_models.py. "
            "Task 2.2 removes the target."
        )


def test_reshape_demo_fleets_refuses_with_2_and_touches_no_table(
    monkeypatch, capsys
) -> None:
    """reshape_demo_fleets.py main() must return / exit 2, print 'retired' to stderr,
    and never call any boto3 write — including for argv that gets past argparse.

    Copied from test_seed_meridian_fleet_retired.py (spec's named precedent).
    AST-based check (prior version) rejected ``return 2`` and accepted
    ``if False: sys.exit(2)``.  Behavioural check is authoritative.

    Uses ['--stage','staging','--region','us-west-2','--dry-run'] to get past
    argparse (which requires --stage and --region), so that "touches no table"
    is actually exercised rather than being caught in the argparse error path.

    Patches boto3.Session/client/resource to explode rather than module-level
    table attributes (per W6 review fix direction).

    Mutation: make main() call argparse first → retirement guard fires after
    argparse → boto3 may be called → calls list non-empty → fails.
    """
    import reshape_demo_fleets as mod

    calls: list[str] = []

    def _exploding_session(*args, **kwargs):
        calls.append("Session")
        raise AssertionError("boto3.Session called by a retired script")

    def _exploding_client(*args, **kwargs):
        calls.append("client")
        raise AssertionError("boto3.client called by a retired script")

    def _exploding_resource(*args, **kwargs):
        calls.append("resource")
        raise AssertionError("boto3.resource called by a retired script")

    monkeypatch.setattr("boto3.Session", _exploding_session)
    monkeypatch.setattr("boto3.client", _exploding_client)
    monkeypatch.setattr("boto3.resource", _exploding_resource)

    for argv in (
        [],
        # Full args that get past argparse — the retirement guard must fire BEFORE
        # any network call so "touches no table" is exercised, not just argparse.
        ["--stage", "staging", "--region", "us-west-2", "--dry-run"],
        ["--stage", "staging", "--region", "us-west-2", "--print-plan"],
    ):
        monkeypatch.setattr(sys, "argv", ["reshape_demo_fleets.py", *argv])
        calls.clear()
        # main() may sys.exit(2) or return 2; either is acceptable.
        try:
            result = mod.main()
        except SystemExit as exc:
            result = exc.code
        assert result == 2, (
            f"reshape_demo_fleets.py main() must exit/return 2 (retired) for argv={argv!r}. "
            f"Got {result!r}. Task 2.2 adds a retirement guard at the top of main()."
        )
        assert not calls, (
            f"reshape_demo_fleets.py called boto3 for argv={argv!r}: "
            f"{calls}. Retired scripts must touch no AWS resource."
        )

    out_err = capsys.readouterr()
    assert "retired" in (out_err.out + out_err.err).lower(), (
        "reshape_demo_fleets.py must print 'retired' to stdout or stderr. "
        "Task 2.2 adds the message."
    )

    _MAKEFILE = Path(_SCRIPTS).parent / "Makefile"
    if _MAKEFILE.exists():
        text = _MAKEFILE.read_text()
        assert "reshape_demo_fleets.py" not in text, (
            "Makefile still references reshape_demo_fleets.py. "
            "Task 2.2 removes the target."
        )


# ── create-path writes startingFacts (spec § D1 write-once) ──────────────

def test_seed_demo_population_create_writes_starting_facts(table) -> None:
    """On a create (force=False, no existing row), _put_vehicle writes startingFacts via
    vehicle_starting_facts.write_starting_facts (write-once).

    seed_demo_population.py is in _STARTING_FACTS_WRITERS per the write guard.
    Mutation: drop the write_starting_facts call from the create path → startingFacts
    absent → assertion fails.
    """
    mod = _load_seed_demo_pop_via_moto(table)

    new_vehicles = mod._new_onboard_vehicles(1)
    v = new_vehicles[0]
    assert v["vehicleId"] == "MRDN0000001000001", "anti-vacuity: targets first onboard vehicle"

    mod._put_vehicle(v, dry_run=False, force=False)

    after = table.get_item(
        Key={"vehicleId": "MRDN0000001000001"}, ConsistentRead=True
    )["Item"]
    assert "startingFacts" in after, (
        "seed_demo_population _put_vehicle (create path) must write startingFacts "
        "via vehicle_starting_facts.write_starting_facts (write-once). "
        "Task 2.2 adds the call after the successful put_item."
    )


@_NEEDS_SEED_DRIVER_USERS
def test_seed_driver_users_create_writes_starting_facts(table) -> None:
    """On a create (no existing row), _put_demo_vehicle_row writes startingFacts via
    vehicle_starting_facts.write_starting_facts (write-once).

    seed_driver_users.py is in _STARTING_FACTS_WRITERS per the write guard.
    Mutation: drop the write_starting_facts call from the create path → startingFacts
    absent → assertion fails.
    """
    persona = _marcus_persona()
    assert persona["vehicle"].get("create") is True, "anti-vacuity: must be create path"

    sdu._put_demo_vehicle_row(table, persona, _NOW, dry_run=False)

    after = table.get_item(
        Key={"vehicleId": "MRDN0000000000015"}, ConsistentRead=True
    )["Item"]
    assert "startingFacts" in after, (
        "seed_driver_users _put_demo_vehicle_row (create path) must write startingFacts "
        "via vehicle_starting_facts.write_starting_facts (write-once). "
        "Task 2.2 adds the call after the successful put_item."
    )


# ── seed_demo_population.py — vehicleType / bodyType relationship ─────────

def test_seed_demo_population_create_azimuth_vehicletype_matches_bodytypetitle(
    table,
) -> None:
    """After create, an Azimuth vehicle's top-level vehicleType is "Sedan" — the title-case
    form write_starting_facts mirrors from startingFacts.bodyType per decision 1
    (2026-10-23 ~00:05Z): ``vehicleType == bodyType.title()``.

    Mutation: drop the write_starting_facts call from the create path → startingFacts
    absent → the startingFacts assertion fails before the vehicleType check.
    """
    mod = _load_seed_demo_pop_via_moto(table)

    # MRDN0000001000005 is an Azimuth (index 4 in the 6-model cycle).
    new_vehicles = mod._new_onboard_vehicles(5)
    v = new_vehicles[4]
    assert v["model"] == "Azimuth", "anti-vacuity: must be an Azimuth"
    assert v["vehicleId"] == "MRDN0000001000005"

    mod._put_vehicle(v, dry_run=False, force=False)

    after = table.get_item(
        Key={"vehicleId": "MRDN0000001000005"}, ConsistentRead=True
    )["Item"]
    assert "startingFacts" in after, "create path must write startingFacts"
    body_type = after["startingFacts"].get("bodyType")
    assert body_type == "sedan", f"Azimuth bodyType must be 'sedan'; got {body_type!r}"
    assert after.get("vehicleType") == body_type.title(), (
        "vehicleType must equal startingFacts.bodyType after create. "
        f"Got vehicleType={after.get('vehicleType')!r}, bodyType={body_type!r}."
    )


# ── W5: --force reports "exists" and leaves the row byte-identical ────────

def test_seed_demo_population_force_row_is_byte_identical(table) -> None:
    """_put_vehicle(force=True) on an existing row writes nothing — the whole row
    is byte-identical before and after, including every non-guarded field.

    spec § D1: "--force loses the power to overwrite an existing car." It
    reports 'exists'; the non-guarded live fields (odometer, fuelLevel, etc.)
    are never touched.

    Anti-vacuity: the fixture carries live values that differ from what the seed
    would write, so a spurious pass is impossible.

    Mutation: change the no-op path back to _update_existing_vehicle_force →
    non-guarded fields change → row != pre → assertion fails.
    """
    mod = _load_seed_demo_pop_via_moto(table)

    existing_vid = "MRDN0000001000001"
    pre = {
        "vehicleId": existing_vid,
        "make": "NotMeridian",           # guarded — seed writes "Meridian"
        "model": "NotAzimuth",           # guarded
        "year": Decimal("2000"),         # guarded
        "vehicleType": "Van",            # guarded
        "fuelType": "gasoline",          # guarded
        "purchaseDate": "2000-01-01",    # guarded
        "startingFacts": _STARTING_FACTS_FIXTURE,  # guarded
        "producer": "meridian",
        "odometer": Decimal("99999"),    # NOT guarded — live state
        "fuelLevel": Decimal("55"),      # NOT guarded — live state
        "batterySoh": Decimal("88"),     # NOT guarded — live state
        "fleetId": "live-fleet-id",      # NOT guarded — live state
        "sold_to": "CUST-LIVE-ZZZ",
    }
    table.put_item(Item=pre)

    new_vehicles = mod._new_onboard_vehicles(1)
    v = new_vehicles[0]
    assert v["vehicleId"] == existing_vid, "anti-vacuity: must target the existing row"

    result = mod._put_vehicle(v, dry_run=False, force=True)
    assert result == "exists", (
        f"_put_vehicle(force=True) on an existing row must return 'exists', got {result!r}. "
        "spec § D1 removes the force-update path."
    )

    after = table.get_item(Key={"vehicleId": existing_vid}, ConsistentRead=True)["Item"]
    assert after == pre, (
        "force=True must leave the existing row byte-identical. "
        f"Differences: { {k: (pre.get(k), after.get(k)) for k in set(pre)|set(after) if pre.get(k) != after.get(k)} }"
    )


# ── W6: retired scripts exit with process status 2 ────────────────────────

def _run_script_subprocess(script_name: str, argv: list[str]) -> subprocess.CompletedProcess:
    """Run a script file from _SCRIPTS as a subprocess with AWS_* unset."""
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("AWS_")}
    env["AWS_ACCESS_KEY_ID"] = "testing"
    env["AWS_SECRET_ACCESS_KEY"] = "testing"
    return subprocess.run(
        [sys.executable, os.path.join(_SCRIPTS, script_name), *argv],
        capture_output=True,
        text=True,
        env=env,
        cwd=_SCRIPTS,
    )


def test_reshape_demo_fleets_process_exits_2() -> None:
    """Running reshape_demo_fleets.py as a process must exit 2 (retired).

    The in-process test (test_reshape_demo_fleets_refuses_with_2_and_touches_no_table)
    checks main()'s return value.  This test checks the actual OS exit code, so the
    __main__ block's ``sys.exit(main())`` is exercised.

    W6: The review found the __main__ block called ``main()`` without sys.exit, so the
    process exited 0.  The fix is ``sys.exit(main())``.

    Mutation: change ``sys.exit(main())`` back to ``main()`` → process exits 0 → assertion
    fails.
    """
    for argv in (
        [],
        ["--stage", "staging", "--region", "us-west-2", "--dry-run"],
    ):
        result = _run_script_subprocess("reshape_demo_fleets.py", argv)
        assert result.returncode == 2, (
            f"reshape_demo_fleets.py (argv={argv!r}) must exit 2 as a process (retired). "
            f"Got exit code {result.returncode}. "
            "stderr: " + result.stderr[:200]
        )
        assert "retired" in (result.stdout + result.stderr).lower(), (
            "reshape_demo_fleets.py must print 'retired'. "
            f"stdout={result.stdout[:100]!r} stderr={result.stderr[:100]!r}"
        )


def test_backfill_vehicle_models_process_exits_2() -> None:
    """Running backfill_vehicle_models.py as a process must exit 2 (retired).

    W6: the in-process test checks main()'s return value only.  This test checks
    the OS exit code, catching the mutant where ``_sys.exit(main())`` is replaced
    with ``main()`` (the __main__ block returns None and the process exits 0).

    Mutation: change ``_sys.exit(main())`` to ``main()`` → process exits 0 →
    assertion fails.
    """
    for argv in (
        [],
        ["--stage", "staging"],
        ["--apply"],
    ):
        result = _run_script_subprocess("backfill_vehicle_models.py", argv)
        assert result.returncode == 2, (
            f"backfill_vehicle_models.py (argv={argv!r}) must exit 2 as a process (retired). "
            f"Got exit code {result.returncode}. "
            "stderr: " + result.stderr[:200]
        )
        assert "retired" in (result.stdout + result.stderr).lower(), (
            "backfill_vehicle_models.py must print 'retired'. "
            f"stdout={result.stdout[:100]!r} stderr={result.stderr[:100]!r}"
        )
