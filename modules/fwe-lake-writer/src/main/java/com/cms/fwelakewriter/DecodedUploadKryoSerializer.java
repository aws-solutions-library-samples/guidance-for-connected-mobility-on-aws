package com.cms.fwelakewriter;

import com.cms.fwedecode.ActiveDtcs;
import com.cms.fwedecode.DecodedUpload;
import com.cms.fwedecode.Sample;
import com.esotericsoftware.kryo.Kryo;
import com.esotericsoftware.kryo.Serializer;
import com.esotericsoftware.kryo.io.Input;
import com.esotericsoftware.kryo.io.Output;

import java.util.ArrayList;
import java.util.List;

/**
 * Custom Kryo serializer for {@link DecodedUpload}.
 *
 * <p>{@link DecodedUpload} has {@code final} fields and no default constructor, so Kryo's
 * default {@link com.esotericsoftware.kryo.serializers.FieldSerializer} cannot reconstruct
 * it correctly via reflection (the final-field + no-arg-constructor combination causes
 * {@link java.lang.UnsupportedOperationException} when Kryo tries to populate a
 * {@link java.util.Collections.UnmodifiableList} returned by earlier versions of the class).
 *
 * <p>This serializer manually reads/writes each field directly, reconstructing the object
 * via its canonical constructor. It is registered in
 * {@link FweSampleLakeWriter#buildPipeline} so Flink's execution framework uses it for
 * cross-operator network transfer (the {@code keyBy(vin)} shuffle).
 *
 * <p>spec: 2026-12-01-fwe-every-sample-stored T7.1c
 * <p>T5.2: activeDtcs field added; null-safe serialization (boolean flag + payload).
 */
public final class DecodedUploadKryoSerializer extends Serializer<DecodedUpload> {

    public DecodedUploadKryoSerializer() {
        super(false /* acceptsNull */, true /* immutable */);
    }

    @Override
    public void write(Kryo kryo, Output output, DecodedUpload u) {
        output.writeString(u.vehicleId);
        output.writeString(u.vin);
        output.writeLong(u.receivedTimeMs);
        output.writeLong(u.collectionEventTimeMs);
        output.writeLong(u.collectionEventId);
        output.writeString(u.decoderSyncId);
        output.writeString(u.campaignSyncId);
        output.writeString(u.contentSha256);
        output.writeString(u.failureReason);
        // Write samples list as plain ArrayList
        List<Sample> samples = u.samples;
        output.writeInt(samples.size(), true);
        for (Sample s : samples) {
            SampleKryoSerializer.writeSample(output, s);
        }
        // activeDtcs: null flag then payload (T5.2)
        if (u.activeDtcs == null) {
            output.writeBoolean(false);
        } else {
            output.writeBoolean(true);
            output.writeLong(u.activeDtcs.snapshotTimeMs);
            List<String> codes = u.activeDtcs.codes;
            output.writeInt(codes.size(), true);
            for (String code : codes) {
                output.writeString(code);
            }
        }
    }

    @Override
    public DecodedUpload read(Kryo kryo, Input input, Class<DecodedUpload> type) {
        String vehicleId            = input.readString();
        String vin                  = input.readString();
        long   receivedTimeMs       = input.readLong();
        long   collectionEventTimeMs = input.readLong();
        long   collectionEventId    = input.readLong();
        String decoderSyncId        = input.readString();
        String campaignSyncId       = input.readString();
        String contentSha256        = input.readString();
        String failureReason        = input.readString();
        int    size                 = input.readInt(true);
        List<Sample> samples = new ArrayList<>(size);
        for (int i = 0; i < size; i++) {
            samples.add(SampleKryoSerializer.readSample(input));
        }
        // activeDtcs: null flag then payload (T5.2)
        ActiveDtcs activeDtcs = null;
        boolean hasDtcs = input.readBoolean();
        if (hasDtcs) {
            long snapshotTimeMs = input.readLong();
            int  codesSize      = input.readInt(true);
            List<String> codes  = new ArrayList<>(codesSize);
            for (int i = 0; i < codesSize; i++) {
                codes.add(input.readString());
            }
            activeDtcs = new ActiveDtcs(snapshotTimeMs, codes);
        }
        return new DecodedUpload(vehicleId, vin, receivedTimeMs, collectionEventTimeMs,
                collectionEventId, decoderSyncId, campaignSyncId, contentSha256,
                failureReason, samples, activeDtcs);
    }
}
