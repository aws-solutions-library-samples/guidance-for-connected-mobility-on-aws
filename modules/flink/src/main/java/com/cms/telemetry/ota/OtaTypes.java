// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import java.io.IOException;
import java.lang.reflect.Type;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Collections;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Objects;
import java.util.TreeMap;
import java.util.TreeSet;

import org.apache.flink.api.common.ExecutionConfig;
import org.apache.flink.api.common.typeinfo.TypeInfoFactory;
import org.apache.flink.api.common.typeinfo.TypeInformation;
import org.apache.flink.api.common.typeutils.TypeSerializer;
import org.apache.flink.api.common.typeutils.TypeSerializerSchemaCompatibility;
import org.apache.flink.api.common.typeutils.TypeSerializerSnapshot;
import org.apache.flink.core.memory.DataInputDeserializer;
import org.apache.flink.core.memory.DataInputView;
import org.apache.flink.core.memory.DataOutputSerializer;
import org.apache.flink.core.memory.DataOutputView;

import com.meridian.ota.v1.OtaState;

/**
 * Hand-written Flink serializers for every OTA record and state class (R-C2: {@code disableGenericTypes()}, so no
 * Kryo). Each class has a {@link Codec} with a stable id and a format version; the version travels in the
 * serializer's {@link TypeSerializerSnapshot}, and a snapshot naming an unknown codec or version fails the restore
 * (it throws, it never guesses). Codecs write data only: behaviour objects (table writers, outputs, metric sinks,
 * clients) are re-attached by the owning function after a state read. Enums are written by number, unordered maps
 * and sets in key order, so a value always has one written form.
 *
 * <p>Classes annotated {@code @TypeInfo(OtaTypes.Factory.class)} get their {@link TypeInformation} from
 * {@link #CODECS}, so {@code TypeInformation.of(X.class)} (state descriptors, stream edges, Kafka produced types) is
 * a {@link CodecTypeInfo}.
 */
public final class OtaTypes {

    private OtaTypes() {
    }

    /** Max parallelism of every keyed OTA operator (R-C2): fixes the key-group count a savepoint is cut into. */
    public static final int KEYED_MAX_PARALLELISM = 256;

    /** Writes and reads one class's data. Implementations are stateless. */
    public interface Codec<T> extends java.io.Serializable {
        /** Stable id stored in snapshots; never reused for another shape. */
        String id();

        /** Format version written into snapshots. Bump on any change of {@link #write}. */
        int version();

        Class<T> type();

        void write(T value, DataOutputView out) throws IOException;

        T read(DataInputView in) throws IOException;
    }

    /** Every codec, by the class it serializes. */
    static final Map<Class<?>, Codec<?>> CODECS;
    /** Every codec, by id (snapshot restore). */
    static final Map<String, Codec<?>> BY_ID;

    static {
        List<Codec<?>> all = List.of(
                new OtaCodecs.CarEventCodec(), new OtaCodecs.ControlCodec(), new OtaCodecs.CampaignRowCodec(),
                new OtaCodecs.BroadcastCodec(), new OtaCodecs.CandidateCodec(), new OtaCodecs.PublishCodec(),
                new OtaCodecs.SignalCodec(), new OtaCodecs.VinInputCodec(), new OtaCodecs.WaveInputCodec(),
                new OtaCodecs.ControlOutCodec(), new OtaCodecs.VinStatusStageCodec(),
                new OtaCodecs.WaveAdmissionCodec(), new OtaCodecs.WaveStageCodec(), new OtaCodecs.StringSetCodec());
        Map<Class<?>, Codec<?>> byClass = new HashMap<>();
        Map<String, Codec<?>> byId = new HashMap<>();
        for (Codec<?> c : all) {
            if (byId.put(c.id(), c) != null) {
                throw new IllegalStateException("duplicate codec id " + c.id());
            }
            if (c.type() != HashSet.class) {
                byClass.put(c.type(), c);
            }
        }
        CODECS = Collections.unmodifiableMap(byClass);
        BY_ID = Collections.unmodifiableMap(byId);
    }

