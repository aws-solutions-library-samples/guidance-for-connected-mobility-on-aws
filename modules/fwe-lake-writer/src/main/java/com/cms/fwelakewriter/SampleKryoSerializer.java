package com.cms.fwelakewriter;

import com.cms.fwedecode.Sample;
import com.esotericsoftware.kryo.Kryo;
import com.esotericsoftware.kryo.Serializer;
import com.esotericsoftware.kryo.io.Input;
import com.esotericsoftware.kryo.io.Output;

/**
 * Custom Kryo serializer for {@link Sample}.
 *
 * <p>Like {@link DecodedUploadKryoSerializer}, this handles {@link Sample}'s
 * {@code final} fields and two-constructor design (double vs string value) manually,
 * bypassing Kryo's reflection-based FieldSerializer.
 *
 * <p>spec: 2026-12-01-fwe-every-sample-stored T7.1c
 */
public final class SampleKryoSerializer extends Serializer<Sample> {

    private static final byte DOUBLE_SAMPLE = 0;
    private static final byte STRING_SAMPLE = 1;

    public SampleKryoSerializer() {
        super(false /* acceptsNull */, true /* immutable */);
    }

    @Override
    public void write(Kryo kryo, Output output, Sample s) {
        writeSample(output, s);
    }

    @Override
    public Sample read(Kryo kryo, Input input, Class<Sample> type) {
        return readSample(input);
    }

    // Package-private static helpers used by DecodedUploadKryoSerializer

    static void writeSample(Output output, Sample s) {
        output.writeString(s.vehicleId);
        output.writeString(s.signalName);
        output.writeInt(s.signalId);
        output.writeLong(s.sampleTimeMs);
        output.writeByte(s.isString() ? STRING_SAMPLE : DOUBLE_SAMPLE);
        if (s.isString()) {
            output.writeString(s.stringValue);
        } else {
            output.writeDouble(s.doubleValue);
        }
        output.writeString(s.decoderSyncId);
        output.writeString(s.campaignSyncId);
        output.writeBoolean(s.complexType);
    }

    static Sample readSample(Input input) {
        String vehicleId    = input.readString();
        String signalName   = input.readString();
        int    signalId     = input.readInt();
        long   sampleTimeMs = input.readLong();
        byte   kind         = input.readByte();
        String decoderSyncId;
        String campaignSyncId;
        boolean complexType;
        if (kind == STRING_SAMPLE) {
            String stringValue  = input.readString();
            decoderSyncId  = input.readString();
            campaignSyncId = input.readString();
            complexType    = input.readBoolean();
            return new Sample(vehicleId, signalName, signalId, sampleTimeMs, stringValue,
                    decoderSyncId, campaignSyncId, complexType);
        } else {
            double doubleValue = input.readDouble();
            decoderSyncId  = input.readString();
            campaignSyncId = input.readString();
            complexType    = input.readBoolean();
            return new Sample(vehicleId, signalName, signalId, sampleTimeMs, doubleValue,
                    decoderSyncId, campaignSyncId, complexType);
        }
    }
}
