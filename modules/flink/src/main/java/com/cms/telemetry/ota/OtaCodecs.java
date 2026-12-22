// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import static com.cms.telemetry.ota.OtaTypes.bytes;
import static com.cms.telemetry.ota.OtaTypes.orderedStrSet;
import static com.cms.telemetry.ota.OtaTypes.readBytes;
import static com.cms.telemetry.ota.OtaTypes.readState;
import static com.cms.telemetry.ota.OtaTypes.readStr;
import static com.cms.telemetry.ota.OtaTypes.readStrList;
import static com.cms.telemetry.ota.OtaTypes.readStrLongMap;
import static com.cms.telemetry.ota.OtaTypes.readStrMap;
import static com.cms.telemetry.ota.OtaTypes.readStrSet;
import static com.cms.telemetry.ota.OtaTypes.size;
import static com.cms.telemetry.ota.OtaTypes.sortedStrSet;
import static com.cms.telemetry.ota.OtaTypes.state;
import static com.cms.telemetry.ota.OtaTypes.str;
import static com.cms.telemetry.ota.OtaTypes.strList;
import static com.cms.telemetry.ota.OtaTypes.strLongMap;
import static com.cms.telemetry.ota.OtaTypes.strMap;

import java.io.IOException;
import java.math.BigDecimal;
import java.util.ArrayList;
import java.util.Collections;
import java.util.HashMap;
import java.util.HashSet;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.TreeMap;

import org.apache.flink.core.memory.DataInputView;
import org.apache.flink.core.memory.DataOutputView;

import com.cms.telemetry.ota.OtaStatusProcessor.Effective;
import com.cms.telemetry.ota.OtaStatusProcessor.Thresholds;
import com.cms.telemetry.ota.OtaStatusProcessor.VinStatusStage;
import com.cms.telemetry.ota.OtaStatusProcessor.WaveHalted;
import com.cms.telemetry.ota.OtaStatusProcessor.WaveStage;
import com.cms.telemetry.ota.OtaStatusRecords.ControlOut;
import com.cms.telemetry.ota.OtaStatusRecords.StatusEvent;
import com.cms.telemetry.ota.OtaStatusRecords.TargetResult;
import com.cms.telemetry.ota.OtaStatusRecords.VinInput;
import com.cms.telemetry.ota.OtaStatusRecords.WaveInput;
import com.cms.telemetry.ota.OtaSyncProcessor.Signal;
import com.cms.telemetry.ota.OtaSyncRecords.Broadcast;
import com.cms.telemetry.ota.OtaSyncRecords.CampaignRow;
import com.cms.telemetry.ota.OtaSyncRecords.Candidate;
import com.cms.telemetry.ota.OtaSyncRecords.CarEvent;
import com.cms.telemetry.ota.OtaSyncRecords.Control;
import com.google.protobuf.InvalidProtocolBufferException;
import com.meridian.ota.v1.InstallRules;
import com.meridian.ota.v1.OtaState;

/**
 * The {@link OtaTypes.Codec} of every OTA record and state class, format version 1. The field order below is the
 * written form: changing it, or what a field means, needs a new version (and a reader for the old one).
 */
final class OtaCodecs {

    private OtaCodecs() {
    }

    private abstract static class Base<T> implements OtaTypes.Codec<T> {
        private static final long serialVersionUID = 1L;
        private final String id;
        private final Class<T> type;

        Base(String id, Class<T> type) {
            this.id = id;
            this.type = type;
        }

        @Override
        public final String id() {
            return id;
        }

        @Override
        public int version() {
            return 1;
        }

        @Override
        public final Class<T> type() {
            return type;
        }
    }

    // ------------------------------------------------------------------ sync app

    static final class CarEventCodec extends Base<CarEvent> {
        private static final long serialVersionUID = 1L;

        CarEventCodec() {
            super("ota.CarEvent", CarEvent.class);
        }

        @Override
        public void write(CarEvent v, DataOutputView out) throws IOException {
            str(out, v.vin);
            strMap(out, v.installed);
            out.writeLong(v.checkinMs);
        }

