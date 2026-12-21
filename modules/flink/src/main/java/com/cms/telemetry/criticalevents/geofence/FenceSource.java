// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents.geofence;

import com.cms.telemetry.criticalevents.EventRuleSource;
import com.cms.telemetry.criticalevents.EventRuleSource.TableScanner;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;

import java.io.Serializable;
import java.util.ArrayList;
import java.util.Collections;
import java.util.Comparator;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.concurrent.Executor;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.RejectedExecutionException;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicReference;

/**
 * Fence lookup (spec D5): a full scan of the geofences table every {@link #REFRESH_INTERVAL_MS}, keeping only
 * {@code schemaVersion == 2} and {@code active == true} rows, indexed by vehicle, fleet and all.
 *
 * <p>A failed scan keeps the last good snapshot ({@link #staleCount()}, metric {@code FenceSourceStale}); after
 * {@link #STALE_LIMIT_MS} without a good load {@link #status} is {@link Status#NOT_RECEIVED}. More than
 * {@link #MAX_ROWS} candidate rows refuse the load whole ({@link #overCapCount()}, {@code FenceSourceOverCap}).
 * Empty {@link FenceRuleBounds} refuse the load too (counted as stale; never LOADED if nothing loaded before).
 *
 * <p>F68.2 (decision 68): the first load is synchronous; later loads run off the record path on the reload
 * executor, and {@link #current} returns the last good snapshot without waiting. Each load publishes its snapshot,
 * bounds, catalog, status timestamps and counters as one immutable holder. Read {@link #current} and
 * {@link #bounds} in separate calls and a publish may land between them.
 */
public final class FenceSource implements Serializable {
    private static final long serialVersionUID = 1L;
    private static final Logger LOG = LoggerFactory.getLogger(FenceSource.class);

    public static final long REFRESH_INTERVAL_MS = 60_000L;
    public static final long STALE_LIMIT_MS = 600_000L;
    public static final int MAX_ROWS = 10_000;
    public static final int MAX_FENCES_PER_CAR = 50;
    public static final String NOT_RECEIVED_REASON = "fence list not loaded";
    public static final String OVER_CAP_REASON = "more than 50 fences";

    public enum Status { LOADED, NOT_RECEIVED }

    /** Runs each reload on the calling thread (the test-only constructors' default). Serializable. */
    public enum DirectExecutor implements Executor {
        INSTANCE;
        @Override public void execute(Runnable r) { r.run(); }
    }

    /** Name of the production reload thread (one daemon thread per source, started on the first load). */
    public static final String RELOAD_THREAD_NAME = "fence-source-reload";

    private final String tableName;
    private final TableScanner scanner;
    /** Rules table re-read on every load (T4.1b); null = the fixed-bounds constructor (bounds never change). */
    private final String rulesTable;
    /** Injected reload executor; null = production, a lazily started daemon thread (decision 68, F68.2). */
    private final Executor injectedExecutor;
    private transient volatile ExecutorService reloadThread;
    /** Set by {@link #close()}: no reload is scheduled after it (current() keeps serving the last snapshot). */
    private transient volatile boolean closed;

    /** Everything one load produces, published to the record thread in one write (F68.2 MUST 3). */
    private final AtomicReference<Loaded> state;
    /** At most one load in flight (F68.2 MUST 2). */
    private final AtomicBoolean inFlight = new AtomicBoolean();
    /** Written only by the record thread (open/current). */
    private volatile long lastAttemptMs = Long.MIN_VALUE;

    /**
     * Fixed bounds and an empty {@link FenceCatalog} (no fence event is enabled, so none opens). Kept for the T3.1
     * tests; reloads run on the calling thread. Production uses {@link #reloadingBounds}.
     */
    public FenceSource(String tableName, TableScanner scanner, FenceRuleBounds bounds) {
        this(tableName, scanner, bounds, DirectExecutor.INSTANCE);
    }

    /** Fixed bounds with an injected reload executor (tests). */
    public FenceSource(String tableName, TableScanner scanner, FenceRuleBounds bounds, Executor executor) {
        this(tableName, scanner, null, bounds, requireExecutor(executor));
    }

