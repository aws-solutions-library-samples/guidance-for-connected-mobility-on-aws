"""Tests for oem1-transform.json manifest.

B2.1 of spec 2026-06-01-cms-oem1-transform-manifest-staging-e2e.
"""
import json
import os
import pytest

MANIFEST_PATH = os.path.join(os.path.dirname(__file__), "../manifests/oem1-transform.json")
SCHEMA_PATH = os.path.join(os.path.dirname(__file__), "../transform-manifest-schema.json")

PRD_MUST_HAVE_SIGNALS = [
    "speed", "odometer", "lat", "lng", "heading", "ignitionOn", "engineRPM",
    "engineTemp", "fuelLevel", "batteryVoltage", "tire_pressure_fl", "tire_pressure_fr",
    "tire_pressure_rl", "tire_pressure_rr", "seatbeltStatus", "gearPosition", "acceleration",
    "lateralG", "throttle", "oil_life", "engine_hours_total", "traction_control",
]

# VSS 6.1 (spec 2026-12-07-vss-6-1-signal-alignment D11, 3D.4 U5b): speed km/h, odometer m, tire kPa passes
# through, so mps_to_mph, km_to_miles and kpa_to_psi are gone.
REQUIRED_UNIT_CONVERSIONS = [
    "mps_to_kph", "km_to_m", "C_to_F", "mps2_to_g", "seconds_to_hours",
]

REQUIRED_ENUM_MAPS = [
    "IGNITION_STATUS", "GEAR_LEVER_POSITION", "SEAT_BELT_STATUS", "TRACTION_CONTROL_STATUS",
]

@pytest.fixture(scope="module")
def manifest():
    with open(MANIFEST_PATH) as f:
        return json.load(f)


@pytest.fixture(scope="module")
def schema():
    with open(SCHEMA_PATH) as f:
        return json.load(f)


def test_manifest_validates_against_schema(manifest, schema):
    """Schema validation must succeed."""
    import jsonschema
    jsonschema.validate(manifest, schema)


def test_all_must_have_signals_present(manifest):
    """All 22 PRD MUST-HAVE signals have a signal_mappings entry."""
    mapped = {m["cms_field"] for m in manifest["signal_mappings"]}
    missing = [s for s in PRD_MUST_HAVE_SIGNALS if s not in mapped]
    assert not missing, f"Missing PRD MUST-HAVE signals: {missing}"


def test_all_unit_conversions_present(manifest):
    """All 5 required unit_conversions are declared in the manifest."""
    uc = manifest.get("unit_conversions", {})
    missing = [k for k in REQUIRED_UNIT_CONVERSIONS if k not in uc]
    assert not missing, f"Missing unit_conversions: {missing}"
    assert len(uc) >= 5


def test_all_enum_maps_present(manifest):
    """All 4 required enum maps are present."""
    em = manifest.get("enum_maps", {})
    missing = [k for k in REQUIRED_ENUM_MAPS if k not in em]
    assert not missing, f"Missing enum_maps: {missing}"
    assert len(em) >= 4


# OEM1 diagnostics and trips (prompt 412, issue 2026-12-17-data-processing-suite-red). The B2.1 manifest (06-02)
# carried four VHA mappings (diagnostic_warning, diagnostic_warning_cleared, dtc_set, dtc_cleared), a manifest
# severity_map that promoted HIGH + DTC on ENGINE/BRAKE/SAFETY to CRITICAL, and a trip_report keyed on trip_id, all
# matched on type.googleapis.com/oem1.ext.telemetry.event.*. That namespace doesn't exist in the OEM1 stream, so none
# of them ever fired; 63e739851 (spec 2026-06-08-cms-oem1-event-handling) deleted them and matched the real
# autonomic.ext.event.Event types instead. 80225dac6 (spec 2026-06-09-cms-oem1-dtc-engine-light-pipeline) routes
# every diagnostic through one cms.vha_diagnostic_event mapping; MaintenanceProcessor.handleCanonicalIndicatorEvent
# derives the four DTC outcomes and maps severity there. The HIGH + DTC system promotion was replaced, not moved:
# that spec's decisions.md § B.ε.3 makes the vendor's severity authoritative (mapSeverity: URGENT -> CRITICAL,
# HIGH -> HIGH, unknown -> HIGH), asserted by MaintenanceProcessorOEMCanonicalDtcTest's URGENT case. These tests pin
# that contract instead of the deleted placeholders.
MAINTENANCE_PROCESSOR = os.path.join(
    os.path.dirname(__file__), "../../../modules/flink/src/main/java/com/cms/telemetry/MaintenanceProcessor.java")
