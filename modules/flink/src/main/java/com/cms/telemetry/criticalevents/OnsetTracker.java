// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import java.io.Serializable;

/**
 * Per car state of a {@code once_per_onset_of} latch (stage 2b, security g6 c1 W1). One tracker per car and
 * {@link CriticalEventEngine#onsetKey onset key} ({@code alert_group} and signal ID), shared by every row of the group,
 * so {@code crash_stopped} and {@code crash_silent} alert once per crash latch between them. Pure Java, a Flink POJO
 * (public no-arg constructor, public fields), like {@link AbsenceTracker}.
 *
 * <p>The onset is the car time of the signal's 0 → 1 edge, or of the first TRUE reading when no onset is known (no
 * reading yet, or after {@link #reset}). Once a notified episode of the group has opened for an onset, a later open of
 * any row of the group for the same onset is suppressed after the first notified episode's expiry time has passed
 * ({@link #suppresses}): until then a sibling row may still open (AVX speaks a status update for an OPEN group), after
 * it nothing re-sends the directive. A CLEARED episode of the group resets the tracker.
 *
 * <p>The caller applies only readings dated no later than {@code now + FUTURE_TOLERANCE_MS} (review b6 c1 W1): one
 * future-dated reading would set {@link #lastCarMs} ahead of every real reading, so the tracker would miss the latch
 * going 0 and the next real crash would count as the alerted onset.
 */
public final class OnsetTracker implements Serializable {
    private static final long serialVersionUID = 1L;

    /** Last applied reading: -1 none yet, 0 FALSE, 1 TRUE. */
    public int lastValue = -1;
    /** Car time of the last applied in-order reading; an older 1 is ignored, an older 0 see {@link #onReading}. */
    public long lastCarMs = -1L;
    /** Car time of the latest 0 applied in any order (in-order or older than {@link #lastCarMs}), or -1. */
    public long maxZeroCarMs = -1L;
    /** Car time of the current onset, or -1 when none. */
    public long onsetCarMs = -1L;
    /** The onset a notified episode of the group was opened for, or -1. */
    public long alertedOnsetCarMs = -1L;
    /** Processing-time expiry of the first notified episode for {@link #alertedOnsetCarMs}. */
    public long alertedUntilMs = -1L;
    /** The onset {@link #suppressedRows} refers to, or -1. */
    public long suppressedOnsetCarMs = -1L;
    /** Event ids ({@code |id|} each) whose open was already counted as suppressed for {@link #suppressedOnsetCarMs}. */
    public String suppressedRows = "";
    /**
     * The onset key's configuration ({@link RuleSource.Snapshot#onsetFingerprints}) when {@link #alertedOnsetCarMs}
     * was marked, or "" (security g6 c3 W1 (b)): a mark made under another configuration doesn't suppress.
     */
    public String alertedFingerprint = "";
    /**
     * The suppressed matches of {@link #suppressedOnsetCarMs} (T7.1c, decision 157), one per row:
     * {@code |eventId,matchCarMs,n|} each, {@code matchCarMs} the car time of the reading that matched (a condition
     * row's completing reading, an absence row's arming reading), {@code n} 1 when the match's record was in order
     * (D3; always 1 for an absence row), else 0. Freshness is not stored: a re-run judges it then (review t71cd c1
     * W1). Read when the late-0 rule moves the onset ({@link #takeRefires}). At most
     * {@link #MAX_SUPPRESSED_MATCHES} entries.
     */
    public String suppressedMatches = "";

    /** Bound on {@link #suppressedMatches} entries (rows of one group; the seeded crash group has 2). */
    static final int MAX_SUPPRESSED_MATCHES = 16;

    /** A suppressed match to re-run after the late-0 rule moved the onset ({@link #takeRefires}). */
    public static final class Refire {
        public final String eventId;
        public final long matchCarMs;
        /** The match's record was in order (D3); freshness is judged at the re-run. */
        public final boolean inOrder;

        Refire(String eventId, long matchCarMs, boolean inOrder) {
            this.eventId = eventId;
            this.matchCarMs = matchCarMs;
            this.inOrder = inOrder;
        }
    }

    public OnsetTracker() {}

