package com.cms.fwelakewriter;

import com.cms.fwedecode.ActiveDtcs;
import com.cms.fwedecode.DecodedUpload;
import com.cms.fwedecode.Sample;
import org.apache.flink.table.data.GenericArrayData;
import org.apache.flink.table.data.GenericRowData;
import org.apache.flink.table.data.StringData;
import org.apache.flink.table.data.TimestampData;

import java.util.ArrayList;
import java.util.Collections;
import java.util.List;
import java.util.function.LongConsumer;

/**
 * Maps one {@link DecodedUpload} to Flink {@link GenericRowData} rows for each of the
 * three Iceberg tables: {@code signal_samples}, {@code location_samples}, and
 * {@code sample_errors}.
 *
 * <p>Column order exactly mirrors {@code _SAMPLE_COLUMNS} / {@code _ERROR_COLUMNS} in
 * {@code services/fwe_lake/table_creator/handler.py} (spec D3).  Any change to those
 * Python lists must be reflected here — the Iceberg sink maps columns by position.
 *
 * <p><strong>signal_samples / location_samples (14 columns, 0-indexed):</strong>
 * <ol start="0">
 *   <li>vehicle_id    — string</li>
 *   <li>vin           — string</li>
 *   <li>signal_id     — int</li>
 *   <li>signal_name   — string</li>
 *   <li>value_double  — double (null for string samples)</li>
 *   <li>value_string  — string (null for double samples)</li>
 *   <li>sample_time   — timestamptz (UTC epoch ms)</li>
 *   <li>collection_event_time — timestamptz</li>
 *   <li>received_time — timestamptz</li>
 *   <li>collection_event_id — long (uint32 as unsigned long)</li>
 *   <li>campaign_sync_id — string (full {@code name@hash} form)</li>
 *   <li>campaign_name — string (part before {@code @}; null when absent)</li>
 *   <li>decoder_sync_id — string</li>
 *   <li>writer_version — string ({@link #WRITER_VERSION})</li>
 * </ol>
 *
 * <p><strong>sample_errors (15 columns):</strong> columns 0–13 as above plus:
 * <ol start="14">
 *   <li>error_reason — string</li>
 * </ol>
 *
 * <p>Routing rules:
 * <ul>
 *   <li>A failed decode ({@link DecodedUpload#failureReason} != null) → one {@code sample_errors}
 *       row with that reason; most sample-level fields are null since the signal is unknown.</li>
 *   <li>Complex-typed samples ({@link Sample#complexType}) are not written; the caller
 *       receives the skip count via {@code complexSkipConsumer}.</li>
 *   <li>Plausibility failures → {@code sample_errors} with reason
 *       {@code "older_than_max_ttl"} or {@code "ahead_of_arrival"}; never to signal tables.</li>
 *   <li>Plausible samples are routed via {@link SampleRouter}: location prefixes →
 *       {@code location_samples}; everything else → {@code signal_samples}.</li>
 *   <li>{@code Vehicle.MultiRisingEdgeTrigger} and other string signals land in
 *       {@code value_string} with {@code value_double} null.</li>
 * </ul>
 *
 * <p>spec: 2026-12-01-fwe-every-sample-stored T7.1b
 *
 * <p>Mutation log (testing.md § "Mutation testing at the green boundary"):
 * <pre>
 * M-S1 (columns 2 and 3 swapped — signal_id/signal_name order):
 *   Change: row.setField(2, str(sample.signalName)); row.setField(3, sample.signalId)
 *   → test_signal_row_field_2_is_signal_id_int FAIL ✓ caught
 *     (field[2] would be a StringData, not an Integer)
 *
 * M-S2 (complex sample written — complexType guard removed):
 *   Change: removed "if (sample.complexType) { complexSkipped++; continue; }"
 *   → test_complex_typed_sample_produces_no_rows FAIL ✓ caught
 *     (the synthetic complex sample appears in signal rows, not expected)
 *
 * M-S3 (plausibility error written to signal_samples — plausibility branch removed):
 *   Change: PlausibilityResult check replaced by always routing to SampleRouter
 *   → test_too_old_sample_goes_to_errors_only FAIL ✓ caught
 *     (the too-old sample appears in signalRows instead of errorRows)
 * </pre>
 */
public final class SampleRows {

