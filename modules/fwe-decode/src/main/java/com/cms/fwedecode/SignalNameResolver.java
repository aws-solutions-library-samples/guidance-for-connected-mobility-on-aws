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
     * @param decoderSyncId versioned or base sync ID, e.g. {@code "cms-fleet-v3@abc123"}
     * @return signal-ID → name map; never null
     */
    Map<Integer, String> resolve(String decoderSyncId);
}