    /**
     * Applies one valid reading of the latch signal. A 1 older than the last applied reading is ignored; an older 0
     * is kept in {@link #maxZeroCarMs} and, when dated after the current onset with the latch at 1, starts a new
     * onset at {@link #lastCarMs} (review b6 c3 W1).
     *
     * @return true when the tracker changed (the caller writes it back). A newer reading always changes
     *         {@link #lastCarMs}, which the ordering check needs; a repeat of the last reading changes nothing.
     */
    public boolean onReading(double value, long carTimeMs) {
        int v = value != 0.0 ? 1 : 0;
        if (carTimeMs < lastCarMs) {
            // Out of order. A 1 never moves the onset. A 0 dated after the current onset proves the latch was
            // released after it, whatever order it arrived in (review b6 c3 W1): the 1s already applied after that 0
            // are a new onset, so a crash whose 1s arrived before the reset's 0s is not taken for the alerted one.
            if (v == 1) return false;
            boolean changed = false;
            if (carTimeMs > maxZeroCarMs) {
                maxZeroCarMs = carTimeMs;
                changed = true;
            }
            if (lastValue == 1 && onsetCarMs >= 0 && carTimeMs > onsetCarMs) {
                onsetCarMs = lastCarMs; // the latest applied 1, the earliest known 1 after that 0
                changed = true;
            }
            return changed;
        }
        if (v == 0 && carTimeMs > maxZeroCarMs) maxZeroCarMs = carTimeMs;
        long onset = onsetCarMs;
        if (v == 1 && lastValue != 1) onset = carTimeMs; // 0 -> 1 edge, or first TRUE with no onset known
        if (v == lastValue && carTimeMs == lastCarMs && onset == onsetCarMs) return false;
        onsetCarMs = onset;
        lastValue = v;
        lastCarMs = carTimeMs;
        return true;
    }

    /**
     * True when the current onset was already alerted, that alert's episode is past its expiry time, and no 0 dated
     * after the alerted onset has been seen (in any order).
     */
    public boolean suppresses(long nowMs) {
        // The maxZeroCarMs term is load-bearing since B14 (security g6 c6 S2): a row may open on a latch value the
        // tracker ignores (e.g. condition >= 1, reading 2), and only a later-seen 0 then keeps the old mark from
        // suppressing it. Not reachable with the seeded == 1 rows.
        return onsetCarMs >= 0 && alertedOnsetCarMs == onsetCarMs && nowMs > alertedUntilMs
                && maxZeroCarMs <= alertedOnsetCarMs;
    }

    /**
     * Notes a suppressed open of row {@code eventId} for the current onset.
     *
     * @return true the first time for this (onset, row); the caller counts it and writes the tracker back
     */
    public boolean noteSuppressed(String eventId) {
        if (suppressedOnsetCarMs != onsetCarMs || suppressedRows == null) {
            suppressedOnsetCarMs = onsetCarMs;
            suppressedRows = "";
            suppressedMatches = "";
        }
        String tag = "|" + eventId + "|";
        if (suppressedRows.contains(tag)) return false;
        suppressedRows = suppressedRows + tag;
        return true;
    }

    /**
     * Records row {@code eventId}'s suppressed match for the current onset (after {@link #noteSuppressed}): the car
     * time of the matching reading and whether its record was in order. One entry per row; an in-order entry is not
     * replaced by an out-of-order one, otherwise the later match replaces the earlier. An id containing {@code |} or
     * {@code ,} is not recorded (the encoding's separators), nor a new row past {@link #MAX_SUPPRESSED_MATCHES}.
     *
     * @return true when the tracker changed (the caller writes it back)
     */
    public boolean noteSuppressedMatch(String eventId, long matchCarMs, boolean inOrder) {
        if (eventId == null || eventId.indexOf('|') >= 0 || eventId.indexOf(',') >= 0) return false;
        if (suppressedOnsetCarMs != onsetCarMs) return false; // noteSuppressed not called for this onset
        if (suppressedMatches == null) suppressedMatches = "";
        String prefix = "|" + eventId + ",";
        String entry = prefix + matchCarMs + "," + (inOrder ? 1 : 0) + "|";
        int at = suppressedMatches.indexOf(prefix);
        if (at < 0) {
            if (countEntries() >= MAX_SUPPRESSED_MATCHES) return false;
            suppressedMatches = suppressedMatches + entry;
            return true;
        }
        int end = suppressedMatches.indexOf('|', at + 1) + 1;
        String old = suppressedMatches.substring(at, end);
        if (old.equals(entry) || (old.endsWith(",1|") && !inOrder)) return false;
        suppressedMatches = suppressedMatches.substring(0, at) + entry + suppressedMatches.substring(end);
        return true;
    }