DEAD_EVENT_NAMESPACE = "oem1.ext.telemetry.event."


def _event_mapping(manifest, cms_event_type):
    found = [m for m in manifest.get("event_mappings", []) if m["cms_event_type"] == cms_event_type]
    assert len(found) == 1, f"expected exactly one {cms_event_type} event_mapping, got {len(found)}"
    return found[0]


def _indicator_handler_fields():
    """The json fields handleCanonicalIndicatorEvent reads, parsed from the Java source."""
    import re
    src = open(MAINTENANCE_PROCESSOR).read()
    start = src.index("private void handleCanonicalIndicatorEvent(")
    end = src.index("private static String mapSeverity(", start)
    fields = set(re.findall(r'extractValue\(\s*json\s*,\s*"([^"]+)"\s*\)', src[start:end]))
    assert len(fields) >= 10, f"parsed too few handler fields ({sorted(fields)}); has the method moved?"
    # timestamp and vehicleId are the envelope's (timestamp_field, vehicle_id_extraction), written by
    # OEMTelemetryProcessor for every mapping, not event extractions.
    return fields - {"timestamp", "vehicleId"}


def test_no_event_mapping_targets_the_nonexistent_namespace(manifest):
    """No event mapping matches oem1.ext.telemetry.event.* (it never fired; 63e739851)."""
    dead = [m["cms_event_type"] for m in manifest.get("event_mappings", [])
            if DEAD_EVENT_NAMESPACE in json.dumps({k: v for k, v in m.items() if k != "_comment"})]
    assert not dead, f"event_mappings on the nonexistent {DEAD_EVENT_NAMESPACE}* namespace: {dead}"


def test_vha_diagnostics_route_through_one_canonical_mapping(manifest):
    """Every OEM1 diagnostic is one cms.vha_diagnostic_event, matched on the custom string label."""
    m = _event_mapping(manifest, "cms.vha_diagnostic_event")
    assert m["match"] == {"stringLabelEndsWith": ":custom:vha-diagnostics-processed-event"}, m["match"]
    assert len(m["uniqueness_key"]) >= 4, f"uniqueness_key must have >=4 fields, got {m['uniqueness_key']}"
    assert {"vehicleId", "indicator", "dtc_code"} <= set(m["uniqueness_key"]), m["uniqueness_key"]
    # Severity is the processor's (mapSeverity), not a manifest rule: a severity_map here would be a second writer.
    assert "severity_map" not in m, "severity is mapped in MaintenanceProcessor.mapSeverity, not the manifest"


def test_vha_diagnostic_extraction_feeds_every_field_the_handler_reads(manifest):
    """Each field handleCanonicalIndicatorEvent reads is extracted by the manifest (else it reads null)."""
    extraction = _event_mapping(manifest, "cms.vha_diagnostic_event")["extraction"]
    missing = sorted(_indicator_handler_fields() - set(extraction))
    assert not missing, f"MaintenanceProcessor reads fields the manifest never extracts: {missing}"


def test_canonical_trip_report_mapping_present(manifest):
    """cms.trip_report matches the real TRIP_REPORT event and carries its time and trip totals."""
    trip = _event_mapping(manifest, "cms.trip_report")
    assert trip["match"] == {"wellKnownLabel": "TRIP_REPORT"}, trip["match"]
    extraction = trip.get("extraction", {})
    for field in ("occurred_at", "distance_km", "odometer_km", "max_speed_mps"):
        assert field in extraction, f"trip_report extraction missing {field}"


@pytest.mark.xfail(strict=True, reason=(
    "issue 2026-12-17-oem1-trip-report-no-trip-identity: TripProcessor keys and closes a cms.trip_report on "
    "trip_id / trip_state, which the OEM1 manifest doesn't extract. strict: when the gap is fixed this passes, "
    "and the marker has to go."))
def test_trip_report_extraction_carries_the_fields_trip_processor_keys_on(manifest):
    extraction = _event_mapping(manifest, "cms.trip_report").get("extraction", {})
    assert {"trip_id", "trip_state"} <= set(extraction)