    /**
     * Lake-writer version stamped into every row's {@code writer_version} column.
     *
     * <p>1.1.0 (VSS 6.1 spec 2026-12-07 D8/D11, T3.10 U2a): the build that converts a pre-switch snapshot's values
     * to VSS 6.1 units at ingest ({@code conversions-6.1.json}, {@code value-maps-6.1.json}). Rows stamped 1.1.0
     * already carry VSS 6.1 units, so the lake rewrite must not convert them again. Rows stamped 1.0.0 carry the
     * old units. (Was "1.0.0", matching the pom.xml {@code <version>}; the pom is not bumped with it, so this is
     * the row contract version, not the artifact version.)
     */
    static final String WRITER_VERSION = "1.1.0";

    private final SampleRouter router;
    private final Plausibility plausibility;
    private final boolean remapRetiredIds;

    /**
     * Rows with wire signal IDs unchanged (the {@code retired.ids.remap=false} default).
     *
     * @param router       routes plausible, non-complex samples to signal vs location tables
     * @param plausibility checks whether a sample's time is within the acceptable window
     */
    public SampleRows(SampleRouter router, Plausibility plausibility) {
        this(router, plausibility, false);
    }

    /**
     * @param router          routes plausible, non-complex samples to signal vs location tables
     * @param plausibility    checks whether a sample's time is within the acceptable window
     * @param remapRetiredIds {@code retired.ids.remap}: map retired IDs to canonicals and keep one sample per
     *                        canonical ID and sample time ({@link RetiredIds#remapUpload}); false keeps wire IDs
     */
    public SampleRows(SampleRouter router, Plausibility plausibility, boolean remapRetiredIds) {
        this.router      = router;
        this.plausibility = plausibility;
        this.remapRetiredIds = remapRetiredIds;
    }

    // ── Result ────────────────────────────────────────────────────────────────

    /** Rows produced by converting one {@link DecodedUpload}. */
    public static final class Result {
        /** Rows for the {@code signal_samples} table (14 columns each). */
        public final List<GenericRowData> signalRows;
        /** Rows for the {@code location_samples} table (14 columns each). */
        public final List<GenericRowData> locationRows;
        /** Rows for the {@code sample_errors} table (15 columns each). */
        public final List<GenericRowData> errorRows;
        /** Rows for the {@code active_dtc_snapshots} table (9 columns each). */
        public final List<GenericRowData> dtcRows;

        Result(List<GenericRowData> signalRows,
               List<GenericRowData> locationRows,
               List<GenericRowData> errorRows,
               List<GenericRowData> dtcRows) {
            this.signalRows   = Collections.unmodifiableList(signalRows);
            this.locationRows = Collections.unmodifiableList(locationRows);
            this.errorRows    = Collections.unmodifiableList(errorRows);
            this.dtcRows      = Collections.unmodifiableList(dtcRows);
        }
    }

    // ── Public API ────────────────────────────────────────────────────────────

