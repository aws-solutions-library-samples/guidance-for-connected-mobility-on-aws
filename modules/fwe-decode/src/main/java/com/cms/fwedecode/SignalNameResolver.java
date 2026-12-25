package com.cms.fwedecode;

import java.util.Map;

/**
 * Resolves signal IDs to fully-qualified signal names for a given decoder sync ID.
 *
 * <p>The flink module's {@code FWTelemetryProcessor} carries the DDB-backed
 * implementation; T5.1 migrates it here as {@link DdbSignalNameResolver}.
 * Tests inject {@link NoopSignalNameResolver}.
 *
 * <p>spec: 2026-12-01-fwe-every-sample-stored T4.1
 */
public interface SignalNameResolver {

    /**
     * Returns a map from integer signal ID to fully-qualified signal name for the
     * given decoder sync ID.
     *
     * <p>Returns an empty map when names are unavailable (rate-limited DDB retry,
     * unknown sync ID, etc.). Callers fall back to {@code "signal_<id>"}.
     *
     * @param decoderSyncId versioned or base sync ID, e.g. {@code "meridian-azimuth-v1@abc123"}
     * @return signal-ID → name map; never null
     */
    Map<Integer, String> resolve(String decoderSyncId);

    /** The units a snapshot's samples decode in (spec 2026-12-07-vss-6-1-signal-alignment D11). */
    enum VssUnits {
        /** Pre-switch units: readers convert the {@code conversions-6.1.json} IDs. */
        OLD,
        /** Already VSS 6.1 units (the MANIFEST item carries {@code vssUnits = "6.1"}): readers keep the values. */
        NEW,
        /**
         * Not known (failed or empty load, base-name fallback, no MANIFEST item read). Readers must not guess: they
         * drop the samples a conversion would change and keep the rest ({@link VssUnitConversions#toVssUnits}).
         */
        UNKNOWN
    }

    /**
     * The units samples decoded with this sync ID's snapshot are in (spec 2026-12-07-vss-6-1-signal-alignment D11).
     * Readers convert the {@code conversions-6.1.json} IDs of an {@link VssUnits#OLD} snapshot and drop them for an
     * {@link VssUnits#UNKNOWN} one ({@link VssUnitConversions}).
     *
     * <p>Default {@link VssUnits#OLD}: a resolver with no marker source (tests' {@link NoopSignalNameResolver})
     * treats every snapshot as old, the pinned rule for a missing marker. A wrapping resolver must delegate.
     */
    default VssUnits vssUnits(String decoderSyncId) {
        return VssUnits.OLD;
    }
}