def test_deferred_signals_nonempty(manifest):
    """metadata.deferred_signals is a non-empty list."""
    deferred = manifest.get("metadata", {}).get("deferred_signals", [])
    assert isinstance(deferred, list), "deferred_signals must be a list"
    assert len(deferred) > 0, "deferred_signals must not be empty"
    # Each entry must have source_signal and reason
    for entry in deferred:
        assert "source_signal" in entry, f"deferred entry missing source_signal: {entry}"
        assert "reason" in entry, f"deferred entry missing reason: {entry}"


def test_created_by_audit_trail(manifest):
    """metadata.created_by has all 4 wizard audit-trail fields."""
    created_by = manifest.get("metadata", {}).get("created_by", {})
    assert isinstance(created_by, dict), "created_by must be an object"
    for field in ("user_id", "timestamp", "wizard_version", "manifest_version"):
        assert field in created_by, f"created_by missing field: {field}"
        assert created_by[field], f"created_by.{field} must be non-empty"
    # The audit trail names the manifest it describes (2.2.0 since 9605e282a, the stringLabelEndsWith predicate).
    assert created_by["manifest_version"] == manifest["manifest_version"], (
        f"created_by.manifest_version {created_by['manifest_version']!r} != manifest_version "
        f"{manifest['manifest_version']!r}")


# ---------------------------------------------------------------------------
# B2 Way B — source_path format and compound-row tests
# ---------------------------------------------------------------------------

WAY_B_SIGNAL_PATH = {
    "SPEED":                    "[?signal.wksSignal=SPEED].speedValue.speed",
    "ODOMETER":                 "[?signal.wksSignal=ODOMETER].doubleValue",
    # location is a list of threeDPoint fixes in the real stream (7634b9c53, issue 2026-06-08-way-b-manifest-defects:
    # the 06-08 soak's match rate went from 41% to 98.8% with this path).
    "POSITION_LAT":             "[?signal.wksSignal=POSITION].positionValue.location[0].threeDPoint.latitude",
    "POSITION_LNG":             "[?signal.wksSignal=POSITION].positionValue.location[0].threeDPoint.longitude",
    "HEADING":                  "[?signal.wksSignal=HEADING].headingValue.heading",
    "IGNITION_STATUS":          "[?signal.wksSignal=IGNITION_STATUS].enumValue.ignitionStatus",
    "ENGINE_SPEED":             "[?signal.wksSignal=ENGINE_SPEED].int64Value",
    "ENGINE_COOLANT_TEMP":      "[?signal.wksSignal=ENGINE_COOLANT_TEMP].doubleValue",
    "FUEL_LEVEL":               "[?signal.wksSignal=FUEL_LEVEL].doubleValue",
    "BATTERY_VOLTAGE":          "[?signal.wksSignal=BATTERY_VOLTAGE].doubleValue",
    "TIRE_PRESSURE_FL":         "[?signal.wksSignal=TIRE_PRESSURE][?tags[?name.wktName=VEHICLE_WHEEL].value.wheelTagValue=FRONT_LEFT].doubleValue",
    "TIRE_PRESSURE_FR":         "[?signal.wksSignal=TIRE_PRESSURE][?tags[?name.wktName=VEHICLE_WHEEL].value.wheelTagValue=FRONT_RIGHT].doubleValue",
    "TIRE_PRESSURE_RL":         "[?signal.wksSignal=TIRE_PRESSURE][?tags[?name.wktName=VEHICLE_WHEEL].value.wheelTagValue=REAR_LEFT].doubleValue",
    "TIRE_PRESSURE_RR":         "[?signal.wksSignal=TIRE_PRESSURE][?tags[?name.wktName=VEHICLE_WHEEL].value.wheelTagValue=REAR_RIGHT].doubleValue",
    "SEAT_BELT_STATUS":         "[?signal.wksSignal=SEAT_BELT_STATUS].enumValue.seatbeltStatus",
    "GEAR_LEVER_POSITION":      "[?signal.wksSignal=GEAR_LEVER_POSITION].enumValue.gearPosition",
    "ACCELERATION_LONGITUDINAL":"[?signal.wksSignal=ACCELERATION].threeAxisValue.x",
    "ACCELERATION_LATERAL":     "[?signal.wksSignal=ACCELERATION].threeAxisValue.y",
    "THROTTLE_POSITION":        "[?signal.wksSignal=THROTTLE_POSITION].doubleValue",
    "OIL_LIFE_REMAINING":       "[?signal.wksSignal=OIL_LIFE_REMAINING].doubleValue",
    "TOTAL_ENGINE_TIME":        "[?signal.wksSignal=TOTAL_ENGINE_TIME].doubleValue",
    "TRACTION_CONTROL_STATUS":  "[?signal.wksSignal=TRACTION_CONTROL_STATUS].enumValue.offOnStatus",
}