    /** The type info of an annotated class; throws for a class without a codec. */
    @SuppressWarnings("unchecked")
    public static <T> TypeInformation<T> of(Class<T> type) {
        Codec<T> c = (Codec<T>) CODECS.get(type);
        if (c == null) {
            throw new IllegalArgumentException("no OTA codec for " + type.getName());
        }
        return new CodecTypeInfo<>(c);
    }

    /** {@code HashSet<String>} state, written sorted. */
    public static TypeInformation<HashSet<String>> stringSet() {
        return new CodecTypeInfo<>(new OtaCodecs.StringSetCodec());
    }

    /** Factory used by {@code @TypeInfo} on the OTA classes. */
    public static final class Factory extends TypeInfoFactory<Object> {
        @Override
        @SuppressWarnings({"unchecked", "rawtypes"})
        public TypeInformation<Object> createTypeInfo(Type t, Map<String, TypeInformation<?>> genericParameters) {
            if (!(t instanceof Class)) {
                throw new IllegalArgumentException("no OTA codec for " + t);
            }
            return (TypeInformation) of((Class) t);
        }
    }

    // ------------------------------------------------------------------ type info

    /** Leaf type info backed by a {@link Codec}; never a {@code GenericTypeInfo}. */
    public static final class CodecTypeInfo<T> extends TypeInformation<T> {
        private static final long serialVersionUID = 1L;
        private final Codec<T> codec;

        CodecTypeInfo(Codec<T> codec) {
            this.codec = Objects.requireNonNull(codec);
        }

        @Override
        public boolean isBasicType() {
            return false;
        }

        @Override
        public boolean isTupleType() {
            return false;
        }

        @Override
        public int getArity() {
            return 1;
        }

        @Override
        public int getTotalFields() {
            return 1;
        }

        @Override
        public Class<T> getTypeClass() {
            return codec.type();
        }

        @Override
        public boolean isKeyType() {
            return false;
        }

        @Override
        public TypeSerializer<T> createSerializer(ExecutionConfig config) {
            return new CodecSerializer<>(codec);
        }

        @Override
        public String toString() {
            return "OtaCodec(" + codec.id() + " v" + codec.version() + ")";
        }

        @Override
        public boolean equals(Object obj) {
            return obj instanceof CodecTypeInfo && ((CodecTypeInfo<?>) obj).codec.id().equals(codec.id());
        }

        @Override
        public int hashCode() {
            return codec.id().hashCode();
        }

        @Override
        public boolean canEqual(Object obj) {
            return obj instanceof CodecTypeInfo;
        }
    }

    // ----------------------------------------------------------------- serializer

    /** {@link TypeSerializer} over a {@link Codec}; copies by writing and reading back. */
    public static final class CodecSerializer<T> extends TypeSerializer<T> {
        private static final long serialVersionUID = 1L;
        private final Codec<T> codec;

        CodecSerializer(Codec<T> codec) {
            this.codec = Objects.requireNonNull(codec);
        }

        Codec<T> codec() {
            return codec;
        }

        @Override
        public boolean isImmutableType() {
            return false;
        }

        @Override
        public TypeSerializer<T> duplicate() {
            return this; // stateless
        }

        @Override
        public T createInstance() {
            return null;
        }

        @Override
        public T copy(T from) {
            if (from == null) {
                return null;
            }
            try {
                DataOutputSerializer out = new DataOutputSerializer(256);
                codec.write(from, out);
                return codec.read(new DataInputDeserializer(out.getSharedBuffer(), 0, out.length()));
            } catch (IOException e) {
                throw new IllegalStateException("copy of " + codec.id() + " failed", e);
            }
        }

        @Override
        public T copy(T from, T reuse) {
            return copy(from);
        }

        @Override
        public int getLength() {
            return -1;
        }

        @Override
        public void serialize(T record, DataOutputView target) throws IOException {
            codec.write(Objects.requireNonNull(record, "null record"), target);
        }

