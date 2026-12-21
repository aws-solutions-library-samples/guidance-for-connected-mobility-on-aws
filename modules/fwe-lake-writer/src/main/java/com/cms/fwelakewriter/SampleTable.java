package com.cms.fwelakewriter;

/**
 * Which Iceberg table a sample is routed to.
 *
 * <p>spec: 2026-12-01-fwe-every-sample-stored T6.1
 */
public enum SampleTable {
    /** Numeric signals that are not location signals. */
    SIGNAL_SAMPLES,
    /** Signals whose name starts with a configured location prefix. */
    LOCATION_SAMPLES,
    /** Samples that fail plausibility checks (too old, too far ahead). */
    SAMPLE_ERRORS,
}
