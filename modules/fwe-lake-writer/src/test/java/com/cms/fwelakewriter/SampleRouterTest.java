package com.cms.fwelakewriter;

import com.cms.fwedecode.Sample;
import org.junit.jupiter.api.Test;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;

import java.io.IOException;
import java.nio.file.Path;
import java.util.Iterator;
import java.util.List;
import java.util.Map;
import java.util.Set;

import static org.junit.jupiter.api.Assertions.*;

/**
 * Tests for SampleRouter — routing by signal-name prefix AND signal ID.
 *
 * <p>spec: 2026-12-01-fwe-every-sample-stored T6.1
 * spec: 2026-12-07-vss-6-1-signal-alignment D8 (ID fail-safe for renamed signals)
 *
 * <p>Mutation log (applied and confirmed at write time per testing.md §"Mutation testing
 * at the green boundary"):
 * <pre>
 * M-R1 (substring "Location" check instead of prefix check):
 *   Change: startsWith(prefix) → signalName.contains("Location")
 *   → test_geofence_center_longitude_routes_to_location FAIL ✓ caught
 *     ("Vehicle.CMS.Fleet.Geofence.Center.Longitude" does not contain "Location";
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
 *
 * M-EMPTY-IDS (spec D8 mutant: locationSignalIds emptied → ID check is a no-op):
 *   Change: Set.copyOf(locationSignalIds) → Set.of() inside SampleRouter constructor
 *   → test_location_signal_id_routes_to_location FAIL ✓ caught
 *     (signalId=219, name "Vehicle.Something.Unrelated" not matching any prefix
 *      → with empty IDs: SIGNAL_SAMPLES; test expects LOCATION_SAMPLES)
 *   → test_renamed_signal_routes_by_id_when_prefix_misses FAIL ✓ caught
 *     (signalId=219, new path not matching prefix → with empty IDs: SIGNAL_SAMPLES)
 *
 * Both mutants (M-EMPTY-IDS) were applied to SampleRouter.java, mvn test run,
 * failures confirmed, then reverted.
 * </pre>
 */
class SampleRouterTest {

    // Location prefixes from deployment/config/fwe_lake.yaml
    private static final List<String> LOCATION_PREFIXES = List.of(
            "Vehicle.CurrentLocation.",
            "Vehicle.Fleet.Geofence.Center.",
            "Vehicle.CMS.Fleet.Geofence.Center.");

    // Location signal IDs from deployment/config/fwe_lake.yaml (spec D8)
    // 219: Vehicle.CurrentLocation.Latitude
    // 220: Vehicle.CurrentLocation.Longitude
    // 233: Vehicle.CMS.Fleet.Geofence.Center.Latitude  (renamed in VSS 6.1; old path in renames-6.1.json)
    // 234: Vehicle.CMS.Fleet.Geofence.Center.Longitude (renamed in VSS 6.1; old path in renames-6.1.json)
    private static final Set<Integer> LOCATION_IDS = Set.of(219, 220, 233, 234);

    private final SampleRouter router = new SampleRouter(LOCATION_PREFIXES, LOCATION_IDS);

    // ── Helper: pre-rename path from deployment/config/vss/renames-6.1.json ───

    /** Repo-relative path; mvn runs with the module dir as cwd. */
    private static final Path RENAMES = Path.of("../../deployment/config/vss/renames-6.1.json");

    /** Returns the pre-VSS-6.1 path that renames-6.1.json maps to {@code newPath}. */
    static String oldPathFor(String newPath) {
        try {
            JsonNode root = new ObjectMapper().readTree(RENAMES.toFile());
            for (Iterator<Map.Entry<String, JsonNode>> it = root.fields(); it.hasNext(); ) {
                Map.Entry<String, JsonNode> e = it.next();
                if (newPath.equals(e.getValue().asText())) return e.getKey();
            }
        } catch (IOException ex) {
            throw new IllegalStateException("cannot read " + RENAMES.toAbsolutePath(), ex);
        }
        throw new IllegalStateException(newPath + " is not a rename target in " + RENAMES);
    }

    private static final String NEW_GEOFENCE_LON = "Vehicle.CMS.Fleet.Geofence.Center.Longitude";
    private static final String NEW_GEOFENCE_LAT = "Vehicle.CMS.Fleet.Geofence.Center.Latitude";

    // ── Helper: build a Sample (8-argument constructor, complexType=false) ───

    private static Sample dbl(String signalName) {
        return new Sample("v1", signalName, 1, 1_000L, 1.0, "decoder", null, false);
    }

