package com.cms.fwedecode;

import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.*;

import java.util.*;
import java.util.concurrent.ConcurrentHashMap;
import java.util.function.LongSupplier;

/**
 * DDB-backed {@link SignalNameResolver}.
 *
 * <p>Implements the same query order and caching logic as
 * {@code FWTelemetryProcessor.loadSignalNames()} (spec D6):
 * <ol>
 *   <li>Exact versioned snapshot: {@code DECODER#{fullId}#1}</li>
 *   <li>Base-name fallback: {@code DECODER#{baseName}#1} (emits a WARN)</li>
 * </ol>
 *
 * <p>Non-empty results are cached forever (a versioned snapshot never changes).
 * Empty or failed loads are rate-limited by {@code EMPTY_RETRY_DELAY_MS}.
 * The fallback path is re-checked every {@code FALLBACK_RECHECK_MS} so a
 * snapshot written later replaces the fallback names.
 *
 * <p><strong>Snapshot units</strong> (spec 2026-12-07-vss-6-1-signal-alignment D11, T3.10): the same partition
 * query also returns the {@code MANIFEST} item's {@code vssUnits}, so {@link #isVssUnits} costs no extra read and
 * its answer is cached beside the names (cached with a non-empty exact load that included the {@code MANIFEST} item).
 * The answer is tri-state ({@link SignalNameResolver.VssUnits}): {@code NEW} when the exact snapshot's
 * {@code MANIFEST} carries {@code vssUnits = "6.1"}; {@code OLD} when it was read without it, and for a sync ID
 * without {@code '@'} (the pin); {@code UNKNOWN}, never cached, on a failed or empty load, for a sync ID served by
 * the base-name fallback (those names are the base's, not this snapshot's MANIFEST), and when the names were read
 * but no {@code MANIFEST} item was (re-read after {@code EMPTY_RETRY_DELAY_MS}). Readers drop the converted IDs of
 * an {@code UNKNOWN} upload rather than guess (review R1, R2).
 *
 * <p>spec: 2026-12-01-fwe-every-sample-stored T4.1
 */
public final class DdbSignalNameResolver implements SignalNameResolver {

    private static final Logger LOG = LoggerFactory.getLogger(DdbSignalNameResolver.class);

    static final int MAX_SYNC_ID_LENGTH = 128;
    static final int MAX_BOOKKEEPING_ENTRIES = 10_000;
    static final long EMPTY_RETRY_DELAY_MS = 60_000L;
    static final long FALLBACK_RECHECK_MS = 600_000L;

    /** The MANIFEST item's {@code vssUnits} value that marks a snapshot decoding VSS 6.1 units (U1). */
    static final String VSS_UNITS_6_1 = "6.1";
    static final String MANIFEST_SK = "MANIFEST";

    // Caches (survive across calls, same as FWTelemetryProcessor).
    private final Map<String, Map<Integer, String>> manifestSignals = new ConcurrentHashMap<>();
    /**
     * Sync ID → OLD or NEW, read from its exact snapshot's MANIFEST item; written before {@link #manifestSignals}.
     * Never holds UNKNOWN.
     */
    private final Map<String, VssUnits> manifestVssUnits = new ConcurrentHashMap<>();
    /** Sync ID whose names are cached but whose MANIFEST item wasn't read → when its units were last re-read. */
    private final Map<String, Long> unitsRecheckAt = new ConcurrentHashMap<>();
    private final Map<String, Long> emptyLoadAttempt = new ConcurrentHashMap<>();
    private final Map<String, Long> fallbackAt = new ConcurrentHashMap<>();

    private final DynamoDbClient ddb;
    private final String decoderTable;

    /** Injectable clock for testing. */
    LongSupplier clock = System::currentTimeMillis;

    public DdbSignalNameResolver(DynamoDbClient ddb, String decoderTable) {
        this.ddb = ddb;
        this.decoderTable = decoderTable;
    }

