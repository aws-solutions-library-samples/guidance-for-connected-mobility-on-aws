# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Red tests for the starting-facts correction script (vehicle_starting_facts.py).

Spec: `.kiro/specs/2026-10-22-vehicle-data-consistency/spec.md` § D1, decision 6.
Implementation task: 2.1 (vehicle_starting_facts.py + enroll_demo_fleets_stage1.py changes).

All cases are ``xfail(strict=True, reason="vehicle-data-consistency task 2.1")`` because
``vehicle_starting_facts.py`` does not exist yet.  Each test body is the complete, correct
acceptance criterion; the ImportError from the missing module makes it fail today.

WRITE-ONCE MUTATION GATE
------------------------
``test_write_once_second_write_raises_condition_failed`` is the write-once property gate.
If the ``ConditionExpression="attribute_not_exists(startingFacts)"`` kwarg is dropped from
the ``update_item`` call in ``vehicle_starting_facts.write_starting_facts()``:

    The second call will SUCCEED instead of raising ``ConditionalCheckFailedException``,
    and the ``pytest.raises(ClientError)`` block will raise ``Failed: DID NOT RAISE``
    (pytest.raises re-raises if the expected exception was not raised), making the test fail.

To verify the mutation manually:
  1. In vehicle_starting_facts.py, remove the ConditionExpression kwarg.
  2. Re-run this test; the ``pytest.raises`` block must fail.
  3. Restore the kwarg; the test must pass again.