def _signal_map(manifest):
    return {r["source_signal"]: r for r in manifest["signal_mappings"]}


def test_way_b_all_source_paths_match_table(manifest):
    """Every signal_mapping source_path matches the architect-signed-off Way B table exactly."""
    by_signal = _signal_map(manifest)
    for source_signal, expected_path in WAY_B_SIGNAL_PATH.items():
        row = by_signal.get(source_signal)
        assert row is not None, f"Missing signal_mapping for source_signal={source_signal}"
        assert row["source_path"] == expected_path, (
            f"{source_signal}: expected source_path\n  {expected_path!r}\n"
            f"  got {row['source_path']!r}"
        )


def test_way_b_tire_pressure_compound_rows_have_distinct_tag_predicates(manifest):
    """4 TIRE_PRESSURE compound rows each have a distinct VEHICLE_WHEEL tag predicate."""
    tire_rows = [r for r in manifest["signal_mappings"] if r["source_signal"].startswith("TIRE_PRESSURE")]
    assert len(tire_rows) == 4, f"Expected 4 TIRE_PRESSURE rows, got {len(tire_rows)}"
    wheel_values = {"FRONT_LEFT", "FRONT_RIGHT", "REAR_LEFT", "REAR_RIGHT"}
    for row in tire_rows:
        path = row["source_path"]
        assert "VEHICLE_WHEEL" in path, f"VEHICLE_WHEEL tag predicate missing in {row['source_signal']}: {path}"
        # Each path must end with .doubleValue
        assert path.endswith(".doubleValue"), f"Expected .doubleValue at end: {path}"
    # All 4 wheel values present across the 4 paths
    found = set()
    for row in tire_rows:
        for wv in wheel_values:
            if wv in row["source_path"]:
                found.add(wv)
    assert found == wheel_values, f"Missing wheel tag values: {wheel_values - found}"


def test_way_b_acceleration_compound_rows_use_three_axis_subfield(manifest):
    """ACCELERATION_LONGITUDINAL uses threeAxisValue.x; ACCELERATION_LATERAL uses threeAxisValue.y."""
    by_signal = _signal_map(manifest)
    long_row = by_signal["ACCELERATION_LONGITUDINAL"]
    lat_row = by_signal["ACCELERATION_LATERAL"]
    assert long_row["source_path"].endswith(".threeAxisValue.x"), (
        f"LONGITUDINAL must use .threeAxisValue.x, got: {long_row['source_path']}"
    )
    assert lat_row["source_path"].endswith(".threeAxisValue.y"), (
        f"LATERAL must use .threeAxisValue.y, got: {lat_row['source_path']}"
    )
    # Both share the same signal selector
    assert "[?signal.wksSignal=ACCELERATION]" in long_row["source_path"]
    assert "[?signal.wksSignal=ACCELERATION]" in lat_row["source_path"]


def test_way_b_position_uses_position_value_sub_fields(manifest):
    """POSITION_LAT and POSITION_LNG read the first fix's threeDPoint (P-POS pattern, 7634b9c53)."""
    by_signal = _signal_map(manifest)
    lat_row = by_signal["POSITION_LAT"]
    lng_row = by_signal["POSITION_LNG"]
    assert lat_row["source_path"].endswith("positionValue.location[0].threeDPoint.latitude")
    assert lng_row["source_path"].endswith("positionValue.location[0].threeDPoint.longitude")
    # Both share the same signal selector
    assert "[?signal.wksSignal=POSITION]" in lat_row["source_path"]
    assert "[?signal.wksSignal=POSITION]" in lng_row["source_path"]


def test_way_b_enum_rows_use_per_signal_sub_fields(manifest):
    """Enum-valued rows reference the per-signal enumValue sub-field (P-ENUM pattern)."""
    expected = {
        "IGNITION_STATUS":       "enumValue.ignitionStatus",
        "SEAT_BELT_STATUS":      "enumValue.seatbeltStatus",
        "GEAR_LEVER_POSITION":   "enumValue.gearPosition",
        "TRACTION_CONTROL_STATUS": "enumValue.offOnStatus",
    }
    by_signal = _signal_map(manifest)
    for source_signal, sub_field in expected.items():
        row = by_signal[source_signal]
        assert sub_field in row["source_path"], (
            f"{source_signal}: expected {sub_field!r} in source_path, got {row['source_path']!r}"
        )


