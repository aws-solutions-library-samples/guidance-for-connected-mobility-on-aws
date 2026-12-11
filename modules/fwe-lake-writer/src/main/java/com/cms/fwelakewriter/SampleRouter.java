package com.cms.fwelakewriter;

import com.cms.fwedecode.Sample;

import java.util.List;

/**
 * Routes a {@link Sample} to its target Iceberg table.
 *
 * <p>Routing rules (spec D3 / D4 / decisions.md):
 * <ol>
 *   <li>If {@code signalName} starts with any of the configured
 *       {@code locationSignalPrefixes} → {@link SampleTable#LOCATION_SAMPLES}.</li>
 *   <li>Otherwise → {@link SampleTable#SIGNAL_SAMPLES}.</li>
 * </ol>
 *
 * <p>The plausibility check (age / ahead window) is a separate concern handled
 * by {@link Plausibility}; implausible samples are overridden to
 * {@link SampleTable#SAMPLE_ERRORS} by the caller.
 *
 * <p>{@code Vehicle.MultiRisingEdgeTrigger} and other string-valued signals land
 * in {@link SampleTable#SIGNAL_SAMPLES} as {@code value_string} (they are not
 * location prefixes).  spec decisions.md steering steer-47a02ae1 item (3).
 *
 * <p>spec: 2026-12-01-fwe-every-sample-stored T6.1
 *
 * <p>Mutation log (testing.md § "Mutation testing at the green boundary"):
 * <pre>
 * M-R1 (substring "Location" instead of prefix check):
 *   Change: startsWith(prefix) → signalName.contains("Location")
 *   → test_geofence_center_longitude_routes_to_location FAIL ✓ caught
 *     ("Vehicle.Fleet.Geofence.Center.Longitude" does not contain "Location";
 *      with substring check it would route to SIGNAL_SAMPLES instead of
 *      LOCATION_SAMPLES.)
 * </pre>
 */
public final class SampleRouter {

    private final List<String> locationSignalPrefixes;

    /**
     * @param locationSignalPrefixes signal name prefixes that route to location_samples;
     *                               typically {@code ["Vehicle.CurrentLocation.",
     *                               "Vehicle.Fleet.Geofence.Center."]} from fwe_lake.yaml.
     * @throws IllegalArgumentException if any prefix is null, empty, or blank (an empty prefix
     *                                  would match every signal name and route everything to
     *                                  location_samples, which is a misconfiguration)
     */
    public SampleRouter(List<String> locationSignalPrefixes) {
        for (String prefix : locationSignalPrefixes) {
            if (prefix == null || prefix.isBlank()) {
                throw new IllegalArgumentException(
                        "location signal prefix must not be null, empty, or blank; got: '"
                        + prefix + "'");
            }
        }
        this.locationSignalPrefixes = List.copyOf(locationSignalPrefixes);
    }

    /**
     * Returns the target table for the given sample, before plausibility override.
     *
     * <p>Plausibility failures are applied by the caller:
     * if {@link Plausibility#check} returns non-{@code PLAUSIBLE}, the caller
     * overrides the route to {@link SampleTable#SAMPLE_ERRORS}.
     */
    public SampleTable route(Sample sample) {
        String name = sample.signalName;
        for (String prefix : locationSignalPrefixes) {
            // Mutation M-R1: changing to contains(prefix) would miss prefixes
            // that don't appear in signal names by substring (e.g. "Longitude"
            // in a geofence center signal has no substring "Location").
            if (name.startsWith(prefix)) {
                return SampleTable.LOCATION_SAMPLES;
            }
        }
        return SampleTable.SIGNAL_SAMPLES;
    }
}
