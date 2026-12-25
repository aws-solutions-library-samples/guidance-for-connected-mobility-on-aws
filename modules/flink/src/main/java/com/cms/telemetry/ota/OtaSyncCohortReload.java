// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import java.io.Serializable;
import java.util.Map;

import org.apache.flink.api.common.functions.RichFlatMapFunction;
import org.apache.flink.configuration.Configuration;
import org.apache.flink.util.Collector;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;

import com.cms.telemetry.ota.OtaSyncRecords.Broadcast;
import com.cms.telemetry.ota.OtaSyncRecords.CampaignRow;
import com.cms.telemetry.ota.OtaSyncRecords.Control;

import software.amazon.awssdk.regions.Region;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;
import software.amazon.awssdk.services.dynamodb.model.GetItemRequest;
import software.amazon.awssdk.services.s3.S3Client;

/**
 * Applies {@code CohortUpdated} on the record (spec "Flink apps", cohort paragraph): passes every control element
 * through and, for a {@code CohortUpdated}, reloads the campaign row and its S3 assignment and emits the row right
 * after it, so late joiners are in the cohort without waiting for the 30 s refresh. A campaign that is not RUNNING or
 * does not set {@code includeLateJoiners} emits nothing extra (its cohort stays frozen). A failed reload is logged; the
 * refresh source remains the backstop.
 */
public class OtaSyncCohortReload extends RichFlatMapFunction<Broadcast, Broadcast> {

    private static final long serialVersionUID = 1L;
    private static final Logger LOG = LoggerFactory.getLogger(OtaSyncCohortReload.class);

    /** Loads a RUNNING campaign's row with its assignment; null when the campaign is absent or not RUNNING. */
    public interface Loader extends Serializable {
        CampaignRow loadRunning(String campaignId) throws Exception;
    }

    private final String campaignsTable;
    private final String assignmentsBucket;
    private final String region;
    private final long defaultSignalFreshnessMs;
    private final Loader injected;

    private transient Loader loader;
    private transient DynamoDbClient ddb;
    private transient S3Client s3;
    private transient OtaMetrics metrics;

    public OtaSyncCohortReload(String campaignsTable, String assignmentsBucket, String region,
            long defaultSignalFreshnessMs) {
        if (campaignsTable == null || campaignsTable.isEmpty()) {
            throw new IllegalArgumentException("ota.campaigns.table is empty");
        }
        this.campaignsTable = campaignsTable;
        this.assignmentsBucket = assignmentsBucket == null ? "" : assignmentsBucket;
        this.region = region;
        this.defaultSignalFreshnessMs = defaultSignalFreshnessMs;
        this.injected = null;
    }

    /** Test seam: uses {@code loader} instead of DynamoDB and S3. */
    OtaSyncCohortReload(Loader loader) {
        this.campaignsTable = "";
        this.assignmentsBucket = "";
        this.region = "";
        this.defaultSignalFreshnessMs = 0L;
        this.injected = java.util.Objects.requireNonNull(loader, "loader");
        this.loader = loader;
    }

    @Override
    public void open(Configuration parameters) throws Exception {
        super.open(parameters);
        if (injected != null) {
            loader = injected;
            return;
        }
        if (assignmentsBucket.isEmpty()) {
            throw new IllegalStateException("ota.assignments.bucket is empty");
        }
        ddb = DynamoDbClient.builder().region(Region.of(region)).build();
        s3 = S3Client.builder().region(Region.of(region)).build();
        metrics = new OtaSyncMetrics.Flink(getRuntimeContext().getMetricGroup());
        loader = this::loadFromAws;
    }

    private CampaignRow loadFromAws(String campaignId) throws Exception {
        Map<String, AttributeValue> item = ddb.getItem(GetItemRequest.builder()
                .tableName(campaignsTable)
                .key(Map.of("campaignId", AttributeValue.builder().s(campaignId).build()))
                .consistentRead(true)
                .build()).item();
        if (item == null || item.isEmpty() || item.get("status") == null
                || !"RUNNING".equals(item.get("status").s())) {
            return null;
        }
        return OtaSyncCampaignSource.loadRow(item, s3, assignmentsBucket, defaultSignalFreshnessMs, metrics);
    }

    @Override
    public void flatMap(Broadcast b, Collector<Broadcast> out) {
        out.collect(b);
        Broadcast reloaded = reload(b);
        if (reloaded != null) {
            out.collect(reloaded);
        }
    }

    /** The reloaded row for a {@code CohortUpdated} of a RUNNING late-joiner campaign, else null. */
    Broadcast reload(Broadcast b) {
        Control c = b.control;
        if (c == null || !Control.COHORT_UPDATED.equals(c.type)) {
            return null;
        }
        try {
            CampaignRow row = loader.loadRunning(c.campaignId);
            if (row == null || !row.includeLateJoiners) {
                return null;
            }
            return Broadcast.of(row);
        } catch (Exception e) {
            LOG.warn("OTA cohort reload failed campaign={}: {}", c.campaignId, e.getMessage());
            return null;
        }
    }

    @Override
    public void close() throws Exception {
        if (ddb != null) {
            ddb.close();
        }
        if (s3 != null) {
            s3.close();
        }
        super.close();
    }
}