        @Override
        public CarEvent read(DataInputView in) throws IOException {
            String vin = readStr(in);
            HashMap<String, String> installed = readStrMap(in);
            long checkinMs = in.readLong();
            return new CarEvent(vin, installed == null ? null : Collections.unmodifiableMap(installed), checkinMs);
        }
    }

    static final class ControlCodec extends Base<Control> {
        private static final long serialVersionUID = 1L;

        ControlCodec() {
            super("ota.Control", Control.class);
        }

        @Override
        public void write(Control v, DataOutputView out) throws IOException {
            str(out, v.type);
            str(out, v.campaignId);
            out.writeInt(v.wave);
            out.writeLong(v.issuedAtMs);
            out.writeLong(v.decidedAtMs);
            out.writeLong(v.holdIssuedAtMs);
            str(out, v.signedAuthorization);
            strList(out, v.holdVins);
        }

        @Override
        public Control read(DataInputView in) throws IOException {
            return new Control(readStr(in), readStr(in), in.readInt(), in.readLong(), in.readLong(), in.readLong(),
                    readStr(in), readStrList(in));
        }
    }

    static final class CampaignRowCodec extends Base<CampaignRow> {
        private static final long serialVersionUID = 1L;

        CampaignRowCodec() {
            super("ota.CampaignRow", CampaignRow.class);
        }

        @Override
        public void write(CampaignRow v, DataOutputView out) throws IOException {
            str(out, v.campaignId);
            OtaOfferBuilder.CampaignContent c = v.content;
            out.writeBoolean(c != null);
            if (c != null) {
                str(out, c.campaignId);
                str(out, c.bundleId);
                str(out, c.bundleVersion);
                str(out, c.manifestUrlHost);
                str(out, c.manifestKey);
                bytes(out, c.manifestSha256());
                bytes(out, c.rules == null ? null : c.rules.toByteArray());
            }
            strMap(out, v.fromVersions);
            out.writeInt(v.waveSizes.size());
            for (Map.Entry<Integer, Integer> e : new TreeMap<>(v.waveSizes).entrySet()) {
                out.writeInt(e.getKey());
                out.writeInt(e.getValue());
            }
            out.writeInt(v.waveVins.size());
            for (Map.Entry<Integer, List<String>> e : new TreeMap<>(v.waveVins).entrySet()) {
                out.writeInt(e.getKey());
                strList(out, e.getValue());
            }
            out.writeBoolean(v.includeLateJoiners);
            out.writeDouble(v.ratePerSecond);
            out.writeLong(v.signalFreshnessMs);
            out.writeBoolean(v.hasInstallWindow);
            str(out, v.status);
        }

        @Override
        public CampaignRow read(DataInputView in) throws IOException {
            String cid = readStr(in);
            OtaOfferBuilder.CampaignContent content = null;
            if (in.readBoolean()) {
                String ccid = readStr(in);
                String bundleId = readStr(in);
                String bundleVersion = readStr(in);
                String host = readStr(in);
                String key = readStr(in);
                byte[] sha = readBytes(in);
                byte[] rules = readBytes(in);
                try {
                    content = new OtaOfferBuilder.CampaignContent(ccid, bundleId, bundleVersion, host, key, sha,
                            rules == null ? null : InstallRules.parseFrom(rules));
                } catch (InvalidProtocolBufferException | IllegalArgumentException e) {
                    throw new IOException("campaign content does not read back", e);
                }
            }
            HashMap<String, String> from = readStrMap(in);
            int n = size(in);
            Map<Integer, Integer> sizes = new HashMap<>();
            for (int i = 0; i < n; i++) {
                sizes.put(in.readInt(), in.readInt());
            }
            n = size(in);
            Map<Integer, List<String>> vins = new HashMap<>();
            for (int i = 0; i < n; i++) {
                int wave = in.readInt();
                ArrayList<String> l = readStrList(in);
                vins.put(wave, l == null ? null : Collections.unmodifiableList(l));
            }
            return new CampaignRow(cid, content, from == null ? null : Collections.unmodifiableMap(from),
                    Collections.unmodifiableMap(sizes), Collections.unmodifiableMap(vins), in.readBoolean(),
                    in.readDouble(), in.readLong(), in.readBoolean(), readStr(in));
        }
    }

