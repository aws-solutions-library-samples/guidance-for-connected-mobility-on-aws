// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.concurrent.atomic.AtomicLong;

import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.BatchExecuteStatementRequest;
import software.amazon.awssdk.services.dynamodb.model.BatchExecuteStatementResponse;
import software.amazon.awssdk.services.dynamodb.model.BatchWriteItemRequest;
import software.amazon.awssdk.services.dynamodb.model.BatchWriteItemResponse;
import software.amazon.awssdk.services.dynamodb.model.ConditionalCheckFailedException;
import software.amazon.awssdk.services.dynamodb.model.DeleteItemRequest;
import software.amazon.awssdk.services.dynamodb.model.DeleteItemResponse;
import software.amazon.awssdk.services.dynamodb.model.ExecuteStatementRequest;
import software.amazon.awssdk.services.dynamodb.model.ExecuteStatementResponse;
import software.amazon.awssdk.services.dynamodb.model.ExecuteTransactionRequest;
import software.amazon.awssdk.services.dynamodb.model.ExecuteTransactionResponse;
import software.amazon.awssdk.services.dynamodb.model.GetItemRequest;
import software.amazon.awssdk.services.dynamodb.model.GetItemResponse;
import software.amazon.awssdk.services.dynamodb.model.PutItemRequest;
import software.amazon.awssdk.services.dynamodb.model.PutItemResponse;
import software.amazon.awssdk.services.dynamodb.model.TransactWriteItemsRequest;
import software.amazon.awssdk.services.dynamodb.model.TransactWriteItemsResponse;
import software.amazon.awssdk.services.dynamodb.model.UpdateItemRequest;
import software.amazon.awssdk.services.dynamodb.model.UpdateItemResponse;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;

/**
 * Campaigns-table fake for the OTA status tests. Records every UpdateItem with the fake clock's reading when the write
 * committed; every other write API fails the test, because D29 grants OtaStatusProcessor UpdateItem only.
 */
final class FakeCampaignTable implements DynamoDbClient {

    /** One committed UpdateItem and the clock value at commit. */
    static final class Write {
        final UpdateItemRequest request;
        final long committedAtMs;

        Write(UpdateItemRequest request, long committedAtMs) {
            this.request = request;
            this.committedAtMs = committedAtMs;
        }
    }

    final AtomicLong clock;
    final List<Write> writes = new ArrayList<>();
    final List<UpdateItemRequest> attempted = new ArrayList<>();
    /** When true, every UpdateItem fails its condition (the row is not RUNNING). */
    boolean conditionFails;
    /** What GetItem returns (the campaign row); empty = a row without thresholds, so job parameters apply. */
    final Map<String, AttributeValue> row = new HashMap<>();
    final List<GetItemRequest> reads = new ArrayList<>();

    FakeCampaignTable(AtomicLong clock) {
        this.clock = clock;
    }

    @Override
    public UpdateItemResponse updateItem(UpdateItemRequest request) {
        attempted.add(request);
        if (conditionFails) {
            throw ConditionalCheckFailedException.builder().message("The conditional request failed").build();
        }
        long at = clock.getAndAdd(1);
        writes.add(new Write(request, at));
        return UpdateItemResponse.builder().build();
    }

    @Override
    public GetItemResponse getItem(GetItemRequest request) {
        reads.add(request);
        return GetItemResponse.builder().item(new HashMap<>(row)).build();
    }

    @Override
    public PutItemResponse putItem(PutItemRequest request) {
        throw new AssertionError("D29: OtaStatusProcessor may not PutItem");
    }

    @Override
    public DeleteItemResponse deleteItem(DeleteItemRequest request) {
        throw new AssertionError("D29: OtaStatusProcessor may not DeleteItem");
    }

    @Override
    public BatchWriteItemResponse batchWriteItem(BatchWriteItemRequest request) {
        throw new AssertionError("D29: OtaStatusProcessor may not BatchWriteItem");
    }

    @Override
    public TransactWriteItemsResponse transactWriteItems(TransactWriteItemsRequest request) {
        throw new AssertionError("D29: OtaStatusProcessor may not TransactWriteItems");
    }

    @Override
    public ExecuteStatementResponse executeStatement(ExecuteStatementRequest request) {
        throw new AssertionError("D29: OtaStatusProcessor may not use PartiQL");
    }

    @Override
    public BatchExecuteStatementResponse batchExecuteStatement(BatchExecuteStatementRequest request) {
        throw new AssertionError("D29: OtaStatusProcessor may not use PartiQL");
    }

    @Override
    public ExecuteTransactionResponse executeTransaction(ExecuteTransactionRequest request) {
        throw new AssertionError("D29: OtaStatusProcessor may not use PartiQL");
    }

    @Override
    public String serviceName() {
        return "dynamodb";
    }

    @Override
    public void close() {
    }
}