        @Override
        public T deserialize(DataInputView source) throws IOException {
            return codec.read(source);
        }

        @Override
        public T deserialize(T reuse, DataInputView source) throws IOException {
            return codec.read(source);
        }

        @Override
        public void copy(DataInputView source, DataOutputView target) throws IOException {
            codec.write(codec.read(source), target);
        }

        @Override
        public boolean equals(Object obj) {
            return obj instanceof CodecSerializer && ((CodecSerializer<?>) obj).codec.id().equals(codec.id());
        }

        @Override
        public int hashCode() {
            return codec.id().hashCode();
        }

        @Override
        public TypeSerializerSnapshot<T> snapshotConfiguration() {
            return new CodecSnapshot<>(codec.id(), codec.version());
        }
    }

    /**
     * Snapshot carrying the codec id and its format version. Restoring a snapshot whose id is unknown, or whose
     * version is not the codec's current one, throws: there is no migration until a version 2 exists.
     */
    public static final class CodecSnapshot<T> implements TypeSerializerSnapshot<T> {
        private static final int SNAPSHOT_VERSION = 1;
        private String id;
        private int formatVersion;

        /** For reflective instantiation on restore. */
        public CodecSnapshot() {
        }

        CodecSnapshot(String id, int formatVersion) {
            this.id = id;
            this.formatVersion = formatVersion;
        }

        String id() {
            return id;
        }

        int formatVersion() {
            return formatVersion;
        }

        @Override
        public int getCurrentVersion() {
            return SNAPSHOT_VERSION;
        }

        @Override
        public void writeSnapshot(DataOutputView out) throws IOException {
            out.writeUTF(id);
            out.writeInt(formatVersion);
        }

        @Override
        public void readSnapshot(int readVersion, DataInputView in, ClassLoader userCodeClassLoader)
                throws IOException {
            if (readVersion != SNAPSHOT_VERSION) {
                throw new IOException("unknown OTA codec snapshot version " + readVersion);
            }
            id = in.readUTF();
            formatVersion = in.readInt();
            codecFor(id, formatVersion);
        }

        @Override
        public TypeSerializer<T> restoreSerializer() {
            try {
                return new CodecSerializer<>(codecFor(id, formatVersion));
            } catch (IOException e) {
                throw new IllegalStateException(e.getMessage(), e);
            }
        }

        @Override
        public TypeSerializerSchemaCompatibility<T> resolveSchemaCompatibility(TypeSerializer<T> newSerializer) {
            if (newSerializer instanceof CodecSerializer) {
                Codec<?> c = ((CodecSerializer<?>) newSerializer).codec();
                if (c.id().equals(id) && c.version() == formatVersion) {
                    return TypeSerializerSchemaCompatibility.compatibleAsIs();
                }
            }
            return TypeSerializerSchemaCompatibility.incompatible();
        }

        @SuppressWarnings("unchecked")
        private static <T> Codec<T> codecFor(String id, int formatVersion) throws IOException {
            Codec<?> c = BY_ID.get(id);
            if (c == null) {
                throw new IOException("unknown OTA codec " + id);
            }
            if (c.version() != formatVersion) {
                throw new IOException("unknown format version " + formatVersion + " of OTA codec " + id
                        + " (this build reads " + c.version() + ")");
            }
            return (Codec<T>) c;
        }
    }

    // -------------------------------------------------------------------- helpers

    static void str(DataOutputView out, String s) throws IOException {
        if (s == null) {
            out.writeInt(-1);
            return;
        }
        byte[] b = s.getBytes(StandardCharsets.UTF_8);
        out.writeInt(b.length);
        out.write(b);
    }

    static String readStr(DataInputView in) throws IOException {
        int n = in.readInt();
        if (n < 0) {
            if (n != -1) {
                throw new IOException("bad string length " + n);
            }
            return null;
        }
        byte[] b = new byte[n];
        in.readFully(b);
        return new String(b, StandardCharsets.UTF_8);
    }