    static final class BroadcastCodec extends Base<Broadcast> {
        private static final long serialVersionUID = 1L;
        private static final ControlCodec CONTROL = new ControlCodec();
        private static final CampaignRowCodec ROW = new CampaignRowCodec();

        BroadcastCodec() {
            super("ota.Broadcast", Broadcast.class);
        }

        @Override
        public void write(Broadcast v, DataOutputView out) throws IOException {
            out.writeBoolean(v.control != null);
            if (v.control != null) {
                CONTROL.write(v.control, out);
            }
            out.writeBoolean(v.campaign != null);
            if (v.campaign != null) {
                ROW.write(v.campaign, out);
            }
            str(out, v.removedCampaignId);
            out.writeBoolean(v.backstop); // network only: Broadcast is never kept in state (prompt 421)
        }

        @Override
        public Broadcast read(DataInputView in) throws IOException {
            Control c = in.readBoolean() ? CONTROL.read(in) : null;
            CampaignRow r = in.readBoolean() ? ROW.read(in) : null;
            String removed = readStr(in);
            return new Broadcast(c, r, removed, in.readBoolean());
        }
    }

    static final class CandidateCodec extends Base<Candidate> {
        private static final long serialVersionUID = 1L;

        CandidateCodec() {
            super("ota.Candidate", Candidate.class);
        }

        @Override
        public void write(Candidate v, DataOutputView out) throws IOException {
            str(out, v.vin);
            str(out, v.campaignId);
            out.writeInt(v.wave);
            out.writeBoolean(v.hold);
            out.writeLong(v.holdIssuedAtMs);
        }

        @Override
        public Candidate read(DataInputView in) throws IOException {
            return new Candidate(readStr(in), readStr(in), in.readInt(), in.readBoolean(), in.readLong());
        }
    }

    static final class PublishCodec extends Base<OtaOfferSink.Publish> {
        private static final long serialVersionUID = 1L;

        PublishCodec() {
            super("ota.Publish", OtaOfferSink.Publish.class);
        }

        @Override
        public void write(OtaOfferSink.Publish v, DataOutputView out) throws IOException {
            str(out, v.thingName);
            bytes(out, v.payload());
        }

        @Override
        public OtaOfferSink.Publish read(DataInputView in) throws IOException {
            return new OtaOfferSink.Publish(readStr(in), readBytes(in));
        }
    }

    static final class SignalCodec extends Base<Signal> {
        private static final long serialVersionUID = 1L;

        SignalCodec() {
            super("ota.Signal", Signal.class);
        }

        @Override
        public void write(Signal v, DataOutputView out) throws IOException {
            out.writeDouble(v.value);
            out.writeLong(v.carTimeMs);
        }

        @Override
        public Signal read(DataInputView in) throws IOException {
            return new Signal(in.readDouble(), in.readLong());
        }
    }

    /** {@code HashSet<String>} keyed state ({@code terminal}), written in key order. */
    static final class StringSetCodec extends Base<HashSet<String>> {
        private static final long serialVersionUID = 1L;

        @SuppressWarnings({"unchecked", "rawtypes"})
        StringSetCodec() {
            super("ota.StringSet", (Class) HashSet.class);
        }

        @Override
        public void write(HashSet<String> v, DataOutputView out) throws IOException {
            sortedStrSet(out, v);
        }

        @Override
        public HashSet<String> read(DataInputView in) throws IOException {
            HashSet<String> s = new HashSet<>();
            readStrSet(in, s);
            return s;
        }
    }

    static final class WaveAdmissionCodec extends Base<WaveAdmission> {
        private static final long serialVersionUID = 1L;