    private int countEntries() {
        int n = 0;
        for (int i = 0; i < suppressedMatches.length(); i++) if (suppressedMatches.charAt(i) == ',') n++;
        return n / 2;
    }

    /**
     * After {@link #onReading}: when that reading was a late 0 that moved the onset away from the alerted one
     * ({@code onsetBefore}, the onset before the call), returns the suppressed matches of the old onset whose
     * matching reading is dated after the latest 0 (those readings belong to the new onset; earlier ones were the old
     * latch, held) and drops every recorded match, so none is re-run twice. Otherwise an empty list and no change.
     * The caller writes the tracker back (onReading returned true: the onset moved).
     */
    public java.util.List<Refire> takeRefires(long onsetBefore) {
        java.util.List<Refire> out = new java.util.ArrayList<>();
        if (onsetBefore < 0 || onsetCarMs == onsetBefore || alertedOnsetCarMs != onsetBefore
                || suppressedOnsetCarMs != onsetBefore || suppressedMatches == null || suppressedMatches.isEmpty()) {
            return out;
        }
        for (String part : suppressedMatches.split("\\|")) {
            if (part.isEmpty()) continue;
            String[] f = part.split(",");
            if (f.length != 3) continue;
            long carMs;
            try { carMs = Long.parseLong(f[1]); } catch (NumberFormatException e) { continue; }
            if (carMs > maxZeroCarMs) out.add(new Refire(f[0], carMs, "1".equals(f[2])));
        }
        suppressedMatches = "";
        return out;
    }

    /**
     * Records a notified episode for the current onset; the first one for an onset fixes the window.
     *
     * @return true when the tracker changed (the caller writes it back)
     */
    public boolean markAlerted(long expiresAtMs, String fingerprint) {
        if (onsetCarMs < 0 || alertedOnsetCarMs == onsetCarMs) return false;
        alertedOnsetCarMs = onsetCarMs;
        alertedUntilMs = expiresAtMs;
        alertedFingerprint = fingerprint;
        return true;
    }

    /**
     * True when the alerted mark was made under {@code fingerprint}, the key's current configuration (security g6 c3
     * W1 (b)). Gaps need no check here (c4 W1, c5 W1): while any row declares the key, every latch reading of exactly
     * 0 or 1 reaches the tracker whatever the rows' bounds, and a car's tracker of a key no row declares is deleted
     * on its next record. So the tracker misses no 0 or 1 reading of a key it still holds; other values (outside the
     * {@code bool} latch's domain) are ignored, as they can neither start nor end an onset.
     */
    public boolean markValid(String fingerprint) {
        return fingerprint != null && fingerprint.equals(alertedFingerprint);
    }

    /**
     * A stale tracker (its mark is from another configuration): drop the alerted mark and the onset, so it doesn't
     * suppress (security g6 c3 W1). A latch held at the last reading becomes a new onset at that reading, so the
     * alert this allows can be marked and doesn't re-send.
     */
    public void restartOnset() {
        boolean held = lastValue == 1 && lastCarMs >= 0;
        reset();
        if (held) {
            lastValue = 1;
            onsetCarMs = lastCarMs;
        }
    }

    /** A CLEARED episode of the group: the next TRUE reading starts a new onset. */
    public void reset() {
        lastValue = -1;
        maxZeroCarMs = -1L;
        onsetCarMs = -1L;
        alertedOnsetCarMs = -1L;
        alertedUntilMs = -1L;
        suppressedOnsetCarMs = -1L;
        suppressedRows = "";
        suppressedMatches = "";
        alertedFingerprint = "";
    }
}