    @Override
    public Map<Integer, String> resolve(String decoderSyncId) {
        if (decoderSyncId == null || decoderSyncId.isEmpty()
                || decoderSyncId.length() > MAX_SYNC_ID_LENGTH) {
            return Collections.emptyMap();
        }
        long now = clock.getAsLong();

        // 1. Exact names already loaded.
        Map<Integer, String> exactCached = manifestSignals.get(decoderSyncId);
        if (exactCached != null) return exactCached;

        // 2. Within fallback recheck window: serve base name's map.
        String base = baseName(decoderSyncId);
        Long fallbackTime = fallbackAt.get(decoderSyncId);
        if (fallbackTime != null && (now - fallbackTime) < FALLBACK_RECHECK_MS) {
            Map<Integer, String> baseNames = manifestSignals.get(base);
            if (baseNames != null) return baseNames;
        }

        // 3. Within empty-load cooldown: skip DDB.
        Long lastAttempt = emptyLoadAttempt.get(decoderSyncId);
        if (lastAttempt != null && (now - lastAttempt) < EMPTY_RETRY_DELAY_MS) {
            return Collections.emptyMap();
        }

        // 4. Exact versioned snapshot.
        Snapshot exact = queryByPk("DECODER#" + decoderSyncId + "#1");
        Map<Integer, String> names = exact.names;
        if (!names.isEmpty()) {
            // Marker first: a reader that sees the names also sees the marker.
            if (exact.manifestSeen) {
                manifestVssUnits.put(decoderSyncId, exact.units());
            } else {
                noManifest(decoderSyncId, now);
            }
            manifestSignals.put(decoderSyncId, names);
            fallbackAt.remove(decoderSyncId);
            emptyLoadAttempt.remove(decoderSyncId);
            return names;
        }

        // 5. Base-name fallback.
        if (!base.equals(decoderSyncId)) {
            Map<Integer, String> baseNames = manifestSignals.get(base);
            if (baseNames == null) {
                baseNames = queryByPk("DECODER#" + base + "#1").names;
                if (!baseNames.isEmpty()) manifestSignals.put(base, baseNames);
            }
            if (!baseNames.isEmpty()) {
                if (fallbackTime == null) {
                    LOG.warn("Signal names not found for '{}'; using base name '{}' until its snapshot exists",
                            LogSanitizer.sanitize(decoderSyncId), LogSanitizer.sanitize(base));
                }
                boundedPut(fallbackAt, decoderSyncId, now);
                return baseNames;
            }
        }

        // 6. Nothing found.
        boundedPut(emptyLoadAttempt, decoderSyncId, now);
        LOG.warn("Signal names empty for '{}': will retry in {} s",
                LogSanitizer.sanitize(decoderSyncId), EMPTY_RETRY_DELAY_MS / 1000);
        return Collections.emptyMap();
    }

    /**
     * The units {@code decoderSyncId}'s snapshot decodes (its MANIFEST item carries {@code vssUnits = "6.1"},
     * written by {@code generate_decoder_manifest.py} since U1). Loads the snapshot through {@link #resolve} when it
     * isn't cached. {@code OLD} for a sync ID without {@code '@'} (no read) and an exact MANIFEST without the marker;
     * {@code NEW} with it; {@code UNKNOWN} (not cached; the next call after the cooldown reads DDB again) while a load
     * is failing or empty, for a sync ID served by the base-name fallback, and for names read without a MANIFEST item.
     */
    @Override
    public VssUnits vssUnits(String decoderSyncId) {
        if (decoderSyncId == null || decoderSyncId.indexOf('@') < 0) return VssUnits.OLD; // bare base: the pin
        resolve(decoderSyncId);
        // MUTANT target (R1/R2): answering OLD here; a fallback, empty or failed load is not this snapshot's MANIFEST.
        if (!manifestSignals.containsKey(decoderSyncId)) return VssUnits.UNKNOWN;
        VssUnits known = manifestVssUnits.get(decoderSyncId);
        if (known != null) return known;
        // Names cached without a MANIFEST item (a snapshot read mid-write): re-read the partition after the cooldown.
        long now = clock.getAsLong();
        Long last = unitsRecheckAt.get(decoderSyncId);
        if (last == null || (now - last) >= EMPTY_RETRY_DELAY_MS) {
            Snapshot s = queryByPk("DECODER#" + decoderSyncId + "#1");
            if (s.manifestSeen && !s.names.isEmpty()) {
                manifestVssUnits.put(decoderSyncId, s.units());
                unitsRecheckAt.remove(decoderSyncId);
                return s.units();
            }
            noManifest(decoderSyncId, now);
        }
        return VssUnits.UNKNOWN;
    }

