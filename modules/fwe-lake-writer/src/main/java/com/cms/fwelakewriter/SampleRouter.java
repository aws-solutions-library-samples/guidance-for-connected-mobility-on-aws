package com.cms.fwelakewriter;

import com.cms.fwedecode.Sample;

import java.util.List;
import java.util.Set;

/**
 * Routes a {@link Sample} to its target Iceberg table.
 *
 * <p>Routing rules (spec D3 / D4 / D8 / decisions.md):
 * <ol>
 *   <li>If {@code signalId > 0} AND {@code locationSignalIds.contains(signalId)}
 *       → {@link SampleTable#LOCATION_SAMPLES}. ID check is first because it is
 *       canonical post-VSS-migration (spec D8): a renamed signal whose new path no
 *       longer matches any configured prefix is still correctly routed by its ID.</li>
 *   <li>Else if {@code signalName} starts with any of the configured
 *       {@code locationSignalPrefixes} → {@link SampleTable#LOCATION_SAMPLES}.</li>
 *   <li>Otherwise → {@link SampleTable#SIGNAL_SAMPLES}.</li>
 * </ol>
 *
 * <p>An empty {@code locationSignalIds} Set is legal (fail-safe degrades to
 * prefix-only matching). A {@code null} Set is rejected at construction time.
 *
 * <p>The plausibility check (age / ahead window) is a separate concern handled
 * by {@link Plausibility}; implausible samples are overridden to
 * {@link SampleTable#SAMPLE_ERRORS} by the caller.
 *
 * <p>{@code Vehicle.MultiRisingEdgeTrigger} and other string-valued signals land
 * in {@link SampleTable#SIGNAL_SAMPLES} as {@code value_string} (they are not
 * location prefixes).  spec decisions.md steering steer-47a02ae1 item (3).
 *
 * <p>spec: 2026-12-01-fwe-every-sample-stored T6.1 / 2026-12-07-vss-6-1-signal-alignment D8
 *
 * <p>Mutation log (testing.md § "Mutation testing at the green boundary"):
 * <pre>
 * M-R1 (substring "Location" instead of prefix check):
 *   Change: startsWith(prefix) → signalName.contains("Location")
 *   → test_geofence_center_longitude_routes_to_location FAIL ✓ caught
 *     (the Geofence center longitude, id 234, does not contain "Location";
 *      with substring check it would route to SIGNAL_SAMPLES instead of
 *      LOCATION_SAMPLES.)
 *
 * M-EMPTY-IDS (spec D8 mutant: empty locationSignalIds Set):
 *   Change: Set.copyOf(locationSignalIds) → Set.of()
 *   → test_location_signal_id_routes_to_location FAIL ✓ caught
 *     (signalId=219 not in empty set, signalName doesn't match prefix → SIGNAL_SAMPLES)
 *   → test_renamed_signal_routes_by_id_when_prefix_misses FAIL ✓ caught
 *     (signalId=219, new path, empty IDs → prefix also misses → SIGNAL_SAMPLES)
 * </pre>
 */
public final class SampleRouter {

    private final List<String> locationSignalPrefixes;
    private final Set<Integer> locationSignalIds;

    /**
     * @param locationSignalPrefixes signal name prefixes that route to location_samples;
     *                               typically {@code ["Vehicle.CurrentLocation.",
     *                               "Vehicle.Fleet.Geofence.Center."]} from fwe_lake.yaml.
     * @param locationSignalIds      signal IDs (from the proto decoder) that route to
     *                               location_samples regardless of the resolved signal name.
     *                               An empty Set is allowed (disables ID-based routing);
     *                               {@code null} is rejected.
     * @throws IllegalArgumentException if {@code locationSignalIds} is null, or if any
     *                                  prefix is null, empty, or blank.
     */
    public SampleRouter(List<String> locationSignalPrefixes, Set<Integer> locationSignalIds) {
        if (locationSignalIds == null) {
            throw new IllegalArgumentException(
                    "locationSignalIds must not be null; use Set.of() for prefix-only routing");
        }
        for (String prefix : locationSignalPrefixes) {
            if (prefix == null || prefix.isBlank()) {
                throw new IllegalArgumentException(
                        "location signal prefix must not be null, empty, or blank; got: '"
                        + prefix + "'");
            }
        }
        this.locationSignalPrefixes = List.copyOf(locationSignalPrefixes);
        this.locationSignalIds      = Set.copyOf(locationSignalIds);
    }

    /**
     * Returns the target table for the given sample, before plausibility override.
     *
     * <p>ID check comes first (spec D8): a signal whose name was renamed in VSS
     * migration may no longer match any configured prefix, but its numeric ID is
     * stable across the rename.  An empty {@code locationSignalIds} skips the ID
     * check and falls through to the prefix check.
     *
     * <p>Plausibility failures are applied by the caller:
     * if {@link Plausibility#check} returns non-{@code PLAUSIBLE}, the caller
     * overrides the route to {@link SampleTable#SAMPLE_ERRORS}.
     */
    public SampleTable route(Sample sample) {
        // ── ID check first (spec D8: canonical post-migration) ─────────────────
        // Mutation M-EMPTY-IDS: emptying locationSignalIds makes this check a no-op.
        // test_location_signal_id_routes_to_location and
        // test_renamed_signal_routes_by_id_when_prefix_misses both FAIL when IDs are empty.
        if (sample.signalId > 0 && locationSignalIds.contains(sample.signalId)) {
            return SampleTable.LOCATION_SAMPLES;
        }
        // ── Prefix check (pre-migration names and any unlisted location signals) ─
        // Mutation M-R1: changing to contains(prefix) would miss prefixes
        // that don't appear in signal names by substring (e.g. "Longitude"
        // in a geofence center signal has no substring "Location").
        String name = sample.signalName;
        for (String prefix : locationSignalPrefixes) {
            if (name.startsWith(prefix)) {
                return SampleTable.LOCATION_SAMPLES;
            }
        }
        return SampleTable.SIGNAL_SAMPLES;
    }
}