    /**
     * Convert one decoded upload to rows for the three Iceberg tables.
     *
     * <p>This is a pure function: it reads from {@code upload} and from the
     * configured {@code router} and {@code plausibility}; it writes nothing.
     *
     * @param upload               the decoded upload
     * @param complexSkipConsumer  called with the count of complex-typed samples that were
     *                             skipped (the value is {@code > 0} only when at least one
     *                             complex sample was present); never called with 0
     * @return rows grouped by target table; lists are unmodifiable
     */
    public Result convert(DecodedUpload upload, LongConsumer complexSkipConsumer) {
        List<GenericRowData> signalRows   = new ArrayList<>();
        List<GenericRowData> locationRows = new ArrayList<>();
        List<GenericRowData> errorRows    = new ArrayList<>();
        List<GenericRowData> dtcRows      = new ArrayList<>();

        // A failed decode → one sample_errors row; no sample-level fields are known
        if (upload.failureReason != null) {
            errorRows.add(errorRow(upload, null /* sample */, upload.failureReason));
            return new Result(signalRows, locationRows, errorRows, dtcRows);
        }

        long complexSkipped = 0L;

        // Spec D10, gated (review g3d2 W1): with retired.ids.remap a retired ID becomes its canonical ID before
        // routing (location IDs are canonical) and the row's signal_id, and one sample per canonical ID and time
        // is kept. Mutation M-FLAG-IGNORED (remapRetiredIds → true): test_flag_off_keeps_wire_ids FAILs.
        List<Sample> samples = remapRetiredIds ? RetiredIds.remapUpload(upload.samples) : upload.samples;

        for (Sample sample : samples) {
            // Mutation M-S2: removing this block causes complex samples to be written,
            // which test_complex_typed_sample_produces_no_rows detects.
            if (sample.complexType) {
                complexSkipped++;
                continue;
            }

            PlausibilityResult pr = plausibility.check(sample.sampleTimeMs, upload.receivedTimeMs);
            if (pr != PlausibilityResult.PLAUSIBLE) {
                // Mutation M-S3: removing this branch causes plausibility failures to
                // land in signal_samples; test_too_old_sample_goes_to_errors_only detects it.
                errorRows.add(errorRow(upload, sample, pr.reason()));
                continue;
            }

            SampleTable target = router.route(sample);
            GenericRowData row = sampleRow(upload, sample);
            if (target == SampleTable.LOCATION_SAMPLES) {
                locationRows.add(row);
            } else {
                signalRows.add(row);
            }
        }

        if (complexSkipped > 0L) {
            complexSkipConsumer.accept(complexSkipped);
        }

        // ── DTC snapshot row (spec T5.2) ──────────────────────────────────────
        // Mutation T5.2-M-NULL (row written when activeDtcs is null):
        //   Change: remove "if (upload.activeDtcs != null)" check → always emit.
        //   → test_dtc_zero_rows_when_absent FAIL ✓ caught
        //     (a row is emitted even when activeDtcs is null; size assertion fails)
        if (upload.activeDtcs != null) {
            PlausibilityResult dtcPr = plausibility.check(
                    upload.activeDtcs.snapshotTimeMs, upload.receivedTimeMs);
            if (dtcPr == PlausibilityResult.PLAUSIBLE) {
                // Mutation T5.2-M-EMPTY (empty list dropped):
                //   Change: "if (!upload.activeDtcs.codes.isEmpty()) dtcRows.add(...)"
                //   → test_dtc_empty_code_list_kept FAIL ✓ caught
                dtcRows.add(dtcRow(upload));
            } else {
                // Implausible snapshot_time → sample_errors (same destination as 2b).
                errorRows.add(errorRow(upload, null /* no sample */, dtcPr.reason()));
            }
        }

        return new Result(signalRows, locationRows, errorRows, dtcRows);
    }

    // ── Row builders ──────────────────────────────────────────────────────────

    /**
     * Build a 14-column {@link GenericRowData} for a plausible, non-complex sample.
     *
     * <p>Column order: spec D3 / handler.py {@code _SAMPLE_COLUMNS} (0-indexed, see class Javadoc).
     */
    private GenericRowData sampleRow(DecodedUpload upload, Sample sample) {
        GenericRowData row = new GenericRowData(14);
        // Mutation M-S1: swapping fields 2 and 3 would put a StringData at [2] and an
        // int at [3]; test_signal_row_field_2_is_signal_id_int catches that.
        row.setField(0,  str(sample.vehicleId));
        row.setField(1,  str(upload.vin));
        row.setField(2,  sample.signalId);                             // int (Integer box)
        row.setField(3,  str(sample.signalName));
        row.setField(4,  sample.isString() ? null : sample.doubleValue);  // Double or null
        row.setField(5,  sample.isString() ? str(sample.stringValue) : null);
        row.setField(6,  ts(sample.sampleTimeMs));
        row.setField(7,  ts(upload.collectionEventTimeMs));
        row.setField(8,  ts(upload.receivedTimeMs));
        row.setField(9,  upload.collectionEventId);                    // long (Long box)
        row.setField(10, str(upload.campaignSyncId));
        row.setField(11, str(campaignName(upload.campaignSyncId)));
        row.setField(12, str(upload.decoderSyncId));
        row.setField(13, str(WRITER_VERSION));
        return row;
    }