    private void noManifest(String decoderSyncId, long now) {
        boundedPut(unitsRecheckAt, decoderSyncId, now);
        LOG.warn("Snapshot '{}' has names but no MANIFEST item: units unknown, will re-read in {} s",
                LogSanitizer.sanitize(decoderSyncId), EMPTY_RETRY_DELAY_MS / 1000);
    }

    // ── Internal helpers ──────────────────────────────────────────────────────

    /** One partition's names, whether it had a MANIFEST item, and whether that carries {@code vssUnits = "6.1"}. */
    private static final class Snapshot {
        final Map<Integer, String> names;
        final boolean manifestSeen;
        final boolean vssUnits;
        Snapshot(Map<Integer, String> names, boolean manifestSeen, boolean vssUnits) {
            this.names = names;
            this.manifestSeen = manifestSeen;
            this.vssUnits = vssUnits;
        }
        /** OLD or NEW; only meaningful when {@link #manifestSeen}. */
        VssUnits units() {
            return vssUnits ? VssUnits.NEW : VssUnits.OLD;
        }
    }

    /**
     * Returns the base name (before the last '@'), or the full string if no '@'.
     * Identical to {@code SyncIds.baseName()} in the flink module.
     */
    static String baseName(String id) {
        int idx = id.lastIndexOf('@');
        return (idx < 0) ? id : id.substring(0, idx);
    }

    private Snapshot queryByPk(String pk) {
        Map<Integer, String> names = new LinkedHashMap<>();
        boolean manifestSeen = false;
        boolean vssUnits = false;
        try {
            Map<String, AttributeValue> lastKey = null;
            do {
                QueryRequest.Builder req = QueryRequest.builder()
                        .tableName(decoderTable)
                        .keyConditionExpression("pk = :pk")
                        .expressionAttributeValues(Map.of(
                                ":pk", AttributeValue.builder().s(pk).build()))
                        .expressionAttributeNames(Map.of("#sk", "sk", "#vu", "vssUnits"))
                        .projectionExpression("signalId, fullyQualifiedName, #sk, #vu");
                if (lastKey != null) req.exclusiveStartKey(lastKey);
                QueryResponse resp = ddb.query(req.build());
                for (Map<String, AttributeValue> item : resp.items()) {
                    var id = item.get("signalId");
                    var name = item.get("fullyQualifiedName");
                    if (id != null && name != null) {
                        names.put(Integer.parseInt(id.n()), name.s());
                    }
                    var sk = item.get("sk");
                    var vu = item.get("vssUnits");
                    if (sk != null && MANIFEST_SK.equals(sk.s())) {
                        manifestSeen = true;
                        if (vu != null && VSS_UNITS_6_1.equals(vu.s())) vssUnits = true;
                    }
                }
                lastKey = resp.hasLastEvaluatedKey() ? resp.lastEvaluatedKey() : null;
            } while (lastKey != null && !lastKey.isEmpty());
            LOG.debug("Signal names loaded from pk '{}': {} signals", LogSanitizer.sanitize(pk), names.size());
        } catch (Exception e) {
            // Discard a partial result: a truncated map cached as final was the
            // 2026-06-11 signal-map-truncation defect. Empty means "retry after cooldown".
            LOG.warn("Signal load failed for pk '{}': {}",
                    LogSanitizer.sanitize(pk), LogSanitizer.sanitize(String.valueOf(e.getMessage())));
            return new Snapshot(new LinkedHashMap<>(), false, false);
        }
        return new Snapshot(names, manifestSeen, vssUnits);
    }

    private static <V> void boundedPut(Map<String, V> map, String key, V value) {
        if (map.size() >= MAX_BOOKKEEPING_ENTRIES && !map.containsKey(key)) map.clear();
        map.put(key, value);
    }
}
