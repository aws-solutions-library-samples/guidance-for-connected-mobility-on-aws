package com.cms.telemetry;

import software.amazon.awssdk.services.dynamodb.model.AttributeValue;

import java.util.List;
import java.util.Map;

/**
 * Where {@link CampaignSyncProcessor} records sync status (spec 2026-12-01-fwe-campaign-sync-correctness D7).
 * The processor decides WHEN to write (on a change, or a heartbeat); the sink decides HOW (DynamoDB conditional
 * updates in {@code DynamoSyncStatusSink}; an in-memory fake in tests).
 *
 * <p>Every value a sink writes or logs that came from a row, a check-in or an upload goes through
 * {@link CampaignSchemeValidator#sanitize}. A sink never creates a row: every write is conditional on the campaign
 * row still existing, and a row deleted meanwhile is skipped silently.
 */
public interface SyncStatusSink {

    /**
     * Per-car status for one campaign row. A row targeting {@code vehicle:{vin}} stores the fields at the top level
     * ({@code syncStatus}, {@code syncReason}, {@code carSyncId}, {@code carSyncSince}, {@code lastCheckinAt},
     * {@code lastSyncedAt}, {@code undecodableSignals}, {@code duplicateSignals}); an {@code all} row stores the same
     * fields in the map attribute {@code carSync.{vin}}.
     *
     * @param row           the campaign row as read (needs {@code campaignId} and {@code targetArn})
     * @param vin           the car's VIN
     * @param state         the reconciled state for this car
     * @param lastCheckinAt epoch ms of the check-in that produced {@code state}
     * @param undecodable   signals the car's manifest can't decode (may be empty)
     * @param duplicates    signal IDs the row lists more than once (may be empty)
     */
    /**
     * @return {@code true} if the write succeeded (or the row was already gone);
     *         {@code false} on a transient error (processor should retry next check-in)
     */
    boolean writeCarStatus(Map<String, AttributeValue> row, String vin, CheckinReconciler.CarState state,
                           long lastCheckinAt, List<Integer> undecodable, List<Integer> duplicates);

    /**
     * Per-car status write including per-model manifest context (spec D6).
     * Default implementation delegates to the 6-arg overload for backward compatibility.
     *
     * @param ctx  manifest context for this car (model name, decoder sync ID, fallback reason)
     */
    default boolean writeCarStatus(Map<String, AttributeValue> row, String vin,
                                   CheckinReconciler.CarState state, long lastCheckinAt,
                                   List<Integer> undecodable, List<Integer> duplicates,
                                   CarManifestContext ctx) {
        return writeCarStatus(row, vin, state, lastCheckinAt, undecodable, duplicates);
    }

    /**
     * The row's current scheme sync ID changed (an edit, or a new manifest version). Stores {@code syncId},
     * {@code syncIdSince = now}, and prepends the previous {@code {syncId, since, until}} to {@code previousSyncIds}
     * (kept to the 10 newest).
     *
     * @param row       the campaign row as read (its stored {@code syncId}/{@code syncIdSince}/{@code previousSyncIds}
     *                  are the previous values; may be absent)
     * @param newSyncId the scheme sync ID the processor now sends for this row
     * @param now       epoch ms
     */
    /**
     * @return {@code true} if the write succeeded (or the row was already gone);
     *         {@code false} on a transient error (processor should retry next check-in)
     */
    boolean writeRowSyncId(Map<String, AttributeValue> row, String newSyncId, long now);

    /**
     * Per-model variant: records the scheme sync ID for a specific decoder manifest base.
     * For {@code all} rows, writes {@code syncIdByManifest.{manifestBase}} = {syncId, since};
     * top-level {@code syncId}/{@code syncIdSince} are updated only when {@code manifestBase}
     * equals the baseline (decisions 2026-12-03 16:00Z).
     * For per-vehicle rows, delegates to the 3-arg overload (top-level syncId always).
     * Default delegates to the 3-arg overload for backward compatibility.
     */
    default boolean writeRowSyncId(Map<String, AttributeValue> row, String manifestBase,
                                   String newSyncId, long now) {
        return writeRowSyncId(row, newSyncId, now);
    }
}