    /**
     * Production (T4.1b): every load first scans {@code rulesTable} and rebuilds {@link FenceRuleBounds} and
     * {@link FenceCatalog} from its {@code family: geofence} rows (disabled rows included for the bounds), so rows
     * seeded after the job starts take effect within one {@link #REFRESH_INTERVAL_MS}. A failed rules scan keeps the
     * last bounds, catalog and snapshot and counts {@code FenceSourceStale}.
     *
     * <p>The first load is synchronous; later loads run on one daemon thread named {@link #RELOAD_THREAD_NAME},
     * started on the first load (after deserialization on the task manager). Call {@link #close()} to stop it.
     */
    public static FenceSource reloadingBounds(String tableName, TableScanner scanner, String rulesTable) {
        if (rulesTable == null) throw new IllegalArgumentException("rulesTable");
        return new FenceSource(tableName, scanner, rulesTable, new FenceRuleBounds(Map.of()), null);
    }

    /** {@link #reloadingBounds(String, TableScanner, String)} with an injected reload executor (tests). */
    public static FenceSource reloadingBounds(String tableName, TableScanner scanner, String rulesTable,
                                              Executor executor) {
        if (rulesTable == null) throw new IllegalArgumentException("rulesTable");
        return new FenceSource(tableName, scanner, rulesTable, new FenceRuleBounds(Map.of()),
                requireExecutor(executor));
    }

    private FenceSource(String tableName, TableScanner scanner, String rulesTable, FenceRuleBounds initial,
                        Executor executor) {
        this.tableName = tableName;
        this.scanner = scanner;
        this.rulesTable = rulesTable;
        this.injectedExecutor = executor;
        this.state = new AtomicReference<>(Loaded.initial(initial));
    }

    private static Executor requireExecutor(Executor e) {
        if (e == null) throw new IllegalArgumentException("executor");
        return e;
    }

    /** Production scanner (DynamoDB, paginated); same implementation as {@link EventRuleSource}. */
    public static TableScanner dynamoScanner(String region) {
        return EventRuleSource.dynamoScanner(region);
    }

    /** First load, synchronous; never throws (a failed load leaves the empty snapshot and counts FenceSourceStale). */
    public void open(long nowMs) {
        lastAttemptMs = nowMs;
        loadGuarded(nowMs);
    }

    /**
     * The last good snapshot; never null and never waits for a reload. Without a prior {@link #open} the first call
     * loads synchronously. After that a due reload (failed attempts also advance the interval) is handed to the
     * reload executor; while one is in flight a due check starts nothing. After an idle gap (no attempt for
     * {@link #STALE_LIMIT_MS}) the load runs synchronously if none is in flight.
     */
    public Snapshot current(long nowMs) {
        long last = lastAttemptMs;
        if (last == Long.MIN_VALUE) {
            open(nowMs);
        } else if (nowMs - last >= STALE_LIMIT_MS && !closed && inFlight.compareAndSet(false, true)) {
            // review f68-2 c1 W1 / c2 W2: after an idle gap (no attempt for STALE_LIMIT_MS: no record or timer
            // reached this source) this record would see NOT_RECEIVED while a reload ran behind it; load
            // synchronously instead. A list that keeps failing has attempts every interval, so it stays async.
            try {
                lastAttemptMs = nowMs;
                loadGuarded(nowMs);
            } finally {
                inFlight.set(false);
            }
        } else if (nowMs - last >= REFRESH_INTERVAL_MS) {
            scheduleReload(nowMs);
        }
        return state.get().snapshot;
    }

    /** NOT_RECEIVED when nothing was ever loaded, or nowMs - lastGoodLoadMs >= STALE_LIMIT_MS. */
    public Status status(long nowMs) {
        Loaded s = state.get();
        if (!s.everLoaded || nowMs - s.lastGoodLoadMs >= STALE_LIMIT_MS) return Status.NOT_RECEIVED;
        return Status.LOADED;
    }

    /** The bounds this source parses rows with (the engine checks {@link FenceRuleBounds#holdsAllRuleTypes}). */
    public FenceRuleBounds bounds() { return state.get().bounds; }

    /** The geofence catalog rows of the last load ({@link FenceCatalog#EMPTY} before one, or with fixed bounds). */
    public FenceCatalog catalog() { return state.get().catalog; }

