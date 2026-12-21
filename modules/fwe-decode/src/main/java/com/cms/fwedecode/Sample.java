package com.cms.fwedecode;

/**
 * One decoded signal sample from a FleetWise Edge upload.
 *
 * <p>spec: 2026-12-01-fwe-every-sample-stored T4.1 / F7.1a
 *
 * <p>{@code sampleTimeMs} = {@code VehicleData.collection_event_time_ms_epoch}
 * + {@code CapturedSignal.relative_time_ms}. {@code relative_time_ms} is a
 * signed 64-bit integer (sint64 in the proto) and may be negative (sample
 * collected before the trigger event).
 *
 * <p>Exactly one of {@code doubleValue} / {@code stringValue} is non-null,
 * matching the proto {@code oneof SignalValue} field.
 *
 * <p>When {@code complexType} is {@code true}, the signal was encoded in the
 * proto using {@code primitive_type_in_signal} (field 10) rather than the
 * legacy {@code signal_id} (field 2).  The lake-writer counts these samples
 * but does not write them to {@code signal_samples} (review W2 fix).
 */
public final class Sample {

    /** Resolved vehicle ID (from DDB vin-index) or VIN when no vehicle row exists. */
    public final String vehicleId;

    /** Resolved signal name (from DDB decoder-manifest table) or {@code "signal_<id>"}. */
    public final String signalName;

    /** Absolute timestamp in ms since Unix epoch when the signal was captured on the bus. */
    public final long sampleTimeMs;

    /** Physical double value; {@code null} when this sample carries a string value. */
    public final Double doubleValue;

    /** UTF-8 string value; {@code null} when this sample carries a double value. */
    public final String stringValue;

    /** Decoder sync ID as it appears in the upload (may be versioned, e.g. {@code name@abc123}). */
    public final String decoderSyncId;

    /**
     * Campaign sync ID exactly as transmitted in the proto (full {@code name@h} form);
     * {@code null} if absent.  {@code FWTelemetryProcessor} strips the tag, not the decoder.
     */
    public final String campaignSyncId;

    /** Integer signal ID from the proto (before name resolution). */
    public final int signalId;

    /**
     * {@code true} when the signal was encoded via {@code primitive_type_in_signal}
     * (a complex-type path, proto field 10) rather than the legacy {@code signal_id}
     * (field 2).  The lake-writer counts but does not write complex-typed samples.
     */
    public final boolean complexType;

    /** Creates a double-valued sample. */
    public Sample(
            String vehicleId,
            String signalName,
            int signalId,
            long sampleTimeMs,
            double doubleValue,
            String decoderSyncId,
            String campaignSyncId,
            boolean complexType) {
        this.vehicleId = vehicleId;
        this.signalName = signalName;
        this.signalId = signalId;
        this.sampleTimeMs = sampleTimeMs;
        this.doubleValue = doubleValue;
        this.stringValue = null;
        this.decoderSyncId = decoderSyncId;
        this.campaignSyncId = campaignSyncId;
        this.complexType = complexType;
    }

    /** Creates a string-valued sample. */
    public Sample(
            String vehicleId,
            String signalName,
            int signalId,
            long sampleTimeMs,
            String stringValue,
            String decoderSyncId,
            String campaignSyncId,
            boolean complexType) {
        this.vehicleId = vehicleId;
        this.signalName = signalName;
        this.signalId = signalId;
        this.sampleTimeMs = sampleTimeMs;
        this.doubleValue = null;
        this.stringValue = stringValue;
        this.decoderSyncId = decoderSyncId;
        this.campaignSyncId = campaignSyncId;
        this.complexType = complexType;
    }

    /** Returns {@code true} if this sample carries a string value. */
    public boolean isString() { return stringValue != null; }

    @Override
    public String toString() {
        return "Sample{vehicleId=" + vehicleId
                + ", signalName=" + signalName
                + ", sampleTimeMs=" + sampleTimeMs
                + ", complexType=" + complexType
                + ", value=" + (isString() ? "\"" + stringValue + "\"" : doubleValue)
                + "}";
    }
}