        WaveAdmissionCodec() {
            super("ota.WaveAdmission", WaveAdmission.class);
        }

        @Override
        public void write(WaveAdmission v, DataOutputView out) throws IOException {
            str(out, v.campaignId);
            out.writeInt(v.wave);
            out.writeDouble(v.ratePerSecond);
            out.writeInt(v.burst);
            out.writeInt(v.waveSize);
            out.writeInt(v.admitted.size());
            for (Map.Entry<String, Long> e : v.admitted.entrySet()) { // admission order
                str(out, e.getKey());
                out.writeLong(e.getValue());
            }
            out.writeBoolean(v.open);
            out.writeBoolean(v.halted);
            out.writeBoolean(v.cancelled);
            out.writeLong(v.haltHoldIssuedAtMs);
            out.writeDouble(v.tokens);
            out.writeLong(v.lastRefillMs);
        }

        @Override
        public WaveAdmission read(DataInputView in) throws IOException {
            String cid = readStr(in);
            int wave = in.readInt();
            double rate = in.readDouble();
            int burst = in.readInt();
            int waveSize = in.readInt();
            WaveAdmission w;
            try {
                // Behaviour: the stateless metric forwarder every keyed instance uses (OtaSyncWaveFunction).
                w = new WaveAdmission(cid, wave, rate, burst, waveSize, OtaSyncMetrics.BOUND);
            } catch (IllegalArgumentException e) {
                throw new IOException("wave admission does not read back", e);
            }
            int n = size(in);
            for (int i = 0; i < n; i++) {
                w.admitted.put(readStr(in), in.readLong());
            }
            w.open = in.readBoolean();
            w.halted = in.readBoolean();
            w.cancelled = in.readBoolean();
            w.haltHoldIssuedAtMs = in.readLong();
            w.tokens = in.readDouble();
            w.lastRefillMs = in.readLong();
            return w;
        }
    }

    // ---------------------------------------------------------------- status app

    static final class VinInputCodec extends Base<VinInput> {
        private static final long serialVersionUID = 1L;

        VinInputCodec() {
            super("ota.VinInput", VinInput.class);
        }

        @Override
        public void write(VinInput v, DataOutputView out) throws IOException {
            str(out, v.vin);
            StatusEvent s = v.status;
            out.writeBoolean(s != null);
            if (s != null) {
                str(out, s.vin);
                str(out, s.offerId);
                str(out, s.campaignId);
                state(out, s.state);
                out.writeLong(s.seq);
                out.writeLong(s.carTimeMs);
                out.writeInt(s.progressPct);
                str(out, s.reasonCode);
                out.writeInt(s.perTarget.size());
                for (TargetResult t : s.perTarget) {
                    str(out, t.targetId);
                    str(out, t.state);
                    str(out, t.fromVersion);
                    str(out, t.toVersion);
                    str(out, t.reason);
                }
            }
            out.writeLong(v.openedAtCarMs);
            str(out, v.episodeKey);
        }

        @Override
        public VinInput read(DataInputView in) throws IOException {
            String vin = readStr(in);
            StatusEvent s = null;
            if (in.readBoolean()) {
                String svin = readStr(in);
                String offerId = readStr(in);
                String cid = readStr(in);
                OtaState st = readState(in);
                long seq = in.readLong();
                long carTimeMs = in.readLong();
                int progress = in.readInt();
                String reason = readStr(in);
                int n = size(in);
                List<TargetResult> per = new ArrayList<>(n);
                for (int i = 0; i < n; i++) {
                    per.add(new TargetResult(readStr(in), readStr(in), readStr(in), readStr(in), readStr(in)));
                }
                s = new StatusEvent(svin, offerId, cid, st, seq, carTimeMs, progress, reason, per);
            }
            return new VinInput(vin, s, in.readLong(), readStr(in));
        }
    }

    static final class WaveInputCodec extends Base<WaveInput> {
        private static final long serialVersionUID = 1L;

        WaveInputCodec() {
            super("ota.WaveInput", WaveInput.class);
        }