    /**
     * Build a 15-column {@link GenericRowData} for {@code sample_errors}.
     *
     * <p>When {@code sample} is null (a failed decode) the sample-level fields
     * (positions 2–9) are null; the per-upload fields (0, 1, 8, 10–13) are still populated.
     *
     * <p>Column order: spec D3 / handler.py {@code _ERROR_COLUMNS} (columns 0–13 same as
     * {@link #sampleRow}; column 14 is {@code error_reason}).
     */
    private GenericRowData errorRow(DecodedUpload upload, Sample sample, String errorReason) {
        GenericRowData row = new GenericRowData(15);
        row.setField(0,  str(upload.vehicleId));
        row.setField(1,  str(upload.vin));
        // Columns 2–9 are null when sample is null (failed decode, no signal known)
        row.setField(2,  sample != null ? sample.signalId : null);
        row.setField(3,  sample != null ? str(sample.signalName) : null);
        row.setField(4,  sample != null && !sample.isString() ? sample.doubleValue : null);
        row.setField(5,  sample != null && sample.isString() ? str(sample.stringValue) : null);
        row.setField(6,  sample != null ? ts(sample.sampleTimeMs) : null);
        row.setField(7,  sample != null ? ts(upload.collectionEventTimeMs) : null);
        row.setField(8,  ts(upload.receivedTimeMs));                   // always known
        row.setField(9,  sample != null ? upload.collectionEventId : null);
        row.setField(10, str(upload.campaignSyncId));
        row.setField(11, str(campaignName(upload.campaignSyncId)));
        row.setField(12, str(upload.decoderSyncId));
        row.setField(13, str(WRITER_VERSION));
        row.setField(14, str(errorReason));
        return row;
    }

    // ── Utilities ─────────────────────────────────────────────────────────────

    private static StringData str(String value) {
        return value != null ? StringData.fromString(value) : null;
    }

    private static TimestampData ts(long epochMs) {
        return TimestampData.fromEpochMillis(epochMs);
    }

    /**
     * Build a 9-column {@link GenericRowData} for {@code active_dtc_snapshots}.
     *
     * <p>Column order (spec T5.2 / handler.py {@code _DTC_COLUMNS}):
     * <ol start="0">
     *   <li>vehicle_id    — string</li>
     *   <li>vin           — string</li>
     *   <li>snapshot_time — timestamptz (partition column)</li>
     *   <li>received_time — timestamptz</li>
     *   <li>active_dtc_codes — list&lt;string&gt; (GenericArrayData; empty list allowed)</li>
     *   <li>campaign_sync_id — string</li>
     *   <li>campaign_name — string</li>
     *   <li>decoder_sync_id — string</li>
     *   <li>writer_version — string</li>
     * </ol>
     *
     * <p>Mutation T5.2-M-CODE (a code changed):
     *   Change: codes list contents altered (e.g. toUpperCase on each code).
     *   → test_dtc_codes_written_as_received FAIL ✓ caught
     *     (actual codes differ from expected; assertEquals fails)
     */
    private GenericRowData dtcRow(DecodedUpload upload) {
        ActiveDtcs dtcs = upload.activeDtcs;
        // Mutation T5.2-M-PART (partition on received_time):
        //   Change: row.setField(2, ts(upload.receivedTimeMs)) instead of snapshotTimeMs.
        //   → test_dtc_implausible_snapshot_time_to_errors would not catch it directly,
        //     but test_dtc_one_row_per_upload_snapshot_time checks field[2] value ✓.
        GenericRowData row = new GenericRowData(9);
        row.setField(0, str(upload.vehicleId));
        row.setField(1, str(upload.vin));
        row.setField(2, ts(dtcs.snapshotTimeMs));       // snapshot_time (partition column)
        row.setField(3, ts(upload.receivedTimeMs));
        // Codes written as received (Mutation T5.2-M-CODE: altering codes fails test).
        StringData[] codesArray = dtcs.codes.stream()
                .map(StringData::fromString)
                .toArray(StringData[]::new);
        row.setField(4, new GenericArrayData(codesArray));
        row.setField(5, str(upload.campaignSyncId));
        row.setField(6, str(campaignName(upload.campaignSyncId)));
        row.setField(7, str(upload.decoderSyncId));
        row.setField(8, str(WRITER_VERSION));
        return row;
    }

    /**
     * Extracts the base campaign name from a sync ID of the form {@code name@hash}.
     *
     * @param campaignSyncId the full sync ID, or {@code null}
     * @return the substring before the first {@code '@'}; the whole string when no
     *         {@code '@'} is present; {@code null} when the input is null
     */
    static String campaignName(String campaignSyncId) {
        if (campaignSyncId == null) return null;
        int atIdx = campaignSyncId.indexOf('@');
        return atIdx < 0 ? campaignSyncId : campaignSyncId.substring(0, atIdx);
    }
}