def test_way_b_total_engine_time_uses_named_unit_conversion(manifest):
    """TOTAL_ENGINE_TIME uses unit_conversion: 'seconds_to_hours' (no inline conversion)."""
    by_signal = _signal_map(manifest)
    row = by_signal["TOTAL_ENGINE_TIME"]
    assert row.get("unit_conversion") == "seconds_to_hours", (
        f"Expected unit_conversion='seconds_to_hours', got {row.get('unit_conversion')!r}"
    )
    assert "conversion" not in row or row.get("conversion") is None, (
        "Inline 'conversion' field must not be present; use named unit_conversion"
    )


def test_way_b_no_inline_conversion_fields_anywhere(manifest):
    """No signal_mapping row uses the legacy inline 'conversion' object (all use named unit_conversion)."""
    for row in manifest["signal_mappings"]:
        assert "conversion" not in row, (
            f"Inline 'conversion' found on {row['source_signal']}; use named unit_conversion instead"
        )


# Spec 2026-12-07-vss-6-1-signal-alignment T3.11 (3D.3a; research § 7.9 item 3): lateralG is signal 127, whose
# catalog unit is m/s^2, so the OEM's native m/s^2 passes through (no mps2_to_g). The tire rows carry the emitted
# names tire_pressure_fl..rr. Since 3D.4 U5b the rows on a conversions-6.1.json ID land in the VSS 6.1 unit: speed
# (66) m/s -> km/h, odometer (243) km -> m, tire pressure (196-205) kPa passes through. engineTemp (57),
# acceleration (126) and engine_hours_total (258) are not conversion IDs and keep their CMS steps. Every row's step
# is pinned so a change here is deliberate.
EXPECTED_UNIT_CONVERSION = {
    "speed": "mps_to_kph",
    "odometer": "km_to_m",
    "engineTemp": "C_to_F",
    "acceleration": "mps2_to_g",
    "lateralG": None,
    "engine_hours_total": "seconds_to_hours",
}


def test_unit_conversion_per_cms_field(manifest):
    """Each row's unit_conversion is the pinned one; rows not in the table carry none."""
    got = {r["cms_field"]: r.get("unit_conversion") for r in manifest["signal_mappings"]}
    for field, conv in got.items():
        assert conv == EXPECTED_UNIT_CONVERSION.get(field), (
            f"{field}: unit_conversion {conv!r}, expected {EXPECTED_UNIT_CONVERSION.get(field)!r}"
        )
    missing = set(EXPECTED_UNIT_CONVERSION) - set(got)
    assert not missing, f"pinned fields not mapped: {sorted(missing)}"


def test_lateral_g_passes_m_per_s2_through(manifest):
    """lateralG (127, m/s^2) has no mps2_to_g; the longitudinal row still does."""
    by_field = {r["cms_field"]: r for r in manifest["signal_mappings"]}
    assert "unit_conversion" not in by_field["lateralG"]
    assert by_field["acceleration"]["unit_conversion"] == "mps2_to_g"


def test_tire_rows_use_emitted_names(manifest):
    """OEM1 tire rows write tire_pressure_fl..rr, never the retired tire_fl..rr."""
    fields = {r["cms_field"] for r in manifest["signal_mappings"] if r["source_signal"].startswith("TIRE_PRESSURE")}
    assert fields == {"tire_pressure_fl", "tire_pressure_fr", "tire_pressure_rl", "tire_pressure_rr"}


# ---------------------------------------------------------------------------
# VSS 6.1 units (spec 2026-12-07-vss-6-1-signal-alignment D11, task 3D.4 U5b)
# ---------------------------------------------------------------------------
import re  # noqa: E402
from pathlib import Path  # noqa: E402

_REPO = Path(__file__).resolve().parents[3]
_CONVERSIONS = json.loads((_REPO / "deployment/config/vss/conversions-6.1.json").read_text())
_PROCESSOR = _REPO / "modules/flink/src/main/java/com/cms/telemetry/OEMTelemetryProcessor.java"

#: OEM1 cms_field -> (conversions-6.1.json ID, the step the manifest had before the switch, as a factor on the
#: OEM's native value: m/s -> mph, km -> miles, kPa -> PSI). The old CMS value is native * old_factor; the new
#: record value must be convert(old) = a * old + b.
_OEM1_CONVERTED = {
    "speed": ("66", 2.23694),
    "odometer": ("243", 0.621371),
    "tire_pressure_fl": ("196", 0.145038),
    "tire_pressure_fr": ("199", 0.145038),
    "tire_pressure_rl": ("202", 0.145038),
    "tire_pressure_rr": ("205", 0.145038),
}