        @Override
        public void write(WaveInput v, DataOutputView out) throws IOException {
            str(out, v.campaignId);
            out.writeInt(v.wave);
            str(out, v.vin);
            state(out, v.state);
            out.writeLong(v.atMs);
            out.writeLong(v.carMs);
            str(out, v.episodeKey);
        }

        @Override
        public WaveInput read(DataInputView in) throws IOException {
            return new WaveInput(readStr(in), in.readInt(), readStr(in), readState(in), in.readLong(), in.readLong(),
                    readStr(in));
        }
    }

    static final class ControlOutCodec extends Base<ControlOut> {
        private static final long serialVersionUID = 1L;

        ControlOutCodec() {
            super("ota.ControlOut", ControlOut.class);
        }

        @Override
        public void write(ControlOut v, DataOutputView out) throws IOException {
            str(out, v.key);
            str(out, v.json);
        }

        @Override
        public ControlOut read(DataInputView in) throws IOException {
            return new ControlOut(readStr(in), readStr(in));
        }
    }

    static final class VinStatusStageCodec extends Base<VinStatusStage> {
        private static final long serialVersionUID = 1L;

        VinStatusStageCodec() {
            super("ota.VinStatusStage", VinStatusStage.class);
        }

        @Override
        public void write(VinStatusStage v, DataOutputView out) throws IOException {
            strLongMap(out, v.lastSeqByOffer);
        }

        @Override
        public VinStatusStage read(DataInputView in) throws IOException {
            VinStatusStage s = new VinStatusStage();
            readStrLongMap(in, s.lastSeqByOffer);
            return s;
        }
    }

    /**
     * {@link WaveStage} data. The table writer and outputs are not written: {@code OtaStatusWaveFunction} attaches
     * them after every state read, and a stage used before that throws.
     */
    static final class WaveStageCodec extends Base<WaveStage> {
        private static final long serialVersionUID = 1L;

        WaveStageCodec() {
            super("ota.WaveStage", WaveStage.class);
        }

        @Override
        public void write(WaveStage v, DataOutputView out) throws IOException {
            str(out, v.campaignId);
            out.writeInt(v.wave);
            Thresholds t = v.thresholds;
            out.writeDouble(t.failureRate);
            out.writeDouble(t.criticalEventRate);
            out.writeLong(t.windowMs);
            out.writeLong(t.slideMs);
            out.writeLong(t.stallMs);
            out.writeLong(t.maxCriticalEvents);
            out.writeLong(t.minTerminal);
            out.writeLong(t.watchWindowMs);
            orderedStrSet(out, v.admitted); // admission order: HOLD targets follow it
            out.writeInt(v.state.size());
            for (Map.Entry<String, OtaState> e : new TreeMap<>(v.state).entrySet()) {
                str(out, e.getKey());
                state(out, e.getValue());
            }
            strLongMap(out, v.stateAtMs);
            strLongMap(out, v.installedAtMs);
            strLongMap(out, v.installedAtCarMs);
            out.writeInt(v.criticalEvents.size());
            for (Map.Entry<String, List<Long>> e : new TreeMap<>(v.criticalEvents).entrySet()) {
                str(out, e.getKey());
                out.writeInt(e.getValue().size());
                for (long x : e.getValue()) {
                    out.writeLong(x);
                }
            }
            out.writeInt(v.criticalKeys.size());
            for (Map.Entry<String, Set<String>> e : new TreeMap<>(v.criticalKeys).entrySet()) {
                str(out, e.getKey());
                orderedStrSet(out, e.getValue());
            }
            out.writeBoolean(v.halted);
            orderedStrSet(out, v.stalled);
            Effective eff = v.effective;
            out.writeBoolean(eff != null);
            if (eff != null) {
                str(out, eff.maxFailureRate.toString());
                out.writeBoolean(eff.maxCriticalEvents != null);
                if (eff.maxCriticalEvents != null) {
                    out.writeLong(eff.maxCriticalEvents);
                }
                out.writeLong(eff.minTerminal);
                out.writeLong(eff.watchWindowMs);
                out.writeDouble(eff.criticalEventRate);
            }
            out.writeBoolean(v.readyDone);
            WaveHalted h = v.haltRecord;
            out.writeBoolean(h != null);
            if (h != null) {
                str(out, h.campaignId);
                out.writeInt(h.wave);
                out.writeLong(h.decidedAtMs);
                str(out, h.reason);
                out.writeLong(h.holdIssuedAtMs);
            }
            strList(out, v.haltHoldVins);
            out.writeBoolean(v.haltConfirmed);
            out.writeLong(v.reopenedAtMs);
            // Added by Fix Group 5.2 (W1, W2): arrival times and stall evidence times.
            strLongMap(out, v.arrivedAtMs);
            strLongMap(out, v.stalledAtMs);
            out.writeInt(v.criticalArrivedAtMs.size());
            for (Map.Entry<String, List<Long>> e : new TreeMap<>(v.criticalArrivedAtMs).entrySet()) {
                str(out, e.getKey());
                out.writeInt(e.getValue().size());
                for (long x : e.getValue()) {
                    out.writeLong(x);
                }
            }
        }