    static void bytes(DataOutputView out, byte[] b) throws IOException {
        if (b == null) {
            out.writeInt(-1);
            return;
        }
        out.writeInt(b.length);
        out.write(b);
    }

    static byte[] readBytes(DataInputView in) throws IOException {
        int n = in.readInt();
        if (n < 0) {
            if (n != -1) {
                throw new IOException("bad byte length " + n);
            }
            return null;
        }
        byte[] b = new byte[n];
        in.readFully(b);
        return b;
    }

    static int size(DataInputView in) throws IOException {
        int n = in.readInt();
        if (n < 0) {
            throw new IOException("bad size " + n);
        }
        return n;
    }

    /** Writes {@code s} by proto number; -1 for null. */
    static void state(DataOutputView out, OtaState s) throws IOException {
        if (s == null) {
            out.writeInt(-1);
            return;
        }
        if (s == OtaState.UNRECOGNIZED) {
            throw new IOException("OtaState UNRECOGNIZED has no number");
        }
        out.writeInt(s.getNumber());
    }

    static OtaState readState(DataInputView in) throws IOException {
        int n = in.readInt();
        if (n == -1) {
            return null;
        }
        OtaState s = OtaState.forNumber(n);
        if (s == null) {
            throw new IOException("unknown OtaState number " + n);
        }
        return s;
    }

    static void strList(DataOutputView out, List<String> l) throws IOException {
        if (l == null) {
            out.writeInt(-1);
            return;
        }
        out.writeInt(l.size());
        for (String s : l) {
            str(out, s);
        }
    }

    static ArrayList<String> readStrList(DataInputView in) throws IOException {
        int n = in.readInt();
        if (n == -1) {
            return null;
        }
        if (n < 0) {
            throw new IOException("bad size " + n);
        }
        ArrayList<String> l = new ArrayList<>(n);
        for (int i = 0; i < n; i++) {
            l.add(readStr(in));
        }
        return l;
    }

    /** String-keyed string map in key order; -1 for null. */
    static void strMap(DataOutputView out, Map<String, String> m) throws IOException {
        if (m == null) {
            out.writeInt(-1);
            return;
        }
        out.writeInt(m.size());
        for (Map.Entry<String, String> e : new TreeMap<>(m).entrySet()) {
            str(out, e.getKey());
            str(out, e.getValue());
        }
    }

    static HashMap<String, String> readStrMap(DataInputView in) throws IOException {
        int n = in.readInt();
        if (n == -1) {
            return null;
        }
        if (n < 0) {
            throw new IOException("bad size " + n);
        }
        HashMap<String, String> m = new HashMap<>();
        for (int i = 0; i < n; i++) {
            m.put(readStr(in), readStr(in));
        }
        return m;
    }

    /** String-keyed long map in key order (non-null). */
    static void strLongMap(DataOutputView out, Map<String, Long> m) throws IOException {
        out.writeInt(m.size());
        for (Map.Entry<String, Long> e : new TreeMap<>(m).entrySet()) {
            str(out, e.getKey());
            out.writeLong(e.getValue());
        }
    }

    static void readStrLongMap(DataInputView in, Map<String, Long> into) throws IOException {
        int n = size(in);
        for (int i = 0; i < n; i++) {
            into.put(readStr(in), in.readLong());
        }
    }

    /** String set in key order (non-null). */
    static void sortedStrSet(DataOutputView out, java.util.Set<String> s) throws IOException {
        out.writeInt(s.size());
        for (String v : new TreeSet<>(s)) {
            str(out, v);
        }
    }

    /** String set in its own iteration order (insertion-ordered sets), non-null. */
    static void orderedStrSet(DataOutputView out, java.util.Set<String> s) throws IOException {
        out.writeInt(s.size());
        for (String v : s) {
            str(out, v);
        }
    }

    static void readStrSet(DataInputView in, java.util.Set<String> into) throws IOException {
        int n = size(in);
        for (int i = 0; i < n; i++) {
            into.add(readStr(in));
        }
    }
}