    public long staleCount() { return state.get().staleCount; }

    public long overCapCount() { return state.get().overCapCount; }

    /** True while a reload is running on the reload executor (tests). */
    boolean reloadInFlight() { return inFlight.get(); }

    /** True once {@link #close()} ran (the engine's close wires it, F68.2). */
    public boolean isClosed() { return closed; }

    /**
     * Stops the production reload thread (idempotent); later due checks schedule nothing. The engine calls this from
     * its {@code close()}. An injected executor is not shut down (its owner does that).
     */
    public void close() {
        ExecutorService t;
        synchronized (this) {
            closed = true;
            t = reloadThread;
            reloadThread = null;
        }
        if (t != null) t.shutdownNow();
    }

    private void scheduleReload(long nowMs) {
        if (closed || !inFlight.compareAndSet(false, true)) return;
        lastAttemptMs = nowMs;
        Runnable task = () -> {
            try {
                loadGuarded(nowMs);
            } finally {
                inFlight.set(false);
            }
        };
        try {
            executor().execute(task);
        } catch (RuntimeException e) {   // RejectedExecutionException after close()
            inFlight.set(false);
            LOG.warn("FenceSource: reload of {} not started: {}", tableName, e.toString());
        }
    }

    private Executor executor() {
        if (injectedExecutor != null) return injectedExecutor;
        ExecutorService t = reloadThread;
        if (t == null) {
            synchronized (this) {
                if (closed) throw new RejectedExecutionException("FenceSource closed");
                t = reloadThread;
                if (t == null) {
                    t = Executors.newSingleThreadExecutor(r -> {
                        Thread th = new Thread(r, RELOAD_THREAD_NAME);
                        th.setDaemon(true);
                        return th;
                    });
                    reloadThread = t;
                }
            }
        }
        return t;
    }

    /** {@link #load}, with any unexpected Throwable counted as stale (last good state kept); VirtualMachineError rethrown. */
    private void loadGuarded(long nowMs) {
        try {
            load(nowMs);
        } catch (VirtualMachineError e) {
            throw e;
        } catch (Throwable e) {   // review f68-2 c1 S2: an Error (e.g. LinkageError) counts stale too
            state.updateAndGet(Loaded::stale);
            LOG.error("FenceSource: load of {} failed unexpectedly, keeping last good snapshot", tableName, e);
        }
    }

    /** Runs on the reload executor (or the record thread for the first load); publishes once per exit. */
    private void load(long nowMs) {
        Loaded prev = state.get();
        FenceRuleBounds bounds = prev.bounds;
        FenceCatalog catalog = prev.catalog;
        if (rulesTable != null) {
            List<Map<String, AttributeValue>> ruleRows;
            try {
                ruleRows = scanner.scanAll(rulesTable);
            } catch (RuntimeException e) {
                state.set(prev.stale());
                LOG.warn("FenceSource: rules scan of {} failed, keeping last bounds and snapshot: {}", rulesTable,
                        e.getMessage());
                return;
            }
            bounds = FenceRuleBounds.fromCatalogRows(ruleRows);
            catalog = FenceCatalog.fromCatalogRows(ruleRows);
        }
        if (bounds == null || bounds.isEmpty()) {
            // Review cycle 1 W1: with no rule bounds every rule is "unknown" and every fence would be refused, which
            // the evaluator would read as "every fence deleted". Refuse the load instead (D5: fail visible).
            state.set(prev.withRules(bounds, catalog).stale());
            LOG.error("FenceSource: no fence rule bounds (catalog rows not loaded); load of {} refused", tableName);
            return;
        }
        List<Map<String, AttributeValue>> items;
        try {
            items = scanner.scanAll(tableName);
        } catch (RuntimeException e) {
            // as before F68.2: the new rules take effect with the last good snapshot, in the same publish
            state.set(prev.withRules(bounds, catalog).stale());
            LOG.warn("FenceSource: scan of {} failed, keeping last good snapshot: {}", tableName, e.getMessage());
            return;
        }
        List<Map<String, AttributeValue>> candidates = new ArrayList<>();
        for (Map<String, AttributeValue> item : items) {
            if (isSchema2Active(item)) candidates.add(item);
        }
        if (candidates.size() > MAX_ROWS) {
            state.set(prev.withRules(bounds, catalog).overCap());
            LOG.error("FenceSource: {} active schema-2 fences exceed the cap of {}; load refused whole",
                    candidates.size(), MAX_ROWS);
            return;
        }
        List<FenceRow> rows = new ArrayList<>();
        List<FenceRefusal> refusals = new ArrayList<>();
        int refusedRules = 0;
        for (Map<String, AttributeValue> item : candidates) {
            FenceRow.ParseResult res = FenceRow.parse(item, bounds);
            if (res.row != null) rows.add(res.row);
            for (FenceRefusal r : res.refusals) {
                LOG.warn("FenceSource: refused {}", r);
                if (r.ruleType != null) {
                    refusedRules++;
                } else {
                    AttributeValue rl = item.get("rules");
                    // a whole-fence refusal counts its rules; a fence with no rules still counts one
                    refusedRules += Math.max(1, rl != null && rl.hasL() ? rl.l().size() : 0);
                }
            }
            refusals.addAll(res.refusals);
        }
        state.set(prev.withRules(bounds, catalog).good(new Snapshot(nowMs, rows, refusedRules, refusals,
                bounds.holdsAllRuleTypes()), nowMs));
    }