        @Override
        public WaveStage read(DataInputView in) throws IOException {
            String cid = readStr(in);
            int wave = in.readInt();
            Thresholds t;
            try {
                t = new Thresholds(in.readDouble(), in.readDouble(), in.readLong(), in.readLong(), in.readLong(),
                        in.readLong(), in.readLong(), in.readLong());
            } catch (IllegalArgumentException e) {
                throw new IOException("thresholds do not read back", e);
            }
            WaveStage s = new WaveStage(cid, wave, t);
            readStrSet(in, s.admitted);
            int n = size(in);
            for (int i = 0; i < n; i++) {
                String vin = readStr(in);
                OtaState st = readState(in);
                if (st == null) {
                    throw new IOException("null car state");
                }
                s.state.put(vin, st);
            }
            readStrLongMap(in, s.stateAtMs);
            readStrLongMap(in, s.installedAtMs);
            readStrLongMap(in, s.installedAtCarMs);
            n = size(in);
            for (int i = 0; i < n; i++) {
                String vin = readStr(in);
                int m = size(in);
                List<Long> l = new ArrayList<>(m);
                for (int j = 0; j < m; j++) {
                    l.add(in.readLong());
                }
                s.criticalEvents.put(vin, l);
            }
            n = size(in);
            for (int i = 0; i < n; i++) {
                String vin = readStr(in);
                Set<String> keys = new LinkedHashSet<>();
                readStrSet(in, keys);
                s.criticalKeys.put(vin, keys);
            }
            s.halted = in.readBoolean();
            readStrSet(in, s.stalled);
            if (in.readBoolean()) {
                BigDecimal rate;
                try {
                    rate = new BigDecimal(readStr(in));
                } catch (NumberFormatException | NullPointerException e) {
                    throw new IOException("maxFailureRate does not read back", e);
                }
                Long maxCritical = in.readBoolean() ? in.readLong() : null;
                s.effective = new Effective(rate, maxCritical, in.readLong(), in.readLong(), in.readDouble());
            }
            s.readyDone = in.readBoolean();
            if (in.readBoolean()) {
                s.haltRecord = new WaveHalted(readStr(in), in.readInt(), in.readLong(), readStr(in), in.readLong());
            }
            s.haltHoldVins = readStrList(in);
            s.haltConfirmed = in.readBoolean();
            s.reopenedAtMs = in.readLong();
            readStrLongMap(in, s.arrivedAtMs);
            readStrLongMap(in, s.stalledAtMs);
            n = size(in);
            for (int i = 0; i < n; i++) {
                String vin = readStr(in);
                int m = size(in);
                List<Long> l = new ArrayList<>(m);
                for (int j = 0; j < m; j++) {
                    l.add(in.readLong());
                }
                s.criticalArrivedAtMs.put(vin, l);
            }
            return s;
        }
    }
}