#: Names the manifest uses that OEMTelemetryProcessor.convertOrNull has no case for. Since 3D.4b-2 an unknown
#: name drops the field (it used to pass through unchanged), so this must stay empty: a new unknown name fails here.
#: seconds_to_hours (258, not a VSS 6.1 conversion ID) got its case in 3D.4b-2.
_KNOWN_UNHANDLED: set = set()


def _apply(manifest, name, value):
    """The manifest's declared step *name* on *value* (None: pass-through)."""
    if name is None:
        return value
    step = manifest["unit_conversions"][name]
    if step["type"] == "multiply":
        return value * step["factor"]
    if step["type"] == "divide":
        return value / step["factor"]
    raise AssertionError(f"unexpected step type {step['type']!r} for {name}")


def _convert(signal_id, old):
    row = _CONVERSIONS[signal_id]
    return row["factor"] * old + row["offset"]


@pytest.mark.parametrize("field", sorted(_OEM1_CONVERTED))
@pytest.mark.parametrize("native", [0.0, 1.0, 13.4, 29.06, 230.0, 12345.6])
def test_oem1_conversion_fields_emit_vss_units(manifest, field, native):
    """Each OEM1 field on a conversion ID emits convert(old CMS value) of the same OEM sample.

    Within 0.01, or 1e-5 of the value when larger: the old factors (2.23694, 0.621371, 0.145038) are roundings,
    so native -> old unit -> VSS unit differs from the exact metric step by up to 2e-6 of the value (0.02 km/h
    at 12,345.6 m/s, 3.8 m at 12,345.6 km).
    """
    sid, old_factor = _OEM1_CONVERTED[field]
    row = {r["cms_field"]: r for r in manifest["signal_mappings"]}[field]
    got = _apply(manifest, row.get("unit_conversion"), native)
    expected = _convert(sid, native * old_factor)
    assert got == pytest.approx(expected, abs=0.01, rel=1e-5), (field, native, got, expected)


def test_oem1_speed_and_odometer_use_exact_metric_factors(manifest):
    """m/s -> km/h is x3.6 and km -> m is x1000 exactly (not the old mph/miles round trip)."""
    by_field = {r["cms_field"]: r for r in manifest["signal_mappings"]}
    assert _apply(manifest, by_field["speed"]["unit_conversion"], 20.0) == pytest.approx(72.0, abs=1e-9)
    assert _apply(manifest, by_field["odometer"]["unit_conversion"], 12.5) == pytest.approx(12500.0, abs=1e-9)
    for wheel in ("fl", "fr", "rl", "rr"):
        assert "unit_conversion" not in by_field[f"tire_pressure_{wheel}"], wheel


def _java_transform_cases():
    """{case name: factor} for OEMTelemetryProcessor.convertOrNull's ``return value * <factor>`` cases."""
    src = _PROCESSOR.read_text()
    body = src[src.index("static Double convertOrNull("):]
    body = body[: body.index("default:")]
    cases = {}
    for name, expr in re.findall(r'case "([^"]+)":\s*return ([^;]+);', body):
        m = re.fullmatch(r"value \* ([0-9.]+)", expr.strip())
        cases[name] = float(m.group(1)) if m else expr.strip()
    return cases


def test_every_manifest_step_is_a_processor_case(manifest):
    """The processor hard-codes its steps and drops a field whose name it doesn't know (convertOrNull's default
    branch, 3D.4b-2), so every name the manifest uses must be a case there."""
    cases = _java_transform_cases()
    used = {r["unit_conversion"] for r in manifest["signal_mappings"] if r.get("unit_conversion")}
    unhandled = used - set(cases)
    assert unhandled == _KNOWN_UNHANDLED, f"steps the Flink processor does not apply: {sorted(unhandled)}"


def test_processor_factors_match_manifest_for_vss_steps(manifest):
    """The Flink case behind each VSS 6.1 step multiplies by the manifest's declared factor."""
    cases = _java_transform_cases()
    for name in ("mps_to_kph", "km_to_m"):
        step = manifest["unit_conversions"][name]
        assert step["type"] == "multiply", name
        assert cases[name] == pytest.approx(step["factor"], abs=1e-12), (name, cases[name], step["factor"])
