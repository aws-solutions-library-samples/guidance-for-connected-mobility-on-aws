package com.cms.fwelakewriter;

import com.cms.fwedecode.Sample;
import org.junit.jupiter.api.Test;

import java.util.List;

import static org.junit.jupiter.api.Assertions.*;

/**
 * Tests for SampleRouter — routing by signal-name prefix.
 *
 * <p>spec: 2026-12-01-fwe-every-sample-stored T6.1
 *
 * <p>Mutation log:
 * <pre>
 * M-R1 (substring "Location" check instead of prefix check):
 *   Change: startsWith(prefix) → signalName.contains("Location")
 *   → test_geofence_center_longitude_routes_to_location FAIL ✓ caught
 *     ("Vehicle.Fleet.Geofence.Center.Longitude" does not contain "Location";
 *      a substring check would route it to SIGNAL_SAMPLES.)
 *   → test_current_location_latitude_routes_to_location still passes (misses the mutation;
 *      "Location" is a substring of "CurrentLocation").
 *   This is exactly the "heading/geofence misroute" the spec describes: Geofence
 *   center coordinates don't have "Location" in the name but are still location signals.
 *
 * M-EMPTY-PREFIX (empty prefix allowed — no blank check in constructor):
 *   Change: removed the isBlank() guard in SampleRouter constructor
 *   → test_empty_prefix_throws FAIL ✓ caught
 *   → test_blank_prefix_throws FAIL ✓ caught
 * </pre>
 */
class SampleRouterTest {

    // Location prefixes from deployment/config/fwe_lake.yaml
    private static final List<String> LOCATION_PREFIXES = List.of(
            "Vehicle.CurrentLocation.",
            "Vehicle.Fleet.Geofence.Center.");

    private final SampleRouter router = new SampleRouter(LOCATION_PREFIXES);

    // ── Helper: build a Sample (8-argument constructor, complexType=false) ───

    private static Sample dbl(String signalName) {
        return new Sample("v1", signalName, 1, 1_000L, 1.0, "decoder", null, false);
    }

    private static Sample str(String signalName, String value) {
        return new Sample("v1", signalName, 2, 1_000L, value, "decoder", null, false);
    }

    // ── Location prefix tests ─────────────────────────────────────────────────

    @Test
    void test_current_location_latitude_routes_to_location() {
        assertEquals(SampleTable.LOCATION_SAMPLES,
                router.route(dbl("Vehicle.CurrentLocation.Latitude")));
    }

    @Test
    void test_current_location_longitude_routes_to_location() {
        assertEquals(SampleTable.LOCATION_SAMPLES,
                router.route(dbl("Vehicle.CurrentLocation.Longitude")));
    }

    /**
     * Mutation M-R1: "Vehicle.Fleet.Geofence.Center.Longitude" does not contain the
     * substring "Location", so a contains-based check would misroute it to
     * SIGNAL_SAMPLES. The prefix check correctly routes it to LOCATION_SAMPLES.
     */
    @Test
    void test_geofence_center_longitude_routes_to_location() {
        // Mutation M-R1: changing to .contains("Location") would route this to
        // SIGNAL_SAMPLES because "Longitude" doesn't contain "Location".
        assertEquals(SampleTable.LOCATION_SAMPLES,
                router.route(dbl("Vehicle.Fleet.Geofence.Center.Longitude")),
                "Geofence center coordinates must route to LOCATION_SAMPLES. "
                + "Mutation M-R1 (substring 'Location') misroutes this to SIGNAL_SAMPLES.");
    }

    @Test
    void test_geofence_center_latitude_routes_to_location() {
        assertEquals(SampleTable.LOCATION_SAMPLES,
                router.route(dbl("Vehicle.Fleet.Geofence.Center.Latitude")));
    }

    /**
     * Vehicle.CurrentLocation.Heading starts with the Vehicle.CurrentLocation. prefix
     * and correctly routes to LOCATION_SAMPLES.
     * (Renamed from test_heading_routes_to_signal_samples_not_location, whose name
     * contradicted its assertion — review-g4-6-cycle1.md Suggestion.)
     */
    @Test
    void test_current_location_heading_routes_to_location() {
        assertEquals(SampleTable.LOCATION_SAMPLES,
                router.route(dbl("Vehicle.CurrentLocation.Heading")),
                "Vehicle.CurrentLocation.Heading starts with the CurrentLocation prefix "
                + "and must route to LOCATION_SAMPLES.");
    }