"""
from __future__ import annotations

import os
import sys
import hashlib
import struct
from decimal import Decimal

import boto3
import pytest
from moto import mock_aws

_HERE = os.path.dirname(os.path.abspath(__file__))
_SCRIPTS = os.path.abspath(os.path.join(_HERE, ".."))
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

_TABLE = "cms-test-storage-vehicles"

# The spec § D1 fields that startingFacts must carry — no more, no less.
_STARTING_FACTS_FIELDS = frozenset({
    "inServiceDate",
    "startOdometerMi",
    "batteryCapacityKwh",
    "batteryStartSohPct",
    "tireFitDate",
    "make",
    "model",
    "modelYear",
    "bodyType",
    "powertrain",
})

_KNOWN_FACTS = {
    "inServiceDate": "2024-01-15",
    "startOdometerMi": Decimal("12"),
    "batteryCapacityKwh": Decimal("118"),
    "batteryStartSohPct": Decimal("100"),
    "tireFitDate": "2024-01-15",
    "make": "Meridian",
    "model": "Azimuth",
    "modelYear": Decimal("2025"),
    "bodyType": "sedan",        # spec.md § D1: "Azimuth: sedan, electric" (lowercase)
    "powertrain": "electric",
}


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


def _existing_row(vehicle_id="VEH-TEST-0001", **extra) -> dict:
    return {
        "vehicleId": vehicle_id,
        "make": "Meridian",
        "model": "Azimuth",
        "year": Decimal("2025"),
        "vehicleType": "Pickup",
        "fuelType": "diesel",
        "purchaseDate": "2024-01-15",
        **extra,
    }


# ---------------------------------------------------------------------------
# Import-presence test — fails with ImportError until task 2.1 creates the module
# ---------------------------------------------------------------------------

def test_module_importable() -> None:
    """vehicle_starting_facts.py must be importable; fails until task 2.1 creates it."""
    import vehicle_starting_facts  # noqa: F401


# ---------------------------------------------------------------------------
# Write-once property (the mutation gate)
# ---------------------------------------------------------------------------

def test_write_once_second_write_raises_condition_failed(table) -> None:
    """startingFacts must be guarded by attribute_not_exists(startingFacts).

    If the ConditionExpression is dropped from write_starting_facts(), the second call
    succeeds instead of raising ConditionalCheckFailedException, and pytest.raises fails
    with "DID NOT RAISE <ClientError>".  That is how the mutation is caught.
    """
    import vehicle_starting_facts  # ImportError until task 2.1

    from botocore.exceptions import ClientError

    table.put_item(Item=_existing_row())

    # First write must succeed.
    vehicle_starting_facts.write_starting_facts(table, "VEH-TEST-0001", _KNOWN_FACTS)
    after = table.get_item(Key={"vehicleId": "VEH-TEST-0001"}, ConsistentRead=True)["Item"]
    assert "startingFacts" in after, "First write must persist startingFacts"

    # Second write must raise ConditionalCheckFailedException (the write-once guard).
    with pytest.raises(ClientError) as exc_info:
        vehicle_starting_facts.write_starting_facts(table, "VEH-TEST-0001", _KNOWN_FACTS)
    assert exc_info.value.response["Error"]["Code"] == "ConditionalCheckFailedException", (
        "Second write must fail with ConditionalCheckFailedException. "
        "Drop attribute_not_exists(startingFacts) → second write succeeds → DID NOT RAISE."
    )


# ---------------------------------------------------------------------------
# Dry-run must not write
# ---------------------------------------------------------------------------

def test_dry_run_does_not_write(table) -> None:
    """Default / dry-run mode must never write to the table."""
    import vehicle_starting_facts  # ImportError until task 2.1

    table.put_item(Item=_existing_row())

    vehicle_starting_facts.write_starting_facts(
        table, "VEH-TEST-0001", _KNOWN_FACTS, dry_run=True
    )

    after = table.get_item(Key={"vehicleId": "VEH-TEST-0001"}, ConsistentRead=True)["Item"]
    assert "startingFacts" not in after, "Dry run must not write startingFacts"


# ---------------------------------------------------------------------------
# Only the named fields are written; all other top-level fields are preserved
# ---------------------------------------------------------------------------

def test_write_preserves_all_other_top_level_fields(table) -> None:
    """write_starting_facts must preserve every unrelated top-level field.

    write_starting_facts writes startingFacts AND the mirror top-level fields
    (make, model, vehicleType/bodyType, fuelType/powertrain, modelYear, purchaseDate/
    inServiceDate — per spec § D1 'must equal startingFacts').  All OTHER fields
    (sold_to, lastSeenAt, faultState, connectionStatus) must be untouched.
    The call must use update_item, not a full put_item that would wipe unrelated fields.
    """
    import vehicle_starting_facts  # ImportError until task 2.1

    row = _existing_row(
        sold_to="CUST-001",
        lastSeenAt="2026-10-22T12:00:00Z",
        faultState={"active": 2},
        connectionStatus="connected",
    )
    table.put_item(Item=row)

    vehicle_starting_facts.write_starting_facts(table, "VEH-TEST-0001", _KNOWN_FACTS)

    after = table.get_item(Key={"vehicleId": "VEH-TEST-0001"}, ConsistentRead=True)["Item"]
    assert after.get("sold_to") == "CUST-001", "sold_to must be preserved"
    assert after.get("lastSeenAt") == "2026-10-22T12:00:00Z", "lastSeenAt must be preserved"
    assert after.get("faultState") == {"active": 2}, "faultState must be preserved"
    assert after.get("connectionStatus") == "connected", "connectionStatus must be preserved"
    assert after.get("startingFacts") == _KNOWN_FACTS, "startingFacts must match"


# ---------------------------------------------------------------------------
# startingFacts contains exactly the spec § D1 fields
# ---------------------------------------------------------------------------

def test_derive_starting_facts_produces_exactly_d1_fields(table) -> None:
    """derive_starting_facts() must return exactly the spec § D1 field set — no extras, no omissions."""
    import vehicle_starting_facts  # ImportError until task 2.1

    row = _existing_row(purchaseDate="2024-01-15")
    facts = vehicle_starting_facts.derive_starting_facts(row)

    missing = _STARTING_FACTS_FIELDS - set(facts.keys())
    extra = set(facts.keys()) - _STARTING_FACTS_FIELDS
    assert not missing, f"startingFacts is missing fields from spec § D1: {missing}"
    assert not extra, f"startingFacts has undeclared extra fields: {extra}"


# ---------------------------------------------------------------------------
# Q2: Azimuths become electric sedans
# ---------------------------------------------------------------------------

def test_azimuth_derives_sedan_electric() -> None:
    """Q2 (approved): the Azimuth's startingFacts must have bodyType=Sedan, powertrain=electric.

    The current row may say vehicleType='Pickup' and fuelType='diesel' (per V14);
    derive_starting_facts overrides both for the Azimuth model.
    """
    import vehicle_starting_facts  # ImportError until task 2.1

    row = {
        "vehicleId": "VEH-TEST-AZ",
        "make": "Meridian",
        "model": "Azimuth",
        "year": Decimal("2025"),
        "vehicleType": "Pickup",   # wrong label — must be overridden
        "fuelType": "diesel",      # wrong — must be overridden
        "purchaseDate": "2024-01-15",
    }
    facts = vehicle_starting_facts.derive_starting_facts(row)

    assert facts["bodyType"] == "sedan", (
        "Azimuth must have bodyType='sedan' (spec.md § D1: 'Azimuth: sedan, electric'; lowercase)"
    )
    assert facts["powertrain"] == "electric", (
        "Azimuth must have powertrain='electric' (spec § D1 Q2, approved)"
    )


# ---------------------------------------------------------------------------
# No placeholder zeros or hundreds
# ---------------------------------------------------------------------------

def test_missing_purchase_date_leaves_in_service_date_absent_not_zeroed() -> None:
    """A row with no purchaseDate must produce startingFacts.inServiceDate=None, not ''.

    The spec § D1: 'for the 103 without one, ADP's in_service_date where it exists,
    else absent.'  derive_starting_facts must never substitute a zero-date placeholder.
    """
    import vehicle_starting_facts  # ImportError until task 2.1

    row = {
        "vehicleId": "VEH-TEST-NODATE",
        "make": "Meridian",
        "model": "Azimuth",
        "year": Decimal("2025"),
        # no purchaseDate
    }
    facts = vehicle_starting_facts.derive_starting_facts(row)

    isd = facts.get("inServiceDate")
    assert isd is None, (
        "inServiceDate must be absent / None when purchaseDate is missing. "
        f"Got {isd!r}. "
        "Empty string is also a placeholder — the spec says 'absent'; use None only. "
        "Never use a zero-date or empty-string placeholder."
    )


# ---------------------------------------------------------------------------
# W7: derive_starting_facts must accept ADP inputs (battery size, ADP in-service
#     fallback, start-odometer hash formula) — spec § D1
# ---------------------------------------------------------------------------

def test_derive_starting_facts_uses_adp_in_service_date() -> None:
    """derive_starting_facts uses adp_in_service_date kwarg for the 103 cars without purchaseDate.

    Spec § D1: 'for the 103 without one, ADP's in_service_date where it exists, else absent.'
    When purchaseDate is missing from the row but adp_in_service_date is provided via
    vehicle_identity, that date must be used as inServiceDate.

    Mutation: ignore adp_in_service_date → inServiceDate is None for the 103 cars → fails.
    """
    import vehicle_starting_facts  # ImportError until task 2.1

    row = {
        "vehicleId": "VEH-TEST-NODATE",
        "make": "Meridian",
        "model": "Azimuth",
        "year": Decimal("2025"),
        # no purchaseDate — one of the 103 cars
    }
    vehicle_identity = {
        "battery_pack_kwh": Decimal("118"),
        "in_service_date": "2023-11-15",  # ADP's own figure for this VIN
    }
    facts = vehicle_starting_facts.derive_starting_facts(row, vehicle_identity=vehicle_identity)

    assert facts.get("inServiceDate") == "2023-11-15", (
        "inServiceDate must come from vehicle_identity.in_service_date when purchaseDate "
        "is absent. "
        f"Got {facts.get('inServiceDate')!r}. "
        "Mutation: ignore adp_in_service_date → None returned → fails."
    )

    # Positive control: when vehicle_identity has no in_service_date and no purchaseDate,
    # inServiceDate must be absent/None (not zeroed, not defaulted).
    vi_no_date = {"battery_pack_kwh": Decimal("118")}
    facts_no_date = vehicle_starting_facts.derive_starting_facts(row, vehicle_identity=vi_no_date)
    assert facts_no_date.get("inServiceDate") is None, (
        "inServiceDate must be None when neither purchaseDate nor "
        "vehicle_identity.in_service_date is present. "
        "Never substitute a zero-date or empty-string placeholder."
    )



def test_derive_starting_facts_uses_adp_battery_size() -> None:
    """derive_starting_facts uses vehicle_identity.battery_pack_kwh for battery size.

    Spec § D1: 'Battery size: ADP vehicle_identity.battery_pack_kwh (118 kWh for most
    Azimuths). The live planner's 75 kWh default and seeded values go away.'
    derive_starting_facts must accept a vehicle_identity kwarg; when present it takes
    precedence over any row value.

    Mutation: pass vehicle_identity=None → batteryCapacityKwh must not equal 118.
    """
    import vehicle_starting_facts  # ImportError until task 2.1

    row = _existing_row(purchaseDate="2024-01-15")
    vehicle_identity = {"battery_pack_kwh": Decimal("118")}
    facts = vehicle_starting_facts.derive_starting_facts(row, vehicle_identity=vehicle_identity)

    assert facts.get("batteryCapacityKwh") == Decimal("118"), (
        "batteryCapacityKwh must come from vehicle_identity.battery_pack_kwh when provided. "
        f"Got {facts.get('batteryCapacityKwh')!r}."
    )

    # Positive control: with no vehicle_identity and no row value, batteryCapacityKwh is None.
    row_no_battery = _existing_row()
    facts_no_identity = vehicle_starting_facts.derive_starting_facts(row_no_battery)
    assert facts_no_identity.get("batteryCapacityKwh") is None, (
        "batteryCapacityKwh must be None when vehicle_identity is absent and row has none. "
        "Never substitute a placeholder value."
    )


def test_derive_starting_facts_start_odometer_hash_is_deterministic() -> None:
    """startOdometerMi uses the spec hash formula — deterministic and exact for the fixture VIN.

    Spec § D1: startOdometerMi = 5 + sha256('start-odo|<vin>')[:4] / 2^32 * 35 mi
    where [:4] means the first 4 bytes (equivalently, the first 8 hex characters).
    Two calls with the same row must return the same value.
    The result must equal the formula-derived value (not just be in [5, 40]).

    Mutation: return a constant like 20 → passes range check but fails exact-value check.
    """
    import vehicle_starting_facts  # ImportError until task 2.1

    _vin = "MRDAZ01S0SC02GPD4"
    row = _existing_row(purchaseDate="2024-01-15", vin=_vin)
    facts1 = vehicle_starting_facts.derive_starting_facts(row)
    facts2 = vehicle_starting_facts.derive_starting_facts(row)

    odo = facts1.get("startOdometerMi")
    assert odo is not None, "startOdometerMi must be set (hash formula always produces a value)"
    assert Decimal("5") <= odo <= Decimal("40"), (
        f"startOdometerMi must be in [5, 40] per spec hash formula. Got {odo!r}."
    )
    assert facts2.get("startOdometerMi") == odo, (
        "startOdometerMi must be deterministic: same VIN → same value on every call."
    )

    # Pin the exact formula-derived value so a constant (e.g. 20) cannot pass.
    _digest = hashlib.sha256(f"start-odo|{_vin}".encode()).digest()
    _first4 = struct.unpack(">I", _digest[:4])[0]
    expected_odo = Decimal("5") + Decimal(str(round(_first4 / 2**32 * 35, 6)))
    assert abs(float(odo) - float(expected_odo)) < 0.001, (
        f"startOdometerMi must equal the formula 5 + sha256('start-odo|{_vin}')[:4] / 2^32 * 35. "
        f"Got {float(odo):.4f}, expected ~{float(expected_odo):.4f}. "
        "A constant value (e.g. 20) passes the range check but fails this exact-value check."
    )


# ---------------------------------------------------------------------------
# W7: top-level fields must equal startingFacts (spec § D1)
# ---------------------------------------------------------------------------

def test_top_level_fields_mirror_starting_facts_after_write(table) -> None:
    """After write_starting_facts, top-level make/model/year/vehicleType/fuelType
    must equal the corresponding startingFacts fields.

    Spec § D1: 'The top-level make, model, year, vehicleType, fuelType, purchaseDate stay
    … and must equal startingFacts. Only the enrollment, the seeds on create, and the
    correction script write them.'

    write_starting_facts must SET both startingFacts AND the matching top-level fields in
    the same update_item call so the invariant holds immediately after creation.
    """
    import vehicle_starting_facts  # ImportError until task 2.1

    row = _existing_row()
    table.put_item(Item=row)

    vehicle_starting_facts.write_starting_facts(table, "VEH-TEST-0001", _KNOWN_FACTS)

    after = table.get_item(Key={"vehicleId": "VEH-TEST-0001"}, ConsistentRead=True)["Item"]
    sf = after.get("startingFacts", {})

    assert after.get("make") == sf.get("make"), (
        f"top-level make {after.get('make')!r} must equal startingFacts.make {sf.get('make')!r}"
    )
    assert after.get("model") == sf.get("model"), (
        f"top-level model {after.get('model')!r} must equal startingFacts.model {sf.get('model')!r}"
    )
    # N-W1 fix: vehicleType = body_type_to_vehicle_type(bodyType), not bodyType.title().
    assert after.get("vehicleType") == vehicle_starting_facts.body_type_to_vehicle_type(sf.get("bodyType")), (
        f"top-level vehicleType {after.get('vehicleType')!r} must equal "
        f"body_type_to_vehicle_type({sf.get('bodyType')!r})"
    )
    assert after.get("fuelType") == sf.get("powertrain"), (
        f"top-level fuelType {after.get('fuelType')!r} must equal "
        f"startingFacts.powertrain {sf.get('powertrain')!r}"
    )
    # Spec § D1 also mirrors year/modelYear and purchaseDate/inServiceDate.
    assert after.get("year") == sf.get("modelYear"), (
        f"top-level year {after.get('year')!r} must equal startingFacts.modelYear "
        f"{sf.get('modelYear')!r}"
    )
    assert after.get("purchaseDate") == sf.get("inServiceDate"), (
        f"top-level purchaseDate {after.get('purchaseDate')!r} must equal "
        f"startingFacts.inServiceDate {sf.get('inServiceDate')!r}"
    )

def test_correction_dry_run_does_not_change_existing_starting_facts(table) -> None:
    """The correction function must not change startingFacts in dry-run mode (the default).

    Spec § D1: 'one correction script (backup first, dry run, named fields, --apply) is
    the only way to change it later.' Dry run is the default; changes need --apply.
    """
    import vehicle_starting_facts  # ImportError until task 2.1

    original_facts = dict(_KNOWN_FACTS)
    row = _existing_row(startingFacts=original_facts)
    table.put_item(Item=row)

    field_updates = {"inServiceDate": "2025-06-01"}
    vehicle_starting_facts.correct_starting_facts(
        table, "VEH-TEST-0001", field_updates, dry_run=True
    )

    after = table.get_item(Key={"vehicleId": "VEH-TEST-0001"}, ConsistentRead=True)["Item"]
    assert after.get("startingFacts", {}).get("inServiceDate") == "2024-01-15", (
        "Dry run must not change startingFacts.inServiceDate. "
        "Got a mutated value — correct_starting_facts must default to dry_run=True."
    )


def test_correction_uses_attribute_exists_condition(table, tmp_path) -> None:
    """The correction function must use attribute_exists(startingFacts).

    Spec § D1 (C5 finding): correction writes are updates to an existing startingFacts
    map — they must fail if startingFacts is absent (not yet created).
    attribute_exists prevents accidentally creating startingFacts via the correction path,
    which would skip the write-once audit trail.

    Mutation: drop attribute_exists(startingFacts) from correct_starting_facts() →
    the call succeeds on a row with no startingFacts → second assert fails (startingFacts
    created without going through write_starting_facts).
    """
    import vehicle_starting_facts  # ImportError until task 2.1
    from botocore.exceptions import ClientError

    # Row with no startingFacts — correction must refuse.
    table.put_item(Item=_existing_row())

    with pytest.raises(ClientError) as exc_info:
        vehicle_starting_facts.correct_starting_facts(
            table, "VEH-TEST-0001", {"inServiceDate": "2025-01-01"},
            dry_run=False, backup_path=str(tmp_path / "backup1.json")
        )
    assert exc_info.value.response["Error"]["Code"] == "ConditionalCheckFailedException", (
        "correct_starting_facts must fail with ConditionalCheckFailedException when "
        "startingFacts does not exist on the row. "
        "Mutation: drop attribute_exists(startingFacts) → call succeeds → DID NOT RAISE."
    )

    # Positive control: correction succeeds when startingFacts already exists.
    table.put_item(Item=_existing_row(startingFacts=dict(_KNOWN_FACTS)))
    vehicle_starting_facts.correct_starting_facts(
        table, "VEH-TEST-0001", {"inServiceDate": "2025-06-01"},
        dry_run=False, backup_path=str(tmp_path / "backup2.json")
    )
    after = table.get_item(Key={"vehicleId": "VEH-TEST-0001"}, ConsistentRead=True)["Item"]
    assert after["startingFacts"]["inServiceDate"] == "2025-06-01", (
        "Positive control: correction must update inServiceDate when startingFacts exists."
    )


def test_correction_backup_written_before_update(table, tmp_path) -> None:
    """The correction function must write a backup before modifying startingFacts.

    Spec § D1: 'one correction script (backup first, dry run, named fields, --apply)'.
    The backup must be written first so that if the update_item fails, the original
    values are recoverable.

    The test patches update_item to raise and confirms the backup still exists.
    """
    import vehicle_starting_facts  # ImportError until task 2.1

    original_facts = dict(_KNOWN_FACTS)
    table.put_item(Item=_existing_row(startingFacts=original_facts))

    backup_path = tmp_path / "backup.json"

    # Simulate update_item failure after backup is written.
    _original_update = table.update_item

    call_count = {"n": 0}

    def _failing_update(**kwargs):
        call_count["n"] += 1
        if call_count["n"] == 1:
            raise RuntimeError("simulated update failure")
        return _original_update(**kwargs)

    table.update_item = _failing_update

    try:
        vehicle_starting_facts.correct_starting_facts(
            table, "VEH-TEST-0001", {"inServiceDate": "2025-06-01"},
            dry_run=False, backup_path=str(backup_path)
        )
    except RuntimeError:
        pass  # expected — update was patched to fail

    assert backup_path.exists(), (
        "Backup file must exist even when the update_item call fails. "
        "The backup is written BEFORE the update so recovery is possible."
    )
    import json
    with backup_path.open() as f:
        backed_up = json.load(f)
    assert backed_up.get("vehicleId") == "VEH-TEST-0001", (
        "Backup must contain the vehicle's row before correction."
    )


# ---------------------------------------------------------------------------
# C5 (cycle 2): correction script additional properties
# ---------------------------------------------------------------------------

def test_correction_changes_only_named_field(table, tmp_path) -> None:
    """correct_starting_facts must update only the named field; all other
    startingFacts keys and top-level fields must be unchanged.

    Spec § D1 C5 finding: 'SET startingFacts = :m' replaces the whole map, wiping
    all keys not in the correction dict.  The correct implementation uses
    'SET startingFacts.<field> = :v' to update only the named key.

    Mutation: use 'SET startingFacts = :m' (full map replace) →
      other startingFacts keys vanish → assert fails.
    """
    import vehicle_starting_facts  # ImportError until task 2.1

    original_facts = dict(_KNOWN_FACTS)
    row = _existing_row(startingFacts=original_facts, sold_to="CUST-LIVE")
    table.put_item(Item=row)

    vehicle_starting_facts.correct_starting_facts(
        table, "VEH-TEST-0001", {"inServiceDate": "2025-06-01"},
        dry_run=False, backup_path=str(tmp_path / "backup.json")
    )

    after = table.get_item(Key={"vehicleId": "VEH-TEST-0001"}, ConsistentRead=True)["Item"]
    sf = after.get("startingFacts", {})

    # The corrected field must change.
    assert sf.get("inServiceDate") == "2025-06-01", (
        "Corrected field inServiceDate must be updated."
    )
    # All OTHER startingFacts keys must be unchanged.
    for field in _STARTING_FACTS_FIELDS - {"inServiceDate"}:
        assert sf.get(field) == original_facts.get(field), (
            f"startingFacts.{field} must be unchanged after a one-field correction. "
            f"Got {sf.get(field)!r}, expected {original_facts.get(field)!r}. "
            "Mutation: 'SET startingFacts = :m' wipes all other keys."
        )
    # Top-level fields must be unchanged (sold_to and other non-mirror fields).
    assert after.get("sold_to") == "CUST-LIVE", (
        "Top-level field sold_to must be unchanged after correction."
    )
    # connectionStatus is another non-mirror field that must survive.
    assert after.get("connectionStatus") is None or after.get("connectionStatus") == (
        row.get("connectionStatus")
    ), (
        "Top-level field connectionStatus must be unchanged after correction."
    )


# ---------------------------------------------------------------------------
# C5 residue: main() dry-run gate
# ---------------------------------------------------------------------------


def test_main_no_apply_does_not_write(table, monkeypatch) -> None:
    """main() invoked without --apply must not modify the row.

    Spec § D1: 'dry run by default; --apply required to write.'
    The CLI entry point must refuse to write unless --apply is present.

    Uses monkeypatch to inject the test table so main()'s DDB scan runs against
    the moto-backed table rather than a real-stage table.  Guard is uninstalled
    after the test so it doesn't leak into subsequent tests.

    Mutation: main() writes without --apply →
      startingFacts changes → assert on original value fails.
    """
    import vehicle_starting_facts  # ImportError until task 2.1
    import sys

    original_facts = dict(_KNOWN_FACTS)
    row = _existing_row(startingFacts=original_facts)
    table.put_item(Item=row)

    # Inject the test table and a no-op Athena stub so main() scans the right table.
    class _NoAthena:
        def start_query_execution(self, **kw):
            return {"QueryExecutionId": "no-op-qid"}
        def get_query_execution(self, QueryExecutionId):
            return {"QueryExecution": {"Status": {"State": "SUCCEEDED"}}}
        def get_query_results(self, **kw):
            return {"ResultSet": {"Rows": []}}

    monkeypatch.setattr(vehicle_starting_facts, "_build_clients",
                        lambda stage: (table, _NoAthena()))

    # Call main() without --apply; it must behave as a dry run.
    saved_argv = sys.argv
    try:
        sys.argv = [
            "vehicle_starting_facts.py",
            "--table", _TABLE,
            "--vehicle-id", "VEH-TEST-0001",
            "--field", "inServiceDate=2099-01-01",
        ]
        try:
            vehicle_starting_facts.main()
        except SystemExit:
            pass  # main() may sys.exit(0) after printing the dry-run plan
    finally:
        sys.argv = saved_argv
        # Uninstall the process guard so it doesn't leak into subsequent tests.
        import readonly_guard as _rg
        import boto3
        _rg._uninstall_process_guard_for_tests()
        boto3.DEFAULT_SESSION = None

    after = table.get_item(Key={"vehicleId": "VEH-TEST-0001"}, ConsistentRead=True)["Item"]
    assert after.get("startingFacts", {}).get("inServiceDate") == "2024-01-15", (
        "main() without --apply must not change startingFacts.inServiceDate. "
        "Mutation: main() writes without --apply → inServiceDate changes → fails."
    )


# ---------------------------------------------------------------------------
# C5: correction script — backup first, attribute_exists condition, --apply gate (continued)
# ---------------------------------------------------------------------------

def test_correction_default_is_dry_run(table) -> None:
    """correct_starting_facts without an explicit dry_run kwarg must not write.

    Spec § D1: 'dry run by default; --apply required to write.'
    Calling correct_starting_facts(table, id, updates) with no dry_run kwarg
    must behave as a dry run.

    Mutation: set dry_run default to False →
      write happens → startingFacts changes → assert fails.
    """
    import vehicle_starting_facts  # ImportError until task 2.1

    original_facts = dict(_KNOWN_FACTS)
    row = _existing_row(startingFacts=original_facts)
    table.put_item(Item=row)

    # Call WITHOUT dry_run keyword — must default to dry run.
    vehicle_starting_facts.correct_starting_facts(
        table, "VEH-TEST-0001", {"inServiceDate": "2025-06-01"}
    )

    after = table.get_item(Key={"vehicleId": "VEH-TEST-0001"}, ConsistentRead=True)["Item"]
    assert after.get("startingFacts", {}).get("inServiceDate") == "2024-01-15", (
        "correct_starting_facts default must be dry run: no changes without explicit dry_run=False. "
        "Mutation: default dry_run=False → write happens → inServiceDate changes → fails."
    )


def test_correction_backup_holds_full_old_map(table, tmp_path) -> None:
    """The backup must contain the complete old startingFacts map, not just vehicleId.

    Spec § D1 C5 finding: 'the backup is checked for vehicleId only, not the old values.'
    The backup must include all old startingFacts fields so a reversal is possible.

    Mutation: backup only the vehicleId → assert on old values fails.
    """
    import json
    import vehicle_starting_facts  # ImportError until task 2.1

    original_facts = dict(_KNOWN_FACTS)
    row = _existing_row(startingFacts=original_facts)
    table.put_item(Item=row)

    backup_path = tmp_path / "backup.json"
    vehicle_starting_facts.correct_starting_facts(
        table, "VEH-TEST-0001", {"inServiceDate": "2025-06-01"},
        dry_run=False, backup_path=str(backup_path)
    )

    assert backup_path.exists(), "Backup file must exist after a correction."
    with backup_path.open() as f:
        backed_up = json.load(f)

    assert backed_up.get("vehicleId") == "VEH-TEST-0001", (
        "Backup must contain vehicleId."
    )
    # The backup must preserve the old startingFacts values.
    backed_sf = backed_up.get("startingFacts", {})
    for field, orig_val in original_facts.items():
        # DynamoDB Decimal → float in JSON is acceptable; compare via string.
        assert str(backed_sf.get(field)) == str(orig_val), (
            f"Backup must contain old startingFacts.{field}={orig_val!r}. "
            f"Got {backed_sf.get(field)!r}. "
            "Mutation: backup only vehicleId → old values not recoverable."
        )


def test_backup_failure_leaves_row_untouched(table, tmp_path) -> None:
    """If the backup write fails, the row must be unchanged (no partial correction).

    Spec § D1: 'backup first'; if the backup cannot be written, the correction must
    abort before modifying the row.

    Uses an unwritable directory so any backup write method (open(), Path.write_text(),
    shutil.copy, or a temp-file rename) will fail — not just builtins.open.

    Mutation: write even when backup fails →
      row is modified → assert on original values fails.
    """
    import vehicle_starting_facts  # ImportError until task 2.1
    import os

    original_facts = dict(_KNOWN_FACTS)
    row = _existing_row(startingFacts=original_facts)
    table.put_item(Item=row)

    # Point backup_path into a non-existent subdirectory so any write fails with OSError.
    unwritable_dir = tmp_path / "does_not_exist"
    backup_path = unwritable_dir / "backup_fail.json"
    # Do not create unwritable_dir — any write attempt raises FileNotFoundError.

    try:
        vehicle_starting_facts.correct_starting_facts(
            table, "VEH-TEST-0001", {"inServiceDate": "2025-06-01"},
            dry_run=False, backup_path=str(backup_path)
        )
    except (OSError, FileNotFoundError):
        pass  # expected — backup write must fail

    after = table.get_item(Key={"vehicleId": "VEH-TEST-0001"}, ConsistentRead=True)["Item"]
    assert after.get("startingFacts", {}).get("inServiceDate") == "2024-01-15", (
        "If backup fails, the row must be untouched. "
        "Mutation: correct even on backup failure → row modified → fails."
    )


# ---------------------------------------------------------------------------
# 2.1b: Absent facts stay absent — written map has no None/NULL keys
# ---------------------------------------------------------------------------


def test_written_map_omits_none_keys(table) -> None:
    """The written startingFacts must not contain None/null-valued keys.

    Spec § D1: 'for the 103 without one [purchaseDate], ADP's in_service_date
    where it exists, else absent.'  A row with no purchaseDate and no ADP date
    has no inServiceDate or tireFitDate in the stored map.

    Mutation: skip the None-filter in write_starting_facts → DynamoDB stores
    NULL type for both keys → 'inServiceDate' in sf is True → assert fails.
    """
    import vehicle_starting_facts

    row = {
        "vehicleId": "VEH-NULL-FACTS",
        "make": "Meridian",
        "model": "Azimuth",
        "year": Decimal("2025"),
        # no purchaseDate, no vehicle_identity → inServiceDate and tireFitDate are None
    }
    table.put_item(Item=row)

    facts = vehicle_starting_facts.derive_starting_facts(row)
    assert facts.get("inServiceDate") is None, "pre-check: inServiceDate must be None"

    vehicle_starting_facts.write_starting_facts(table, "VEH-NULL-FACTS", facts)

    stored = table.get_item(
        Key={"vehicleId": "VEH-NULL-FACTS"}, ConsistentRead=True
    )["Item"]
    sf = stored.get("startingFacts", {})

    assert "inServiceDate" not in sf, (
        "A row with no purchase date must not have 'inServiceDate' key in startingFacts. "
        "None values must be omitted from the written map. "
        "Mutation: skip None-filter → key present with NULL type → fails."
    )
    assert "tireFitDate" not in sf, (
        "A row with no purchase date must not have 'tireFitDate' key in startingFacts. "
        "None values must be omitted. "
        "Mutation: skip None-filter → key present with NULL type → fails."
    )


# ---------------------------------------------------------------------------
# 2.1b: correct_starting_facts without backup_path raises before any table call
# ---------------------------------------------------------------------------


def test_correct_starting_facts_no_backup_raises() -> None:
    """correct_starting_facts(dry_run=False, backup_path=None) must raise before
    any table call.

    Spec § D1: 'backup first'. Without a backup path the correction has no
    recovery path if the update fails partway.

    Mutation: drop the backup requirement → function calls the table instead of
    raising → _NeverCallTable.get_item() raises AssertionError, not ValueError →
    pytest.raises(ValueError) fails with 'DID NOT RAISE <ValueError>'.
    """
    import vehicle_starting_facts

    class _NeverCallTable:
        def get_item(self, **kw):
            raise AssertionError(
                "get_item was called without a backup_path — backup was not required"
            )
        def update_item(self, **kw):
            raise AssertionError(
                "update_item was called without a backup_path — backup was not required"
            )

    with pytest.raises((ValueError, TypeError)):
        vehicle_starting_facts.correct_starting_facts(
            _NeverCallTable(), "VEH-001", {"inServiceDate": "2025-01-01"},
            dry_run=False,
            # no backup_path — must raise before any call to _NeverCallTable
        )


# ---------------------------------------------------------------------------
# 2.1b: main() dry-run counts — moto DDB + stubbed Athena
# ---------------------------------------------------------------------------

import boto3  # noqa: E402 — needed for guard test

_MANAGED_ROWS = [
    # row 1: Azimuth, wrong vehicleType/fuelType, no facts, no seeded fields
    {"vehicleId": "VEH-M001", "vin": "MRDAZ01S0SC02GPDA", "model": "Azimuth",
     "vehicleType": "Pickup", "fuelType": "diesel"},
    # row 2: Azimuth, correct type/fuel (title-case vehicleType per decision 1),
    # already has startingFacts (no change needed)
    {"vehicleId": "VEH-M002", "vin": "MRDAZ01S0SC02GPDB", "model": "Azimuth",
     "vehicleType": "Sedan", "fuelType": "electric", "startingFacts": {"x": "y"}},
    # row 3: Azimuth, wrong type, seeded odometer + fuelLevel
    {"vehicleId": "VEH-M003", "vin": "MRDAZ01S0SC02GPDC", "model": "Azimuth",
     "vehicleType": "Pickup", "fuelType": "hybrid",
     "odometer": Decimal("5000"), "fuelLevel": Decimal("0.85")},
    # row 4: Azimuth, wrong type, seeded batterySoh
    {"vehicleId": "VEH-M004", "vin": "MRDAZ01S0SC02GPDD", "model": "Azimuth",
     "vehicleType": "Pickup", "fuelType": "diesel", "batterySoh": Decimal("85")},
]


class _FakeAthena:
    """Minimal Athena stub for main() dry-run tests.

    After W2(a): SELECT returns vin, battery_pack_kwh, in_service_date.
    vin_isd maps VIN → in_service_date string (empty if absent).
    """
    def __init__(self, vin_kwh: dict, vin_isd: dict | None = None):
        self._vin_kwh = vin_kwh
        self._vin_isd = vin_isd or {}

    def start_query_execution(self, **kw):
        return {"QueryExecutionId": "test-exec-1"}

    def get_query_execution(self, QueryExecutionId, **kw):
        return {"QueryExecution": {"Status": {"State": "SUCCEEDED"}}}

    def get_query_results(self, QueryExecutionId, MaxResults=1000, **kw):
        rows = [{"Data": [
            {"VarCharValue": "vin"},
            {"VarCharValue": "battery_pack_kwh"},
            {"VarCharValue": "in_service_date"},
        ]}]
        for vin, kwh in self._vin_kwh.items():
            isd = self._vin_isd.get(vin, "")
            rows.append({"Data": [
                {"VarCharValue": vin},
                {"VarCharValue": str(kwh)},
                {"VarCharValue": isd},
            ]})
        return {"ResultSet": {"Rows": rows}}


class _FakeTable:
    """DDB table stub returning _MANAGED_ROWS in two pages."""
    def __init__(self):
        self._scans = 0

    def scan(self, ConsistentRead=True, ExclusiveStartKey=None):
        if ExclusiveStartKey is None:
            self._scans += 1
            # Return first two rows; signal more pages
            return {"Items": _MANAGED_ROWS[:2], "LastEvaluatedKey": {"_pi": 1}}
        return {"Items": _MANAGED_ROWS[2:]}  # second page — no LastEvaluatedKey


def test_main_dry_run_counts(monkeypatch, capsys) -> None:
    """main() dry-run prints per-field counts computed from the managed rows.

    Uses a stub table and Athena client; no AWS calls.
    """
    import vehicle_starting_facts as vsf
    import readonly_guard as _rg

    vin_kwh = {
        "MRDAZ01S0SC02GPDA": "118",
        "MRDAZ01S0SC02GPDB": "118",
    }
    monkeypatch.setattr(vsf, "_build_clients",
                        lambda stage: (_FakeTable(), _FakeAthena(vin_kwh)))
    try:
        vsf.main(["--stage", "staging",
                  "--athena-output", "s3://test-bucket/results/"])
    finally:
        _rg._uninstall_process_guard_for_tests()
        boto3.DEFAULT_SESSION = None

    out = capsys.readouterr().out
    assert "4" in out, "total rows must be 4"
    # 1 row already has startingFacts
    assert "1" in out, "at least 1 row already carries startingFacts"
    # 3 lineup rows (VEH-M001, VEH-M003, VEH-M004) need vehicleType/fuelType fix
    assert "3" in out, "3 lineup rows with vehicleType/fuelType change"
    # 2 VINs found in ADP
    assert "2" in out, "2 VINs in ADP vehicle_identity"


# ---------------------------------------------------------------------------
# N-W2: dry-run prints lineup/non-lineup/ADP-date counts with exact values
# ---------------------------------------------------------------------------

# One row of each "kind" for the N-W2 / N3-W1 coverage test.
_NW2_ROWS = [
    # row A: non-Azimuth lineup model (Windrose) with wrong vehicleType → n_vt_ft_change=1
    {"vehicleId": "VEH-NC01", "vin": "MRDWND0000000NC01", "model": "Windrose",
     "vehicleType": "Suv",   # wrong: body_type_to_vehicle_type("suv")="SUV"
     "fuelType": "electric",
     "purchaseDate": "2023-01-01"},
    # row B: unknown model (not in the Meridian lineup) → n_non_lineup=1
    {"vehicleId": "VEH-NC02", "vin": "MRDUNK0000000NC02", "model": "Comet",
     "vehicleType": "Sedan", "fuelType": "gasoline",
     "purchaseDate": "2023-01-01"},
    # row C: Azimuth, no purchaseDate; ADP returns in_service_date → n_adp_date=1
    {"vehicleId": "VEH-NC03", "vin": "MRDAZ00000000NC03", "model": "Azimuth",
     "vehicleType": "Sedan", "fuelType": "electric"},
    # row D: a second non-Azimuth row that needs no change and has a purchaseDate —
    # ensures n_vt_ft_change stays at 1 and neither n_adp_date nor n_no_date rises.
    {"vehicleId": "VEH-NC04", "vin": "MRDCRS0000000NC04", "model": "Crestwind",
     "vehicleType": "Sedan", "fuelType": "electric",
     "purchaseDate": "2023-01-01"},
    # row E: Windrose, no purchaseDate; ADP has NO entry → n_no_date=1 (N3-W1).
    {"vehicleId": "VEH-NC05", "vin": "MRDWND0000000NC05", "model": "Windrose",
     "vehicleType": "SUV", "fuelType": "electric"},
]


class _FakeTableNW2:
    """Table stub returning _NW2_ROWS in a single page."""
    def scan(self, **_kw):
        return {"Items": _NW2_ROWS}


def test_main_dry_run_counts_lineup_coverage(monkeypatch, capsys) -> None:
    """main() dry-run prints exact counts for lineup VT/FT changes, non-lineup rows,
    rows taking ADP's in-service date, and rows with no in-service date at all.

    N-W2: the dry run must count all lineup models (not just Azimuth), off-lineup rows.
    N3-W1: the dry run must distinguish rows that GET an ADP in_service_date (row C)
    from rows whose VIN has no ADP entry at all (row E).

    Fixture has exactly one row of each kind so every count is independently
    verifiable.  A count mutant (e.g. hardcoding 0) breaks at least one assertion.

    Row C (MRDAZ00000000NC03): no purchaseDate; ADP returns in_service_date → n_adp_date=1.
    Row E (MRDWND0000000NC05): no purchaseDate; ADP returns nothing → n_no_date=1.
    """
    import vehicle_starting_facts as vsf
    import readonly_guard as _rg

    monkeypatch.setattr(vsf, "_build_clients",
                        lambda stage: (
                            _FakeTableNW2(),
                            # Row C gets an ADP entry with in_service_date; row E does not.
                            _FakeAthena(
                                {"MRDAZ00000000NC03": ""},            # VIN present; kwh empty
                                {"MRDAZ00000000NC03": "2023-01-15"},  # has in_service_date
                            )
                        ))
    try:
        vsf.main(["--stage", "staging",
                  "--athena-output", "s3://test-bucket/results/"])
    finally:
        _rg._uninstall_process_guard_for_tests()
        import boto3 as _b3; _b3.DEFAULT_SESSION = None

    out = capsys.readouterr().out
    assert "lineup vehicleType/fuelType would change  : 1" in out, (
        "Expected exactly 1 lineup row needing vehicleType/fuelType change (row A). "
        "Mutation: remove body_type_to_vehicle_type check or hardcode 0 → fails."
    )
    assert "rows with model not in lineup             : 1" in out, (
        "Expected exactly 1 non-lineup row (row B, model 'Comet'). "
        "Mutation: hardcode 0 or skip the model-not-in-lineup count → fails."
    )
    assert "rows taking ADP in-service date           : 1" in out, (
        "Expected exactly 1 row taking ADP in_service_date (row C: no purchaseDate, "
        "ADP has in_service_date). "
        "N3-W1: counting all rows without purchaseDate overstates this. "
        "Mutation: hardcode 0 or drop the ADP-lookup → fails."
    )
    assert "rows with no in-service date              : 1" in out, (
        "Expected exactly 1 row with no purchaseDate AND no ADP in_service_date (row E). "
        "N3-W1: this line is new — row E has no purchaseDate but ADP returns nothing. "
        "Mutation: hardcode 0 or merge with the ADP-date count → fails."
    )


def test_main_dry_run_installs_guard_before_clients(monkeypatch) -> None:
    """main() must install the process guard BEFORE calling _build_clients.

    Mutation: move install_process_guard() below _build_clients() →
    seen_guard['before_clients'] is False → assert fails.
    """
    import vehicle_starting_facts as vsf
    import readonly_guard as _rg

    seen_guard: dict = {}

    def _spy_build(stage: str):
        # Check whether the guard is already installed at the time clients are built.
        seen_guard["before_clients"] = _rg.process_guard_installed()
        raise SystemExit(0)  # stop after recording guard state

    monkeypatch.setattr(vsf, "_build_clients", _spy_build)
    try:
        vsf.main(["--stage", "staging"])
    except SystemExit:
        pass
    finally:
        _rg._uninstall_process_guard_for_tests()
        boto3.DEFAULT_SESSION = None

    assert seen_guard.get("before_clients") is True, (
        "Process guard must be installed before _build_clients is called. "
        "Mutation: move install_process_guard() below _build_clients() → "
        "seen_guard['before_clients'] is False → fails."
    )


def test_dry_run_process_guard_refuses_ddb_write_through_real_client() -> None:
    """A dry run must refuse a DDB write via a real client pointed at 127.0.0.1:1.

    The process guard is installed (as main() does), then a write call on a real
    botocore client must raise ReadOnlyViolation BEFORE any network connection is
    attempted — confirmed by the endpoint being unreachable (127.0.0.1:1).
    """
    import readonly_guard as _rg
    from readonly_guard import ReadOnlyViolation

    _rg._uninstall_process_guard_for_tests()
    boto3.DEFAULT_SESSION = None
    try:
        _rg.install_process_guard()
        ddb = boto3.client(
            "dynamodb",
            region_name="us-west-2",
            endpoint_url="http://127.0.0.1:1",
            aws_access_key_id="testing",
            aws_secret_access_key="testing",
        )
        with pytest.raises(ReadOnlyViolation):
            ddb.put_item(
                TableName="cms-staging-storage-vehicles",
                Item={"vehicleId": {"S": "VEH-GUARD-TEST"}},
            )
    finally:
        _rg._uninstall_process_guard_for_tests()
        boto3.DEFAULT_SESSION = None

# ---------------------------------------------------------------------------
# 2.1d: --apply batch tests (moto + fake clock + fake sleep)
# Mutations: (1) drop pause window, (2) drop rate limit, (3) write before backup,
#            (4) allow write outside the two, (5) ignore count-back mismatch.
# ---------------------------------------------------------------------------

import datetime as _dt

_APPLY_ROWS = [
    {"vehicleId": "VEH-AP01", "vin": "MRDAZ01S0SC02GA01",
     "model": "Azimuth", "vehicleType": "Pickup", "fuelType": "diesel"},
    {"vehicleId": "VEH-AP02", "vin": "MRDAZ01S0SC02GA02",
     "model": "Azimuth", "vehicleType": "Pickup", "fuelType": "diesel"},
]
_APPLY_VIS = {"MRDAZ01S0SC02GA01": {"battery_pack_kwh": Decimal("118")}}

_IN_WINDOW  = _dt.datetime(2026, 10, 22, 4, 30, 0, tzinfo=_dt.timezone.utc)
_OUT_WINDOW = _dt.datetime(2026, 10, 22, 6, 20, 0, tzinfo=_dt.timezone.utc)


def _run_apply(monkeypatch, rows, vi_by_vin, tmp_path, *,
               fake_now, fake_sleep, rate_per_sec=25.0):
    """Helper: run _apply_batch inside moto with the given fakes."""
    import vehicle_starting_facts as vsf
    import readonly_guard as _rg

    class _FakeS3:
        def put_object(self, **kw):
            return {}

    monkeypatch.delenv("AWS_ENDPOINT_URL", raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    local_path = str(tmp_path / "backup.json")
    try:
        with mock_aws():
            ddb = boto3.resource("dynamodb", region_name="us-west-2")
            ddb.create_table(
                TableName=_TABLE,
                KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
                AttributeDefinitions=[{"AttributeName": "vehicleId", "AttributeType": "S"}],
                BillingMode="PAY_PER_REQUEST",
            )
            t = ddb.Table(_TABLE)
            for r in rows:
                t.put_item(Item=r)
            _rg._uninstall_process_guard_for_tests()
            boto3.DEFAULT_SESSION = None
            _rg.install_allowlist_guard(frozenset({"UpdateItem", "PutObject"}))
            vsf._apply_batch(
                t, _FakeS3(), rows, vi_by_vin,
                local_path, "some-bucket", "some-key",
                rate_per_sec=rate_per_sec,
                _sleep=fake_sleep, _now=fake_now,
            )
            return t
    finally:
        _rg._uninstall_process_guard_for_tests()
        boto3.DEFAULT_SESSION = None


# Mutation 1: drop pause window
def test_apply_pauses_in_window(monkeypatch, tmp_path) -> None:
    """_apply_batch must call _sleep(30) when _now() is inside 04:00–06:15Z.

    Design: rate_per_sec=100_000 eliminates rate-limit sleeps; the clock is
    in the window for calls 1 (entry check) and 2 (first while-condition check
    in _wait_for_window_end), then outside; _sleep(30) fires between calls 2
    and 3 inside _wait_for_window_end.

    Mutation: remove _in_pause_window guard (both entry and loop) →
    _wait_for_window_end is never called → no 30-second sleep → fails.
    """
    sleep_calls: list[float] = []
    call_count = {"n": 0}

    def _fake_now():
        call_count["n"] += 1
        # calls 1 & 2: inside window (entry check + first while-condition)
        # call 3+: outside window (second while-condition → exits)
        return _IN_WINDOW if call_count["n"] <= 2 else _OUT_WINDOW

    def _fake_sleep(secs: float):
        sleep_calls.append(secs)

    _run_apply(monkeypatch, _APPLY_ROWS, _APPLY_VIS, tmp_path,
               fake_now=_fake_now, fake_sleep=_fake_sleep,
               rate_per_sec=100_000)

    assert 30 in sleep_calls, (
        "_apply_batch must call _sleep(30) when inside the pause window. "
        "Mutation: remove _in_pause_window checks → _wait_for_window_end never "
        "called → 30 not in sleep_calls → fails."
    )


# Mutation 2: drop rate limit
def test_apply_rate_limited(monkeypatch, tmp_path) -> None:
    """_apply_batch must call _sleep between writes to enforce ≤25/s.

    Two rows, rate_per_sec=1 (1 write/s → min_interval=1s). We monkeypatch
    time.time to always return 0 so elapsed=0 every write, which forces
    _sleep(1.0 - 0) = _sleep(1.0) between rows.

    Mutation: remove the rate-limit _sleep → no sleep with s ≥ 0.9 → fails.
    """
    import vehicle_starting_facts as vsf
    import readonly_guard as _rg

    sleep_calls: list[float] = []
    monkeypatch.setattr("time.time", lambda: 0.0)

    def _fake_sleep(secs: float):
        sleep_calls.append(secs)

    _run_apply(monkeypatch, _APPLY_ROWS, _APPLY_VIS, tmp_path,
               fake_now=lambda: _OUT_WINDOW, fake_sleep=_fake_sleep,
               rate_per_sec=1.0)

    rate_sleeps = [s for s in sleep_calls if s >= 0.9]
    assert rate_sleeps, (
        "_apply_batch must call _sleep(≥0.9) between writes at rate_per_sec=1. "
        "Mutation: remove rate-limit sleep → no sleep ≥ 0.9s → fails."
    )


# Mutation 3: write before backup
def test_apply_backup_before_first_write(monkeypatch, tmp_path) -> None:
    """_backup_rows must complete before any UpdateItem write.

    Records the order of backup writes (local file creation) and DDB
    UpdateItem calls. Backup must be earlier in the sequence.

    Mutation: move _backup_rows after the write loop → first_write_pos < backup_pos → fails.
    """
    import vehicle_starting_facts as vsf
    import readonly_guard as _rg

    events: list[str] = []

    class _TrackingS3:
        def put_object(self, **kw):
            events.append("s3_backup")
            return {}

    monkeypatch.delenv("AWS_ENDPOINT_URL", raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    local_path = str(tmp_path / "backup.json")

    _orig_open = open
    def _tracking_open(path, mode="r", **kw):
        if "backup" in str(path) and "w" in mode:
            events.append("local_backup")
        return _orig_open(path, mode, **kw)

    monkeypatch.setattr("builtins.open", _tracking_open)

    try:
        with mock_aws():
            ddb = boto3.resource("dynamodb", region_name="us-west-2")
            ddb.create_table(
                TableName=_TABLE,
                KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
                AttributeDefinitions=[{"AttributeName": "vehicleId", "AttributeType": "S"}],
                BillingMode="PAY_PER_REQUEST",
            )
            t = ddb.Table(_TABLE)
            for r in _APPLY_ROWS:
                t.put_item(Item=r)
            _orig_update = t.update_item
            def _tracking_update(**kw):
                events.append("update_item")
                return _orig_update(**kw)
            t.update_item = _tracking_update
            _rg._uninstall_process_guard_for_tests()
            boto3.DEFAULT_SESSION = None
            _rg.install_allowlist_guard(frozenset({"UpdateItem", "PutObject"}))
            vsf._apply_batch(
                t, _TrackingS3(), _APPLY_ROWS, _APPLY_VIS,
                local_path, "some-bucket", "some-key",
                _sleep=lambda _: None, _now=lambda: _OUT_WINDOW,
            )
    finally:
        _rg._uninstall_process_guard_for_tests()
        boto3.DEFAULT_SESSION = None

    backup_pos = next(
        (i for i, e in enumerate(events) if e in ("local_backup", "s3_backup")), None
    )
    first_write_pos = next(
        (i for i, e in enumerate(events) if e == "update_item"), None
    )
    assert backup_pos is not None, "backup must happen"
    assert first_write_pos is not None, "at least one write must happen"
    assert backup_pos < first_write_pos, (
        f"backup must occur BEFORE the first write. "
        f"events={events}. "
        "Mutation: move _backup_rows after write loop → backup_pos > first_write_pos → fails."
    )


# Mutation 4: allow a write outside the two approved operations
def test_apply_guard_blocks_non_approved_write(monkeypatch) -> None:
    """install_allowlist_guard must block writes not in the allowlist.

    The allowlist for --apply is {"UpdateItem", "PutObject"}.  Any other
    mutation (PutItem, DeleteItem, BatchWriteItem, …) must raise
    ReadOnlyViolation BEFORE the network is reached.

    Mutation: remove install_allowlist_guard (no guard installed) → PutItem
    succeeds against the moto endpoint instead of raising → assertion fails.
    """
    import readonly_guard as _rg
    from readonly_guard import ReadOnlyViolation

    monkeypatch.delenv("AWS_ENDPOINT_URL", raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")

    try:
        with mock_aws():
            # Create table BEFORE installing the guard (CreateTable is not allowed).
            ddb = boto3.client("dynamodb", region_name="us-west-2")
            ddb.create_table(
                TableName="cms-test-guard-test",
                KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}],
                AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}],
                BillingMode="PAY_PER_REQUEST",
            )
            _rg._uninstall_process_guard_for_tests()
            boto3.DEFAULT_SESSION = None
            # NOW install the guard with only {UpdateItem, PutObject} allowed.
            _rg.install_allowlist_guard(frozenset({"UpdateItem", "PutObject"}))
            # UpdateItem IS allowed — must not raise ReadOnlyViolation.
            try:
                ddb.update_item(
                    TableName="cms-test-guard-test",
                    Key={"pk": {"S": "VEH-GUARD-TEST"}},
                    UpdateExpression="SET #sf = :sf",
                    ExpressionAttributeNames={"#sf": "startingFacts"},
                    ExpressionAttributeValues={":sf": {"M": {}}},
                    ConditionExpression="attribute_not_exists(startingFacts)",
                )
            except Exception as exc:
                assert "ReadOnlyViolation" not in type(exc).__name__, (
                    f"UpdateItem must NOT be blocked by the allowlist guard. Got: {exc}"
                )
            # PutItem is NOT in the allowlist — must raise ReadOnlyViolation.
            with pytest.raises(ReadOnlyViolation, match="PutItem"):
                ddb.put_item(
                    TableName="cms-test-guard-test",
                    Item={"pk": {"S": "GUARD-TEST-PUTITEM"}},
                )
    finally:
        _rg._uninstall_process_guard_for_tests()
        boto3.DEFAULT_SESSION = None


# Mutation 5: ignore count-back mismatch
def test_apply_count_back_mismatch_raises(monkeypatch, tmp_path) -> None:
    """_apply_batch must exit non-zero when written + skipped ≠ planned.

    Inject a row with no vehicleId into the rows list: n_planned increases
    by 1 but the write loop skips it (no vehicleId), so written + skipped < planned.
    The count-back must detect the mismatch and call sys.exit(1).

    Mutation: remove the sys.exit(1) on mismatch → SystemExit is never raised →
    pytest.raises(SystemExit) raises 'DID NOT RAISE' → fails.
    """
    import vehicle_starting_facts as vsf
    import readonly_guard as _rg

    # Include one row with no vehicleId so n_planned > n_written + n_skipped.
    rows_with_invalid = list(_APPLY_ROWS) + [{"someOtherField": "no vehicleId here"}]

    class _FakeS3:
        def put_object(self, **kw):
            return {}

    monkeypatch.delenv("AWS_ENDPOINT_URL", raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    local_path = str(tmp_path / "backup.json")

    try:
        with mock_aws():
            ddb = boto3.resource("dynamodb", region_name="us-west-2")
            ddb.create_table(
                TableName=_TABLE,
                KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
                AttributeDefinitions=[{"AttributeName": "vehicleId", "AttributeType": "S"}],
                BillingMode="PAY_PER_REQUEST",
            )
            t = ddb.Table(_TABLE)
            for r in _APPLY_ROWS:
                t.put_item(Item=r)
            _rg._uninstall_process_guard_for_tests()
            boto3.DEFAULT_SESSION = None
            _rg.install_allowlist_guard(frozenset({"UpdateItem", "PutObject"}))
            with pytest.raises(SystemExit) as exc_info:
                vsf._apply_batch(
                    t, _FakeS3(), rows_with_invalid, _APPLY_VIS,
                    local_path, "some-bucket", "some-key",
                    _sleep=lambda _: None, _now=lambda: _OUT_WINDOW,
                )
    finally:
        _rg._uninstall_process_guard_for_tests()
        boto3.DEFAULT_SESSION = None

    assert exc_info.value.code != 0, (
        "_apply_batch must exit with a non-zero code on count-back mismatch. "
        "Mutation: remove sys.exit(1) → no SystemExit raised → pytest.raises fails."
    )


# ---------------------------------------------------------------------------
# N-W1: explicit vehicleType mapping, every lineup entry, both paths
# ---------------------------------------------------------------------------

# Expected vehicleType for each bodyType value in the Meridian lineup.
# N-W1: "suv" → "SUV" (not "Suv" from .title()), shared with enrollment.
_EXPECTED_VEHICLE_TYPE: dict[str, str] = {
    "sedan":  "Sedan",
    "suv":    "SUV",
    "van":    "Van",
    "pickup": "Pickup",
}


@pytest.mark.parametrize("model,expected_vt", [
    # sedan models
    ("Crestwind", "Sedan"),
    ("Azimuth",   "Sedan"),
    ("Mistral",   "Sedan"),
    # SUV models — key test: "suv" → "SUV" not "Suv"
    ("Windrose",  "SUV"),
    ("Trailwind", "SUV"),
    # van model
    ("Zephyr",    "Van"),
    # pickup model
    ("Sirocco",   "Pickup"),
])
def test_vehicle_type_mapping_every_lineup_entry_write_starting_facts(
    table, model: str, expected_vt: str
) -> None:
    """write_starting_facts writes the correct vehicleType for every lineup model.

    N-W1: explicit mapping replaces bodyType.title() so "suv" → "SUV" not "Suv".
    Mutation: return body_type.title() → "Suv" for SUV models → fails.
    """
    import vehicle_starting_facts as vsf

    body_type = vsf._MODEL_BODY_TYPE[model]
    powertrain = vsf._MODEL_POWERTRAIN[model]
    vin = f"VEH-TP-{model[:4].upper()}01"
    row = {"vehicleId": vin, "vin": vin, "make": "Meridian", "model": model}
    table.put_item(Item=row)

    facts = vsf.derive_starting_facts(row)
    vsf.write_starting_facts(table, vin, facts)

    after = table.get_item(Key={"vehicleId": vin}, ConsistentRead=True)["Item"]
    sf = after.get("startingFacts", {})

    assert sf.get("bodyType") == body_type, (
        f"{model}: startingFacts.bodyType must be {body_type!r} (lowercase)"
    )
    assert after.get("vehicleType") == expected_vt, (
        f"{model}: top-level vehicleType must be {expected_vt!r}, "
        f"got {after.get('vehicleType')!r}. "
        f"Mutation: body_type.title() → {body_type.title()!r} for model {model!r} → fails."
    )
    # Verify body_type_to_vehicle_type is the shared function used.
    assert vsf.body_type_to_vehicle_type(body_type) == expected_vt, (
        f"body_type_to_vehicle_type({body_type!r}) must return {expected_vt!r}"
    )


# ---------------------------------------------------------------------------
# Decision 5 (2026-10-23 ~00:05Z): --apply guard before _build_clients,
# with parameter-level checks.
# ---------------------------------------------------------------------------


def test_main_apply_installs_guard_before_clients(monkeypatch) -> None:
    """--apply must install the allowlist guard BEFORE calling _build_clients.

    Mutation: move install_apply_guard() below _build_clients() →
    seen_guard['before_clients'] is False → assert fails.
    """
    import vehicle_starting_facts as vsf
    import readonly_guard as _rg

    seen_guard: dict = {}

    def _spy_build(stage: str) -> None:
        seen_guard["before_clients"] = _rg.process_guard_installed()
        raise SystemExit(0)

    monkeypatch.setattr(vsf, "_build_clients", _spy_build)
    try:
        vsf.main(["--stage", "staging", "--apply"])
    except SystemExit:
        pass
    finally:
        _rg._uninstall_process_guard_for_tests()
        boto3.DEFAULT_SESSION = None

    assert seen_guard.get("before_clients") is True, (
        "--apply guard must be installed before _build_clients is called. "
        "Mutation: move install_apply_guard() below _build_clients() → "
        "seen_guard['before_clients'] is False → fails."
    )


def test_apply_guard_refuses_wrong_athena_sql() -> None:
    """apply guard refuses StartQueryExecution with unexpected SQL.

    Mutation: admit any StartQueryExecution regardless of QueryString →
    ReadOnlyViolation not raised → pytest.raises fails.
    """
    import readonly_guard as _rg
    from readonly_guard import ReadOnlyViolation

    _rg._uninstall_process_guard_for_tests()
    boto3.DEFAULT_SESSION = None
    try:
        _rg.install_apply_guard(
            vehicles_table="cms-staging-storage-vehicles",
            update_condition="attribute_not_exists(startingFacts)",
            athena_sql_prefix=(
                "SELECT vin, battery_pack_kwh "
                "FROM adp_staging_vehicle_identity.vehicle_identity WHERE vin IN ("
            ),
            backup_bucket_prefix="cms-staging-transform-manifests-",
            backup_key_prefix="vehicle-starting-facts-backups/staging/",
        )
        athena = boto3.Session().client(
            "athena",
            region_name="us-west-2",
            endpoint_url="http://127.0.0.1:1",
            aws_access_key_id="testing",
            aws_secret_access_key="testing",
        )
        with pytest.raises(ReadOnlyViolation, match="StartQueryExecution"):
            athena.start_query_execution(
                QueryString="DROP TABLE sensitive_data",
                WorkGroup="cms-staging-analytics",
                ResultConfiguration={"OutputLocation": "s3://bucket/results/"},
            )
    finally:
        _rg._uninstall_process_guard_for_tests()
        boto3.DEFAULT_SESSION = None


def test_apply_guard_refuses_updateitem_wrong_table() -> None:
    """apply guard refuses UpdateItem on a table other than the vehicles table.

    Mutation: admit UpdateItem on any table →
    ReadOnlyViolation not raised on wrong-table call → pytest.raises fails.
    """
    import readonly_guard as _rg
    from readonly_guard import ReadOnlyViolation

    _rg._uninstall_process_guard_for_tests()
    boto3.DEFAULT_SESSION = None
    try:
        _rg.install_apply_guard(
            vehicles_table="cms-staging-storage-vehicles",
            update_condition="attribute_not_exists(startingFacts)",
            athena_sql_prefix=(
                "SELECT vin, battery_pack_kwh "
                "FROM adp_staging_vehicle_identity.vehicle_identity WHERE vin IN ("
            ),
            backup_bucket_prefix="cms-staging-transform-manifests-",
            backup_key_prefix="vehicle-starting-facts-backups/staging/",
        )
        ddb = boto3.Session().client(
            "dynamodb",
            region_name="us-west-2",
            endpoint_url="http://127.0.0.1:1",
            aws_access_key_id="testing",
            aws_secret_access_key="testing",
        )
        with pytest.raises(ReadOnlyViolation, match="UpdateItem"):
            ddb.update_item(
                TableName="cms-staging-storage-OTHER",      # wrong table
                Key={"vehicleId": {"S": "VEH-TEST-GUARD"}},
                UpdateExpression="SET startingFacts = :sf",
                ConditionExpression="attribute_not_exists(startingFacts)",
                ExpressionAttributeValues={":sf": {"M": {}}},
            )
    finally:
        _rg._uninstall_process_guard_for_tests()
        boto3.DEFAULT_SESSION = None


def test_apply_guard_refuses_updateitem_wrong_condition() -> None:
    """apply guard refuses UpdateItem on the vehicles table with the wrong ConditionExpression.

    Mutation: admit UpdateItem on the vehicles table regardless of condition →
    ReadOnlyViolation not raised → pytest.raises fails.
    """
    import readonly_guard as _rg
    from readonly_guard import ReadOnlyViolation

    _rg._uninstall_process_guard_for_tests()
    boto3.DEFAULT_SESSION = None
    try:
        _rg.install_apply_guard(
            vehicles_table="cms-staging-storage-vehicles",
            update_condition="attribute_not_exists(startingFacts)",
            athena_sql_prefix=(
                "SELECT vin, battery_pack_kwh "
                "FROM adp_staging_vehicle_identity.vehicle_identity WHERE vin IN ("
            ),
            backup_bucket_prefix="cms-staging-transform-manifests-",
            backup_key_prefix="vehicle-starting-facts-backups/staging/",
        )
        ddb = boto3.Session().client(
            "dynamodb",
            region_name="us-west-2",
            endpoint_url="http://127.0.0.1:1",
            aws_access_key_id="testing",
            aws_secret_access_key="testing",
        )
        with pytest.raises(ReadOnlyViolation, match="UpdateItem"):
            ddb.update_item(
                TableName="cms-staging-storage-vehicles",   # correct table
                Key={"vehicleId": {"S": "VEH-TEST-GUARD"}},
                UpdateExpression="SET startingFacts = :sf",
                # Wrong condition — no ConditionExpression (unconditional write)
                ExpressionAttributeValues={":sf": {"M": {}}},
            )
    finally:
        _rg._uninstall_process_guard_for_tests()
        boto3.DEFAULT_SESSION = None


def test_apply_guard_refuses_putobject_outside_prefix() -> None:
    """apply guard refuses PutObject to a key outside the backup prefix.

    Mutation: admit PutObject to any key →
    ReadOnlyViolation not raised for the out-of-prefix key → pytest.raises fails.
    """
    import readonly_guard as _rg
    from readonly_guard import ReadOnlyViolation

    _rg._uninstall_process_guard_for_tests()
    boto3.DEFAULT_SESSION = None
    try:
        _rg.install_apply_guard(
            vehicles_table="cms-staging-storage-vehicles",
            update_condition="attribute_not_exists(startingFacts)",
            athena_sql_prefix=(
                "SELECT vin, battery_pack_kwh "
                "FROM adp_staging_vehicle_identity.vehicle_identity WHERE vin IN ("
            ),
            backup_bucket_prefix="cms-staging-transform-manifests-",
            backup_key_prefix="vehicle-starting-facts-backups/staging/",
        )
        s3 = boto3.Session().client(
            "s3",
            region_name="us-west-2",
            endpoint_url="http://127.0.0.1:1",
            aws_access_key_id="testing",
            aws_secret_access_key="testing",
        )
        with pytest.raises(ReadOnlyViolation, match="PutObject"):
            s3.put_object(
                Bucket="cms-staging-transform-manifests-us-west-2-123456789012",
                Key="other-prefix/not-a-backup.json",   # outside backup prefix
                Body=b"{}",
            )
    finally:
        _rg._uninstall_process_guard_for_tests()
        boto3.DEFAULT_SESSION = None


# ---------------------------------------------------------------------------
# F4.1 (Group 2 Cycle 1 C1/C2): dry-run guard and apply guard — admitted-call tests
#
# Each test builds a REAL boto3 client AFTER the guard and drives it with a Stubber.
# If the guard wrongly refuses an admitted call, ReadOnlyViolation propagates out of
# the Stubber call and pytest reports an unexpected exception, failing the test.
# ---------------------------------------------------------------------------

from botocore.stub import Stubber  # noqa: E402 — top-level import for this section
from readonly_guard import ReadOnlyViolation  # noqa: E402
import vehicle_starting_facts as _vsf_for_guard  # noqa: E402 — prefix via function

# N-W3 fix: derive from _build_vehicle_identity_sql_prefix, not a hand copy.
# Mutant 10 changes _athena_sql_prefix_dr to omit in_service_date;
# test_main_dry_run_guard_admits_build_sql catches it on a real Stubber.
_DRY_SQL_PREFIX = _vsf_for_guard._build_vehicle_identity_sql_prefix("staging")

_APPLY_GUARD_PARAMS = dict(
    vehicles_table="cms-staging-storage-vehicles",
    update_condition="attribute_not_exists(startingFacts)",
    athena_sql_prefix=_DRY_SQL_PREFIX,
    backup_bucket_prefix="cms-staging-transform-manifests-",
    backup_key_prefix="vehicle-starting-facts-backups/staging/",
)


def test_dry_run_guard_admits_select_via_stubber() -> None:
    """dry-run guard must let StartQueryExecution with the approved prefix through.

    Builds a real Athena client AFTER the guard and drives it with a Stubber.
    The guard must forward the call so the Stubber returns its queued response.

    Mutant: ``if sql.startswith(_sqp):`` → ``if False:``
    → ReadOnlyViolation raised for the approved SELECT
    → pytest.fail fires on its own assertion.

    Dry-run mutant (admits any Athena statement): caught by
    test_dry_run_guard_refuses_other_athena_statements.
    """
    import readonly_guard as _rg

    _rg._uninstall_process_guard_for_tests()
    boto3.DEFAULT_SESSION = None
    try:
        _rg.install_dry_run_guard(athena_sql_prefix=_DRY_SQL_PREFIX)
        athena = boto3.client(
            "athena",
            region_name="us-east-1",
            aws_access_key_id="testing",
            aws_secret_access_key="testing",
        )
        with Stubber(athena) as stubber:
            stubber.add_response(
                "start_query_execution",
                {"QueryExecutionId": "dry-run-qid"},
            )
            try:
                resp = athena.start_query_execution(
                    QueryString=_DRY_SQL_PREFIX + "'VEH001')",
                    WorkGroup="cms-staging-analytics",
                    QueryExecutionContext={"Catalog": "AwsDataCatalog"},
                    ResultConfiguration={"OutputLocation": "s3://test-bucket/out/"},
                )
            except ReadOnlyViolation as exc:
                pytest.fail(
                    f"dry-run guard must not raise ReadOnlyViolation for the approved SELECT. "
                    f"Got: {exc}\n"
                    "Mutant: if False → ReadOnlyViolation raised → this assertion fires."
                )
        assert resp.get("QueryExecutionId") == "dry-run-qid", (
            "dry-run guard must forward the approved SELECT to the Stubber."
        )
    finally:
        _rg._uninstall_process_guard_for_tests()
        boto3.DEFAULT_SESSION = None


def test_dry_run_guard_refuses_other_athena_statements() -> None:
    """dry-run guard must refuse any Athena statement that is not the approved SELECT.

    Builds a real Athena client after the guard and attempts a non-SELECT statement.
    The guard must raise ReadOnlyViolation.

    Dry-run mutant: ``if sql.startswith(_sqp):`` → ``if True:``
    → any Athena statement admitted → ReadOnlyViolation not raised
    → pytest.raises fails with DID NOT RAISE → fails.
    """
    import readonly_guard as _rg

    _rg._uninstall_process_guard_for_tests()
    boto3.DEFAULT_SESSION = None
    try:
        _rg.install_dry_run_guard(athena_sql_prefix=_DRY_SQL_PREFIX)
        athena = boto3.client(
            "athena",
            region_name="us-east-1",
            endpoint_url="http://127.0.0.1:1",
            aws_access_key_id="testing",
            aws_secret_access_key="testing",
        )
        with pytest.raises(ReadOnlyViolation, match="StartQueryExecution"):
            athena.start_query_execution(
                QueryString="DROP TABLE adp_staging_vehicle_identity.vehicle_identity",
                WorkGroup="cms-staging-analytics",
                ResultConfiguration={"OutputLocation": "s3://test-bucket/out/"},
            )
    finally:
        _rg._uninstall_process_guard_for_tests()
        boto3.DEFAULT_SESSION = None


def test_apply_guard_admits_select_via_stubber() -> None:
    """install_apply_guard must let StartQueryExecution with the approved prefix through.

    Builds a real Athena client AFTER the guard and drives it with a Stubber.

    This catches the battery mutant: ``if sql.startswith(_sqp):`` → ``if False:``
    → ReadOnlyViolation raised for the approved SELECT → pytest.fail fires.
    """
    import readonly_guard as _rg

    _rg._uninstall_process_guard_for_tests()
    boto3.DEFAULT_SESSION = None
    try:
        _rg.install_apply_guard(**_APPLY_GUARD_PARAMS)
        athena = boto3.client(
            "athena",
            region_name="us-east-1",
            aws_access_key_id="testing",
            aws_secret_access_key="testing",
        )
        with Stubber(athena) as stubber:
            stubber.add_response(
                "start_query_execution",
                {"QueryExecutionId": "apply-qid"},
            )
            try:
                resp = athena.start_query_execution(
                    QueryString=_DRY_SQL_PREFIX + "'VEH001')",
                    WorkGroup="cms-staging-analytics",
                    QueryExecutionContext={"Catalog": "AwsDataCatalog"},
                    ResultConfiguration={"OutputLocation": "s3://test-bucket/out/"},
                )
            except ReadOnlyViolation as exc:
                pytest.fail(
                    f"apply guard must not raise ReadOnlyViolation for the approved SELECT. "
                    f"Got: {exc}\n"
                    "Battery mutant: if False → ReadOnlyViolation → this assertion fires."
                )
        assert resp.get("QueryExecutionId") == "apply-qid", (
            "apply guard must forward the approved SELECT to the Stubber."
        )
    finally:
        _rg._uninstall_process_guard_for_tests()
        boto3.DEFAULT_SESSION = None


def test_apply_guard_admits_updateitem_via_stubber() -> None:
    """install_apply_guard must let UpdateItem on the vehicles table with the
    correct ConditionExpression through.

    Builds a real DynamoDB client AFTER the guard and drives it with a Stubber.
    If the guard refuses, ReadOnlyViolation propagates and pytest.fail fires.
    """
    import readonly_guard as _rg

    _rg._uninstall_process_guard_for_tests()
    boto3.DEFAULT_SESSION = None
    try:
        _rg.install_apply_guard(**_APPLY_GUARD_PARAMS)
        ddb = boto3.client(
            "dynamodb",
            region_name="us-west-2",
            aws_access_key_id="testing",
            aws_secret_access_key="testing",
        )
        with Stubber(ddb) as stubber:
            stubber.add_response("update_item", {})
            try:
                ddb.update_item(
                    TableName=_APPLY_GUARD_PARAMS["vehicles_table"],
                    Key={"vehicleId": {"S": "VEH-GUARD-001"}},
                    UpdateExpression="SET startingFacts = :sf",
                    ConditionExpression=_APPLY_GUARD_PARAMS["update_condition"],
                    ExpressionAttributeValues={":sf": {"M": {}}},
                )
            except ReadOnlyViolation as exc:
                pytest.fail(
                    f"apply guard must not raise ReadOnlyViolation for an admitted UpdateItem. "
                    f"Got: {exc}\n"
                    "C2 fix: remove install(DEFAULT_SESSION) from install_apply_guard."
                )
    finally:
        _rg._uninstall_process_guard_for_tests()
        boto3.DEFAULT_SESSION = None


def test_apply_guard_admits_putobject_via_stubber() -> None:
    """install_apply_guard must let PutObject to the approved bucket/key prefix through.

    Builds a real S3 client AFTER the guard and drives it with a Stubber.
    If the guard refuses, ReadOnlyViolation propagates and pytest.fail fires.
    """
    import readonly_guard as _rg

    _rg._uninstall_process_guard_for_tests()
    boto3.DEFAULT_SESSION = None
    try:
        _rg.install_apply_guard(**_APPLY_GUARD_PARAMS)
        s3 = boto3.client(
            "s3",
            region_name="us-west-2",
            aws_access_key_id="testing",
            aws_secret_access_key="testing",
        )
        _bucket = _APPLY_GUARD_PARAMS["backup_bucket_prefix"] + "us-west-2-123456789"
        _key = _APPLY_GUARD_PARAMS["backup_key_prefix"] + "apply-1700000000.json"
        with Stubber(s3) as stubber:
            stubber.add_response("put_object", {})
            try:
                s3.put_object(
                    Bucket=_bucket,
                    Key=_key,
                    Body=b'{"vehicleId": "VEH-001"}',
                    ContentType="application/json",
                )
            except ReadOnlyViolation as exc:
                pytest.fail(
                    f"apply guard must not raise ReadOnlyViolation for an admitted PutObject. "
                    f"Got: {exc}\n"
                    "C2 fix: remove install(DEFAULT_SESSION) from install_apply_guard."
                )
    finally:
        _rg._uninstall_process_guard_for_tests()
        boto3.DEFAULT_SESSION = None


# ---------------------------------------------------------------------------
# N-W3: main() dry-run guard prefix derives from _build_vehicle_identity_sql;
# one test with a real Stubber catches mutant 10 (prefix truncated).
# ---------------------------------------------------------------------------


def test_main_dry_run_guard_admits_build_sql(monkeypatch) -> None:
    """main() dry-run guard admits the SQL _build_vehicle_identity_sql builds.

    The guard prefix is installed by main() via _build_vehicle_identity_sql_prefix.
    This test calls main() with a real Stubber-backed Athena client, which must
    complete and print counts.

    Mutant 10: _athena_sql_prefix_dr loses 'in_service_date' → prefix shorter
    than the SQL main() builds → ReadOnlyViolation for the approved SELECT →
    _run_athena_query raises → main() raises → pytest.fail fires on its own assertion.
    """
    import contextlib
    import io
    import vehicle_starting_facts as vsf
    import readonly_guard as _rg

    _rg._uninstall_process_guard_for_tests()
    boto3.DEFAULT_SESSION = None
    stage = "staging"
    vin = "VEHDRYN001"  # must match _VIN_RE = r"[A-Z0-9]{4,20}"

    athena = boto3.client(
        "athena",
        region_name="us-east-1",
        aws_access_key_id="testing",
        aws_secret_access_key="testing",
    )

    class _FakeTable:
        def scan(self, **_kw):
            return {"Items": [{"vehicleId": vin, "vin": vin}]}

    def _fake_build_clients(s):
        return _FakeTable(), athena

    monkeypatch.setattr(vsf, "_build_clients", _fake_build_clients)

    sql = vsf._build_vehicle_identity_sql(stage, [vin])
    with Stubber(athena) as stubber:
        stubber.add_response("start_query_execution", {"QueryExecutionId": "dry-run-m10"})
        stubber.add_response(
            "get_query_execution",
            {"QueryExecution": {"Status": {"State": "SUCCEEDED"}}},
        )
        stubber.add_response(
            "get_query_results",
            {
                "ResultSet": {
                    "Rows": [
                        {"Data": [
                            {"VarCharValue": "vin"},
                            {"VarCharValue": "battery_pack_kwh"},
                            {"VarCharValue": "in_service_date"},
                        ]},
                        {"Data": [
                            {"VarCharValue": vin},
                            {"VarCharValue": "75.0"},
                            {"VarCharValue": "2023-01-01"},
                        ]},
                    ]
                }
            },
        )
        try:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                vsf.main(["--stage", stage])
            output = out.getvalue()
        except ReadOnlyViolation as exc:
            pytest.fail(
                f"main()'s dry-run guard must admit the SELECT it builds. "
                f"Got: {exc}\n"
                "Mutant 10: _athena_sql_prefix_dr omits in_service_date → "
                "prefix doesn't match SQL → guard refuses → fails."
            )
        except Exception as exc:
            pytest.fail(f"main() dry-run must complete without error. Got: {exc!r}")

    assert output, "main() dry-run must print counts"
    assert "VIN" in output or "vin" in output.lower() or "found" in output, (
        f"main() dry-run must print VIN counts. Got: {output!r}"
    )
    _rg._uninstall_process_guard_for_tests()
    boto3.DEFAULT_SESSION = None


# ---------------------------------------------------------------------------
# W2(b): Meridian lineup parity
# ---------------------------------------------------------------------------


def test_meridian_lineup_parity() -> None:
    """vehicle_starting_facts's body/powertrain maps match seed_demo_population's lineup.

    Derives expected values from seed_demo_population._ONBOARD_MODELS and
    _MISTRAL_MODEL so a change to the seed's lineup is automatically detected —
    no hardcoded expected map.
    Azimuth exception: spec § D1 Q2 overrides the seed's "Pickup"/"hybrid" with
    "sedan"/"electric".

    N-S2: previously hardcoded the expected maps; now reads the seed's lineup directly.
    Mutation: add/remove a model in either dict → assertion fails.
    """
    import vehicle_starting_facts as vsf
    import seed_demo_population as sdp

    # Q2 override: spec § D1 forces Azimuth to "sedan"/"electric" in startingFacts
    # regardless of what the seed carries.
    _AZIMUTH_BODY_OVERRIDE = "sedan"
    _AZIMUTH_POWERTRAIN_OVERRIDE = "electric"

    # Build expected dicts from the seed's lineup tuple (model, vehicleType, fuelType, ...).
    # bodyType = vehicleType.lower() (e.g. "SUV" → "suv"); powertrain = fuelType.
    all_entries = list(sdp._ONBOARD_MODELS) + [sdp._MISTRAL_MODEL]
    expected_body: dict[str, str] = {}
    expected_powertrain: dict[str, str] = {}
    for entry in all_entries:
        model, v_type, fuel = entry[0], entry[1], entry[2]
        if model == "Azimuth":
            expected_body[model] = _AZIMUTH_BODY_OVERRIDE
            expected_powertrain[model] = _AZIMUTH_POWERTRAIN_OVERRIDE
        else:
            expected_body[model] = v_type.lower()
            expected_powertrain[model] = fuel

    assert vsf._MODEL_BODY_TYPE == expected_body, (
        "_MODEL_BODY_TYPE must match the Meridian lineup from seed_demo_population. "
        "N-S2: derives from _ONBOARD_MODELS so a seed change is caught automatically. "
        "Mutation: add/remove a model in either dict → assertion fails."
    )
    assert vsf._MODEL_POWERTRAIN == expected_powertrain, (
        "_MODEL_POWERTRAIN must match the Meridian lineup from seed_demo_population. "
        "Mutation: add/remove a model in either dict → assertion fails."
    )


# ---------------------------------------------------------------------------
# W2(a): _apply_batch uses ADP in_service_date as fallback
# ---------------------------------------------------------------------------


def test_apply_batch_uses_adp_in_service_date(monkeypatch, tmp_path) -> None:
    """_apply_batch passes ADP in_service_date to derive_starting_facts for cars
    without purchaseDate.

    Spec § D1 W2(a): the ADP SELECT returns in_service_date; when a vehicle row
    has no purchaseDate, derive_starting_facts must use the ADP date.

    Mutation: not passing in_service_date to derive_starting_facts → inServiceDate
    stays None for cars without purchaseDate → assert on stored value fails.
    """
    import vehicle_starting_facts as vsf
    import readonly_guard as _rg

    # Row without purchaseDate — ADP is the only source for inServiceDate.
    _NO_DATE_ROWS = [
        {"vehicleId": "VEH-NODATE", "vin": "MRDAZ01S0SC02GND1",
         "model": "Azimuth", "vehicleType": "Pickup", "fuelType": "diesel"},
    ]
    # ADP returns both battery and in_service_date for this VIN.
    _VI = {"MRDAZ01S0SC02GND1": {
        "battery_pack_kwh": Decimal("118"),
        "in_service_date": "2023-05-10",
    }}

    class _FakeS3:
        def put_object(self, **kw):
            return {}

    monkeypatch.delenv("AWS_ENDPOINT_URL", raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    local_path = str(tmp_path / "backup.json")

    try:
        with mock_aws():
            ddb = boto3.resource("dynamodb", region_name="us-west-2")
            ddb.create_table(
                TableName=_TABLE,
                KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
                AttributeDefinitions=[{"AttributeName": "vehicleId", "AttributeType": "S"}],
                BillingMode="PAY_PER_REQUEST",
            )
            t = ddb.Table(_TABLE)
            for r in _NO_DATE_ROWS:
                t.put_item(Item=r)
            _rg._uninstall_process_guard_for_tests()
            boto3.DEFAULT_SESSION = None
            _rg.install_allowlist_guard(frozenset({"UpdateItem", "PutObject"}))
            vsf._apply_batch(
                t, _FakeS3(), _NO_DATE_ROWS, _VI,
                local_path, "some-bucket", "some-key",
                _sleep=lambda _: None, _now=lambda: _OUT_WINDOW,
            )
            after = t.get_item(
                Key={"vehicleId": "VEH-NODATE"}, ConsistentRead=True
            )["Item"]
    finally:
        _rg._uninstall_process_guard_for_tests()
        boto3.DEFAULT_SESSION = None

    sf = after.get("startingFacts", {})
    assert sf.get("inServiceDate") == "2023-05-10", (
        "inServiceDate must come from ADP in_service_date when purchaseDate is absent. "
        f"Got {sf.get('inServiceDate')!r}. "
        "Mutation: not passing in_service_date → inServiceDate is None → fails."
    )


# ---------------------------------------------------------------------------
# W3: count-back exit when confirmed rows ≠ planned rows
# ---------------------------------------------------------------------------


def test_apply_count_back_confirmed_mismatch_raises(monkeypatch, tmp_path) -> None:
    """_apply_batch exits non-zero when n_confirmed ≠ n_planned.

    Patches update_item to return success WITHOUT persisting (phantom write).
    n_written == n_planned and n_skipped == 0, so the n_written+n_skipped check
    still passes.  But n_confirmed == 0 because no row actually has startingFacts,
    triggering the new W3 check.

    Count-back mutant: ``if n_confirmed != n_planned:`` → ``if False:``
    → SystemExit is never raised → pytest.raises fails with DID NOT RAISE.
    """
    import vehicle_starting_facts as vsf
    import readonly_guard as _rg

    class _FakeS3:
        def put_object(self, **kw):
            return {}

    monkeypatch.delenv("AWS_ENDPOINT_URL", raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    local_path = str(tmp_path / "backup.json")

    try:
        with mock_aws():
            ddb = boto3.resource("dynamodb", region_name="us-west-2")
            ddb.create_table(
                TableName=_TABLE,
                KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
                AttributeDefinitions=[{"AttributeName": "vehicleId", "AttributeType": "S"}],
                BillingMode="PAY_PER_REQUEST",
            )
            t = ddb.Table(_TABLE)
            for r in _APPLY_ROWS:
                t.put_item(Item=r)
            # Phantom update: returns success but does NOT call the real update_item,
            # so startingFacts is never written to the table.
            def _phantom_update(**kwargs):
                return {}
            t.update_item = _phantom_update
            _rg._uninstall_process_guard_for_tests()
            boto3.DEFAULT_SESSION = None
            _rg.install_allowlist_guard(frozenset({"UpdateItem", "PutObject"}))
            with pytest.raises(SystemExit) as exc_info:
                vsf._apply_batch(
                    t, _FakeS3(), _APPLY_ROWS, _APPLY_VIS,
                    local_path, "some-bucket", "some-key",
                    _sleep=lambda _: None, _now=lambda: _OUT_WINDOW,
                )
    finally:
        _rg._uninstall_process_guard_for_tests()
        boto3.DEFAULT_SESSION = None

    assert exc_info.value.code != 0, (
        "_apply_batch must exit non-zero when confirmed rows ≠ planned rows. "
        "Mutation: ``if n_confirmed != n_planned:`` → ``if False:`` → DID NOT RAISE."
    )


# ---------------------------------------------------------------------------
# W4 / N-S1: --vehicle-id, --field, and --table refused with exit 2, each alone
# ---------------------------------------------------------------------------


def test_main_refuses_vehicle_id_field_flags(table, monkeypatch) -> None:
    """main() must exit 2 when --vehicle-id or --field are supplied.

    The CLI apply guard only admits attribute_not_exists; corrections use
    attribute_exists. Routing corrections through the same guard would require
    loosening it.  The function correct_starting_facts() provides the proper
    API with dry_run/backup_path; the CLI flags are refused so callers use it.

    Mutation: remove the exit(2) check → flags silently ignored →
    main() proceeds with the batch flow → row may be modified or the test
    sees SystemExit(0) instead of SystemExit(2) → assert on code fails.
    """
    import vehicle_starting_facts as vsf
    import readonly_guard as _rg

    # Pre-seed a row so a batch run would not crash.
    table.put_item(Item=_existing_row())

    monkeypatch.setattr(vsf, "_build_clients", lambda stage: (table, None))

    try:
        with pytest.raises(SystemExit) as exc_info:
            vsf.main([
                "--stage", "staging",
                "--vehicle-id", "VEH-TEST-0001",
                "--field", "inServiceDate=2099-01-01",
            ])
    finally:
        _rg._uninstall_process_guard_for_tests()
        import boto3 as _b3; _b3.DEFAULT_SESSION = None

    assert exc_info.value.code == 2, (
        "main() must exit 2 when --vehicle-id or --field is supplied. "
        f"Got code {exc_info.value.code!r}. "
        "Mutation: remove the exit-2 check → flags silently ignored → "
        "code is 0 or None → fails."
    )

    # Row must be unchanged.
    after = table.get_item(Key={"vehicleId": "VEH-TEST-0001"}, ConsistentRead=True)["Item"]
    assert "startingFacts" not in after, (
        "Row must be untouched when main() exits 2 for refused flags."
    )


@pytest.mark.parametrize("extra_args,flag_name", [
    (["--vehicle-id", "VEH-TEST-0001"], "--vehicle-id"),
    (["--field", "inServiceDate=2099-01-01"], "--field"),
    (["--table", "some-table"], "--table"),
])
def test_main_refuses_legacy_flags_individually(
    extra_args, flag_name, table, monkeypatch
) -> None:
    """main() must exit 2 for each legacy flag supplied on its own.

    N-S1: tests each flag individually so that a guard that only checks one flag
    (e.g. ``if args.vehicle_id:`` but not ``args.table``) would still be caught.

    Mutation: remove any one flag from the refusal condition →
    that flag's parametrize case sees SystemExit with code != 2 → fails.
    """
    import vehicle_starting_facts as vsf
    import readonly_guard as _rg

    table.put_item(Item=_existing_row())
    monkeypatch.setattr(vsf, "_build_clients", lambda stage: (table, None))

    try:
        with pytest.raises(SystemExit) as exc_info:
            vsf.main(["--stage", "staging"] + extra_args)
    finally:
        _rg._uninstall_process_guard_for_tests()
        import boto3 as _b3; _b3.DEFAULT_SESSION = None

    assert exc_info.value.code == 2, (
        f"main() must exit 2 when {flag_name} is supplied alone. "
        f"Got code {exc_info.value.code!r}. "
        "N-S1: each flag is tested independently so a partial guard fails."
    )


def test_script_runs_main_as_a_process() -> None:
    """Running the file runs main(): the refused flag exits 2 as a process.

    The 2026-10-23 staging dry run printed nothing and exited 0, because the file
    had no ``__main__`` entry point and every test called main() directly.
    Mutation: delete the entry point -> the process exits 0 -> this fails.
    """
    import subprocess
    env = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
    env.update({"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing",
                "PYTHONDONTWRITEBYTECODE": "1"})
    script = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                          "vehicle_starting_facts.py")
    proc = subprocess.run([sys.executable, script, "--vehicle-id", "VEH-X"],
                          env=env, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 2, (proc.returncode, proc.stdout[-500:], proc.stderr[-500:])


# ---------------------------------------------------------------------------
# N3-W2: _build_vehicle_identity_sql reads in_service_date from dimensions.vins
# ---------------------------------------------------------------------------


def test_build_vehicle_identity_sql_source_tables() -> None:
    """_build_vehicle_identity_sql reads in_service_date from dimensions.vins (v)
    and battery_pack_kwh from vehicle_identity (vi, via LEFT JOIN).

    N3-W2: mutant 8 reverts the FROM clause to vehicle_identity; this test catches
    it on its own assertion.
    """
    import vehicle_starting_facts as vsf

    sql = vsf._build_vehicle_identity_sql("staging", ["TESTVIN000000001"])

    # in_service_date comes from dimensions.vins (alias v).
    # Mutant 8: FROM adp_staging_dimensions.vins → adp_staging_vehicle_identity.vehicle_identity
    # → "FROM adp_staging_dimensions.vins" no longer in sql → assertion fails.
    assert "FROM adp_staging_dimensions.vins" in sql, (
        "_build_vehicle_identity_sql must SELECT from adp_staging_dimensions.vins. "
        "N-C1 fix: in_service_date is a column of vins, not vehicle_identity. "
        "Mutant 8: FROM changed to vehicle_identity → this assertion fails."
    )
    # battery_pack_kwh comes from vehicle_identity (alias vi, via LEFT JOIN).
    assert "LEFT JOIN adp_staging_vehicle_identity.vehicle_identity vi" in sql, (
        "_build_vehicle_identity_sql must LEFT JOIN vehicle_identity for battery_pack_kwh. "
        "Mutant 8: the JOIN clause confirms battery_pack_kwh source is vehicle_identity."
    )


# ---------------------------------------------------------------------------
# N3-S1: apply-path prefix test — apply guard admits main()'s own SELECT
# ---------------------------------------------------------------------------


def test_main_apply_guard_admits_build_sql() -> None:
    """install_apply_guard admits the SQL _build_vehicle_identity_sql builds.

    N3-S1: scratch NW3-apply (drop in_service_date from apply prefix) survived 56/56
    because nothing tested the apply-path prefix against the SQL main() builds.
    """
    import readonly_guard as _rg

    _rg._uninstall_process_guard_for_tests()
    boto3.DEFAULT_SESSION = None
    try:
        _rg.install_apply_guard(**_APPLY_GUARD_PARAMS)
        athena = boto3.client(
            "athena",
            region_name="us-east-1",
            aws_access_key_id="testing",
            aws_secret_access_key="testing",
        )
        vin = "VEHAPLTEST0000001"
        sql = _vsf_for_guard._build_vehicle_identity_sql("staging", [vin])
        with Stubber(athena) as stubber:
            stubber.add_response(
                "start_query_execution",
                {"QueryExecutionId": "apply-s1-qid"},
            )
            try:
                resp = athena.start_query_execution(
                    QueryString=sql,
                    WorkGroup="cms-staging-analytics",
                    QueryExecutionContext={"Catalog": "AwsDataCatalog"},
                    ResultConfiguration={"OutputLocation": "s3://test-bucket/out/"},
                )
            except ReadOnlyViolation as exc:
                pytest.fail(
                    f"apply guard must admit the SELECT _build_vehicle_identity_sql builds. "
                    f"Got: {exc}\n"
                    "NW3-apply: if the apply prefix drifts from the SQL, the guard refuses "
                    "its own SELECT before any write — this assertion catches the drift."
                )
        assert resp.get("QueryExecutionId") == "apply-s1-qid", (
            "apply guard must forward the approved SELECT to the Stubber."
        )
    finally:
        _rg._uninstall_process_guard_for_tests()
        boto3.DEFAULT_SESSION = None


# ---------------------------------------------------------------------------
# N3-S3: duplicate ADP row raises, matching enrollment's fetch_dimensions
# ---------------------------------------------------------------------------


def test_main_dry_run_refuses_duplicate_adp_rows(monkeypatch) -> None:
    """main() dry-run raises ValueError if ADP returns more than one row for the
    same VIN, matching enrollment's fetch_dimensions behaviour.

    N3-S3: previously the dict silently kept the last row.
    """
    import vehicle_starting_facts as vsf
    import readonly_guard as _rg

    vin = "VEHDUPL0000000001"

    class _FakeTableDupl:
        def scan(self, **_kw):
            return {"Items": [{"vehicleId": vin, "vin": vin}]}

    class _FakeAthenaDupl:
        def start_query_execution(self, **_kw):
            return {"QueryExecutionId": "dupl-qid"}

        def get_query_execution(self, QueryExecutionId, **_kw):
            return {"QueryExecution": {"Status": {"State": "SUCCEEDED"}}}

        def get_query_results(self, QueryExecutionId, MaxResults=1000, **_kw):
            return {"ResultSet": {"Rows": [
                {"Data": [
                    {"VarCharValue": "vin"},
                    {"VarCharValue": "battery_pack_kwh"},
                    {"VarCharValue": "in_service_date"},
                ]},
                {"Data": [
                    {"VarCharValue": vin},
                    {"VarCharValue": "75.0"},
                    {"VarCharValue": "2023-01-01"},
                ]},
                # second row for the same VIN → duplicate
                {"Data": [
                    {"VarCharValue": vin},
                    {"VarCharValue": "80.0"},
                    {"VarCharValue": "2023-06-01"},
                ]},
            ]}}

    monkeypatch.setattr(vsf, "_build_clients",
                        lambda stage: (_FakeTableDupl(), _FakeAthenaDupl()))
    try:
        with pytest.raises(ValueError, match="more than one"):
            vsf.main(["--stage", "staging",
                      "--athena-output", "s3://test-bucket/results/"])
    finally:
        _rg._uninstall_process_guard_for_tests()
        import boto3 as _b3; _b3.DEFAULT_SESSION = None