    /** Immutable result of the loads so far; replaced whole on every publish. */
    private static final class Loaded implements Serializable {
        private static final long serialVersionUID = 1L;
        final Snapshot snapshot;
        final FenceRuleBounds bounds;
        final FenceCatalog catalog;
        final long lastGoodLoadMs;
        final boolean everLoaded;
        final long staleCount;
        final long overCapCount;

        Loaded(Snapshot snapshot, FenceRuleBounds bounds, FenceCatalog catalog, long lastGoodLoadMs,
               boolean everLoaded, long staleCount, long overCapCount) {
            this.snapshot = snapshot;
            this.bounds = bounds;
            this.catalog = catalog;
            this.lastGoodLoadMs = lastGoodLoadMs;
            this.everLoaded = everLoaded;
            this.staleCount = staleCount;
            this.overCapCount = overCapCount;
        }

        static Loaded initial(FenceRuleBounds bounds) {
            return new Loaded(Snapshot.EMPTY, bounds, FenceCatalog.EMPTY, Long.MIN_VALUE, false, 0L, 0L);
        }

        Loaded withRules(FenceRuleBounds b, FenceCatalog c) {
            return new Loaded(snapshot, b, c, lastGoodLoadMs, everLoaded, staleCount, overCapCount);
        }

        Loaded stale() {
            return new Loaded(snapshot, bounds, catalog, lastGoodLoadMs, everLoaded, staleCount + 1, overCapCount);
        }

        Loaded overCap() {
            return new Loaded(snapshot, bounds, catalog, lastGoodLoadMs, everLoaded, staleCount, overCapCount + 1);
        }

        Loaded good(Snapshot s, long nowMs) {
            return new Loaded(s, bounds, catalog, nowMs, true, staleCount, overCapCount);
        }
    }

    private static boolean isSchema2Active(Map<String, AttributeValue> item) {
        AttributeValue sv = item.get("schemaVersion");
        AttributeValue active = item.get("active");
        if (sv == null || active == null || !Boolean.TRUE.equals(active.bool())) return false;
        String raw = sv.n() != null ? sv.n() : sv.s();
        if (raw == null) return false;
        try {
            return Double.parseDouble(raw) == 2.0;
        } catch (NumberFormatException e) {
            return false;
        }
    }

    /** Paginated Scan following LastEvaluatedKey. */
    public static List<Map<String, AttributeValue>> scanAll(DynamoDbClient client, String tableName) {
        return EventRuleSource.scanAll(client, tableName);
    }

    // ── snapshot ──────────────────────────────────────────────────────────────

    public static final class Snapshot implements Serializable {
        private static final long serialVersionUID = 1L;
        static final Snapshot EMPTY = new Snapshot(-1L, List.of(), 0, List.of(), false);