    // ── Signal_samples tests ──────────────────────────────────────────────────

    @Test
    void test_speed_routes_to_signal_samples() {
        assertEquals(SampleTable.SIGNAL_SAMPLES, router.route(dbl("Vehicle.Speed")));
    }

    @Test
    void test_engine_rpm_routes_to_signal_samples() {
        assertEquals(SampleTable.SIGNAL_SAMPLES,
                router.route(dbl("Vehicle.Powertrain.Engine.RPM")));
    }

    @Test
    void test_multi_rising_edge_trigger_routes_to_signal_samples() {
        // Steering steer-47a02ae1 item (3): store as value_string in signal_samples.
        assertEquals(SampleTable.SIGNAL_SAMPLES,
                router.route(str("Vehicle.MultiRisingEdgeTrigger", "triggered")));
    }

    @Test
    void test_string_dtc_signal_routes_to_signal_samples() {
        // DTC strings are not location signals.
        assertEquals(SampleTable.SIGNAL_SAMPLES,
                router.route(str("Vehicle.ECU1.DTC_INFO", "{\"DetectedDTCs\":[]}")));
    }

    /**
     * Vehicle.Navigation.Heading is NOT a location-prefix signal — it does not start
     * with either configured prefix — and routes to signal_samples.
     * Spec D3's actual heading case; review-g4-6-cycle1.md Suggestion.
     */
    @Test
    void test_navigation_heading_routes_to_signal_samples() {
        // Vehicle.Navigation.Heading does not start with "Vehicle.CurrentLocation."
        // or "Vehicle.Fleet.Geofence.Center." → SIGNAL_SAMPLES.
        assertEquals(SampleTable.SIGNAL_SAMPLES,
                router.route(dbl("Vehicle.Navigation.Heading")),
                "Vehicle.Navigation.Heading is not a location-prefix signal "
                + "and must route to SIGNAL_SAMPLES.");
    }

    @Test
    void test_unrelated_signal_containing_location_substring_still_routes_to_signal() {
        // A hypothetical signal "Vehicle.ServiceLocationId" contains "Location"
        // but does NOT start with either configured prefix → SIGNAL_SAMPLES.
        // Mutation M-R1 (contains check) would route this to LOCATION_SAMPLES — wrong.
        assertEquals(SampleTable.SIGNAL_SAMPLES,
                router.route(dbl("Vehicle.ServiceLocationId")));
    }

    // ── Empty / blank prefix guard ────────────────────────────────────────────

    /**
     * An empty prefix would match every signal name (every string starts with "")
     * and route everything to location_samples — a misconfiguration that must be
     * caught at startup.
     *
     * <p>Mutation M-EMPTY-PREFIX: removing the isBlank() guard would allow
     * this to silently route all signals to location.
     */
    @Test
    void test_empty_prefix_throws() {
        assertThrows(IllegalArgumentException.class,
                () -> new SampleRouter(List.of("Vehicle.CurrentLocation.", "")),
                "An empty prefix must be rejected at construction time.");
    }

    @Test
    void test_blank_prefix_throws() {
        assertThrows(IllegalArgumentException.class,
                () -> new SampleRouter(List.of("   ")),
                "A blank (all-whitespace) prefix must be rejected at construction time.");
    }

    @Test
    void test_null_prefix_throws() {
        List<String> withNull = new java.util.ArrayList<>();
        withNull.add("Vehicle.CurrentLocation.");
        withNull.add(null);
        assertThrows(IllegalArgumentException.class,
                () -> new SampleRouter(withNull),
                "A null prefix must be rejected at construction time.");
    }

    @Test
    void test_empty_prefix_list_accepted() {
        // No location prefixes → everything routes to signal_samples.
        SampleRouter noLocation = new SampleRouter(List.of());
        assertEquals(SampleTable.SIGNAL_SAMPLES,
                noLocation.route(dbl("Vehicle.CurrentLocation.Latitude")));
    }
}