    private static Sample dblWithId(String signalName, int signalId) {
        return new Sample("v1", signalName, signalId, 1_000L, 1.0, "decoder", null, false);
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
     * Mutation M-R1: the new Geofence longitude path does not contain the
     * substring "Location", so a contains-based check would misroute it to
     * SIGNAL_SAMPLES. The prefix check correctly routes it to LOCATION_SAMPLES.
     */
    @Test
    void test_geofence_center_longitude_routes_to_location() {
        // Mutation M-R1: changing to .contains("Location") would route this to
        // SIGNAL_SAMPLES because "Longitude" doesn't contain "Location".
        assertEquals(SampleTable.LOCATION_SAMPLES,
                router.route(dbl(NEW_GEOFENCE_LON)),
                "Geofence center coordinates must route to LOCATION_SAMPLES. "
                + "Mutation M-R1 (substring 'Location') misroutes this to SIGNAL_SAMPLES.");
    }

    @Test
    void test_geofence_center_latitude_routes_to_location() {
        assertEquals(SampleTable.LOCATION_SAMPLES,
                router.route(dbl(NEW_GEOFENCE_LAT)));
    }

    /**
     * Alias period (fwe_lake.yaml, spec D8): uploads decoded with the pre-6.1 Geofence name keep
     * arriving after the rename. With an ID outside the ID set, only the OLD prefix can route them.
     * Mutation: drop the old prefix from the list → SIGNAL_SAMPLES → caught.
     */
    @Test
    void test_old_geofence_prefix_name_routes_to_location_by_prefix() {
        String oldLon = oldPathFor(NEW_GEOFENCE_LON);
        assertNotEquals(NEW_GEOFENCE_LON, oldLon);
        assertEquals(SampleTable.LOCATION_SAMPLES, router.route(dblWithId(oldLon, 99999)),
                "pre-rename Geofence name " + oldLon + " must still route to LOCATION_SAMPLES by prefix.");
    }

    /**
     * New VSS 6.1 Geofence prefix routes by prefix alone (ID outside the set).
     * Mutation: drop the new prefix from the list → SIGNAL_SAMPLES → caught.
     */
    @Test
    void test_new_geofence_prefix_name_routes_to_location_by_prefix() {
        assertEquals(SampleTable.LOCATION_SAMPLES, router.route(dblWithId(NEW_GEOFENCE_LAT, 99999)),
                "new Geofence name must route to LOCATION_SAMPLES by prefix.");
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
                router.route(dbl("Vehicle.Powertrain.CombustionEngine.Speed")));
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
     * Vehicle.CMS.Navigation.Heading is NOT a location-prefix signal — it does not start
     * with any configured prefix — and routes to signal_samples.
     * Spec D3's actual heading case; review-g4-6-cycle1.md Suggestion.
     */
    @Test
    void test_navigation_heading_routes_to_signal_samples() {
        // Vehicle.CMS.Navigation.Heading does not start with any location prefix → SIGNAL_SAMPLES.
        assertEquals(SampleTable.SIGNAL_SAMPLES,
                router.route(dbl("Vehicle.CMS.Navigation.Heading")),
                "Vehicle.CMS.Navigation.Heading is not a location-prefix signal "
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

    // ── Signal-ID routing tests (spec D8) ─────────────────────────────────────

    /**
     * A signal whose signalId is in the location ID set routes to LOCATION_SAMPLES
     * regardless of the signal name, even when the name does not match any prefix.
     *
     * <p>Mutation M-EMPTY-IDS (spec D8 mutant): emptying locationSignalIds → signalId=219
     * not in empty set → "Vehicle.Something.Unrelated" not matching any prefix →
     * routes to SIGNAL_SAMPLES → FAIL ✓ caught.
     */
    @Test
    void test_location_signal_id_routes_to_location() {
        // signalId=219 (Vehicle.CurrentLocation.Latitude) but with an unrelated name —
        // simulates a scenario where name resolution is unavailable or returns a stub.
        // The ID in the set guarantees LOCATION_SAMPLES even without a prefix match.
        // Mutation M-EMPTY-IDS: ID set emptied → routes to SIGNAL_SAMPLES → FAIL ✓.
        Sample s = dblWithId("Vehicle.Something.Unrelated", 219);
        assertEquals(SampleTable.LOCATION_SAMPLES, router.route(s),
                "signalId=219 must route to LOCATION_SAMPLES via the ID check "
                + "(Mutation M-EMPTY-IDS: empty IDs → SIGNAL_SAMPLES → FAIL).");
    }

    /**
     * Prefix-based routing still works for a signal whose ID is NOT in the ID set.
     *
     * <p>Mutation: remove prefix check → routes to SIGNAL_SAMPLES → FAIL.
     */
    @Test
    void test_location_prefix_still_routes_without_id() {
        // signalId=99999 (not in LOCATION_IDS); name starts with the CurrentLocation prefix.
        // ID check misses; prefix check catches it → LOCATION_SAMPLES.
        Sample s = dblWithId("Vehicle.CurrentLocation.Latitude", 99999);
        assertEquals(SampleTable.LOCATION_SAMPLES, router.route(s),
                "prefix match must still route to LOCATION_SAMPLES when signalId is not in the ID set.");
    }

    /**
     * A renamed location signal (spec D8): the signal has a new VSS 6.1 path that no longer
     * matches the old prefix, but its numeric ID is stable and still in the ID set.
     * The ID check catches it before the prefix check is evaluated.
     *
     * <p>This is the precise scenario from spec D8: after VSS 6.1 migration, ID 219 (or 233/234)
     * might decode with a new path not under "Vehicle.CurrentLocation." or
     * "Vehicle.Fleet.Geofence.Center.". The ID guard prevents it from silently
     * falling into signal_samples.
     *
     * <p>Mutation M-EMPTY-IDS (spec D8 mutant): emptying locationSignalIds → ID check is a no-op
     * → "SomeNew.Path.Not.Under.VehicleCurrentLocation" does not match any prefix →
     * routes to SIGNAL_SAMPLES → FAIL ✓ caught. This is the "Geofence test fails" mutant
     * named in spec D8.
     */
    @Test
    void test_renamed_signal_routes_by_id_when_prefix_misses() {
        // signalId=219 (Vehicle.CurrentLocation.Latitude in old VSS; imagine it renames).
        // The new path does NOT start with either configured prefix.
        // The ID check catches it → LOCATION_SAMPLES.
        // Mutation M-EMPTY-IDS: empty IDs → prefix also misses → SIGNAL_SAMPLES → FAIL ✓.
        Sample s = dblWithId("SomeNew.Path.Not.Under.VehicleCurrentLocation", 219);
        assertEquals(SampleTable.LOCATION_SAMPLES, router.route(s),
                "signalId=219 with a new path not matching any prefix must still route to "
                + "LOCATION_SAMPLES via the ID guard (spec D8). "
                + "Mutation M-EMPTY-IDS: empty IDs → SIGNAL_SAMPLES → FAIL ✓.");
    }

    /**
     * When the ID set is empty, the router degrades gracefully to prefix-only routing.
     * A signal matching the prefix still routes to LOCATION_SAMPLES.
     *
     * <p>This covers the fail-safe case: an operator may deploy without location_signal_ids
     * configured; routing must still work for pre-migration signal names.
     */
    @Test
    void test_empty_id_set_still_works_prefix_only() {
        // Empty ID set — no ID-based routing.
        SampleRouter prefixOnly = new SampleRouter(LOCATION_PREFIXES, Set.of());
        // Geofence center signal matches the prefix; must still route to LOCATION_SAMPLES.
        Sample s = dblWithId(NEW_GEOFENCE_LON, 99999);
        assertEquals(SampleTable.LOCATION_SAMPLES, prefixOnly.route(s),
                "prefix match must route to LOCATION_SAMPLES even when the ID set is empty.");
    }

    /**
     * A null ID set is a misconfiguration and must be rejected at construction time.
     * (An empty Set is allowed; null is not — the distinction prevents silent NPE at route time.)
     */
    @Test
    void test_null_id_set_rejected() {
        assertThrows(IllegalArgumentException.class,
                () -> new SampleRouter(LOCATION_PREFIXES, null),
                "A null locationSignalIds must be rejected at construction time.");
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
                () -> new SampleRouter(List.of("Vehicle.CurrentLocation.", ""), LOCATION_IDS),
                "An empty prefix must be rejected at construction time.");
    }

    @Test
    void test_blank_prefix_throws() {
        assertThrows(IllegalArgumentException.class,
                () -> new SampleRouter(List.of("   "), LOCATION_IDS),
                "A blank (all-whitespace) prefix must be rejected at construction time.");
    }

    @Test
    void test_null_prefix_throws() {
        List<String> withNull = new java.util.ArrayList<>();
        withNull.add("Vehicle.CurrentLocation.");
        withNull.add(null);
        assertThrows(IllegalArgumentException.class,
                () -> new SampleRouter(withNull, LOCATION_IDS),
                "A null prefix must be rejected at construction time.");
    }

    @Test
    void test_empty_prefix_list_accepted() {
        // No location prefixes or IDs → everything routes to signal_samples.
        SampleRouter noLocation = new SampleRouter(List.of(), Set.of());
        assertEquals(SampleTable.SIGNAL_SAMPLES,
                noLocation.route(dbl("Vehicle.CurrentLocation.Latitude")));
    }
}