        /** -1 before the first good load. */
        public final long loadedAtMs;
        /** Metric GeofenceRulesRefused; a fence refused whole counts all its rules. */
        public final int refusedRuleCount;
        public final List<FenceRefusal> refusals;
        /** The bounds this snapshot was parsed under held all five rule types. */
        public final boolean parsedWithAllRuleTypes;

        private final int size;
        private final HashMap<String, List<FenceRow>> byVehicle = new HashMap<>();
        private final HashMap<String, List<FenceRow>> byFleet = new HashMap<>();
        private final List<FenceRow> all;

        /**
         * True when this snapshot came from a good load less than {@link #STALE_LIMIT_MS} before {@code nowMs}
         * ({@link #EMPTY} never is). Security review f68-2 c1 W1: the engine gates on the snapshot it evaluates.
         */
        public boolean freshAt(long nowMs) {
            return loadedAtMs >= 0 && nowMs - loadedAtMs < STALE_LIMIT_MS;
        }

        /**
         * {@link #freshAt} and parsed under bounds holding all five rule types (security review f68-2 c2 W1: the
         * gate takes the bounds from the publish this snapshot came from, not only from the newest one).
         */
        public boolean evaluableAt(long nowMs) {
            return parsedWithAllRuleTypes && freshAt(nowMs);
        }

        Snapshot(long loadedAtMs, List<FenceRow> rows, int refusedRuleCount, List<FenceRefusal> refusals,
                 boolean parsedWithAllRuleTypes) {
            this.loadedAtMs = loadedAtMs;
            this.parsedWithAllRuleTypes = parsedWithAllRuleTypes;
            this.refusedRuleCount = refusedRuleCount;
            this.refusals = Collections.unmodifiableList(new ArrayList<>(refusals));
            this.size = rows.size();
            List<FenceRow> allRows = new ArrayList<>();
            for (FenceRow r : rows) {
                switch (r.scope) {
                    case VEHICLE: byVehicle.computeIfAbsent(r.vehicleId, k -> new ArrayList<>()).add(r); break;
                    case FLEET:   byFleet.computeIfAbsent(r.fleetId, k -> new ArrayList<>()).add(r); break;
                    default:      allRows.add(r); break;
                }
            }
            this.all = Collections.unmodifiableList(allRows);
        }

        /** Fences loaded. */
        public int size() { return size; }

        /** Scope VEHICLE rows naming the car. */
        public List<FenceRow> byVehicle(String vehicleId) {
            List<FenceRow> l = vehicleId == null ? null : byVehicle.get(vehicleId);
            return l == null ? List.of() : Collections.unmodifiableList(l);
        }

        /** Scope FLEET rows. */
        public List<FenceRow> byFleet(String fleetId) {
            List<FenceRow> l = fleetId == null ? null : byFleet.get(fleetId);
            return l == null ? List.of() : Collections.unmodifiableList(l);
        }

        /** Scope ALL rows. */
        public List<FenceRow> all() { return all; }

        /** Car + its fleet (nullable) + all, oldest first (tie: geofenceId), first MAX_FENCES_PER_CAR kept. */
        public Lookup lookup(String vehicleId, String fleetId) {
            List<FenceRow> union = new ArrayList<>(byVehicle(vehicleId));
            union.addAll(byFleet(fleetId));
            union.addAll(all);
            union.sort(Comparator.<FenceRow>comparingLong(r -> r.createdAtMs).thenComparing(r -> r.geofenceId));
            List<FenceRow> kept = new ArrayList<>();
            List<String> over = new ArrayList<>();
            for (FenceRow r : union) {
                if (kept.size() < MAX_FENCES_PER_CAR) kept.add(r);
                else over.add(r.geofenceId);
            }
            return new Lookup(kept, over);
        }
    }

    public static final class Lookup implements Serializable {
        private static final long serialVersionUID = 1L;
        public final List<FenceRow> fences;
        /** geofenceIds over the cap, oldest first. */
        public final List<String> notApplicable;

        Lookup(List<FenceRow> fences, List<String> notApplicable) {
            this.fences = Collections.unmodifiableList(new ArrayList<>(fences));
            this.notApplicable = Collections.unmodifiableList(new ArrayList<>(notApplicable));
        }
    }
}
