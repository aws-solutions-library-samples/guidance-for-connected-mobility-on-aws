package com.cms.fwedecode;

import java.util.Collections;
import java.util.List;

/**
 * Immutable snapshot of active DTC codes from a {@code DtcData} proto field.
 *
 * <p>{@code snapshotTimeMs} is the absolute timestamp of the DTC snapshot:
 * {@code VehicleData.collection_event_time_ms_epoch + DtcData.relative_time_ms}.
 * {@code relative_time_ms} is a sint64 and may be negative (pre-trigger).
 *
 * <p>{@code codes} is an unmodifiable list in proto wire order; codes are stored
 * exactly as sent — no case change, no trimming, duplicates kept.
 *
 * <p>spec: 2026-12-02-fwe-edge-interfaces T5.1
 */
public final class ActiveDtcs {

    /** Absolute timestamp of the DTC snapshot in ms since Unix epoch. */
    public final long snapshotTimeMs;

    /**
     * Active DTC code strings exactly as received from FWE.
     * Order, case, and duplicates are preserved.  Unmodifiable; never null.
     * An empty list means FWE sent a {@code DtcData} with zero codes —
     * which is distinct from an absent {@code dtc_data} field (null
     * {@link DecodedUpload#activeDtcs}).
     */
    public final List<String> codes;

    /**
     * @param snapshotTimeMs absolute snapshot time in ms since epoch
     * @param codes          list to wrap; must not be null; a defensive copy is NOT made —
     *                       callers must pass a list they will not mutate
     */
    public ActiveDtcs(long snapshotTimeMs, List<String> codes) {
        this.snapshotTimeMs = snapshotTimeMs;
        this.codes = Collections.unmodifiableList(codes);
    }
}
