// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import java.io.BufferedReader;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collections;
import java.util.HashSet;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.Set;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

import software.amazon.awssdk.awscore.exception.AwsErrorDetails;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;
import software.amazon.awssdk.services.dynamodb.model.DynamoDbException;
import software.amazon.awssdk.services.dynamodb.model.GetItemRequest;
import software.amazon.awssdk.services.dynamodb.model.GetItemResponse;
import software.amazon.awssdk.services.dynamodb.model.QueryRequest;
import software.amazon.awssdk.services.dynamodb.model.QueryResponse;

/**
 * A DynamoDB fake that refuses what the real service refuses and a stub does not: a reserved word used bare in an
 * expression, and a {@code #name} placeholder with no entry in {@code expressionAttributeNames} (issue
 * 2026-12-14-ota-sync-timezone-reserved-word). GetItem and Query only; every other call fails the test.
 */
final class ReservedWordDdb implements DynamoDbClient {

    /** DynamoDB's reserved words, upper-case, from {@code ota/dynamodb-reserved-words.txt} (the AWS docs list). */
    static final Set<String> RESERVED = load();

    /** Expression syntax that is not an attribute name: functions (before "(") are skipped separately. */
    private static final Set<String> SYNTAX = new HashSet<>(Arrays.asList(
            "AND", "OR", "NOT", "IN", "BETWEEN", "SET", "REMOVE", "ADD", "DELETE"));

    private static final Pattern TOKEN = Pattern.compile("([#:]?)([A-Za-z_][A-Za-z0-9_]*)(\\s*\\()?");

    final List<GetItemRequest> gets = new ArrayList<>();
    final List<QueryRequest> queries = new ArrayList<>();
    Map<String, AttributeValue> item = Collections.emptyMap();
    List<Map<String, AttributeValue>> items = Collections.emptyList();

    private static Set<String> load() {
        Set<String> out = new HashSet<>();
        InputStream in = ReservedWordDdb.class.getResourceAsStream("/ota/dynamodb-reserved-words.txt");
        if (in == null) {
            throw new IllegalStateException("ota/dynamodb-reserved-words.txt missing from test resources");
        }
        try (BufferedReader r = new BufferedReader(new InputStreamReader(in, StandardCharsets.UTF_8))) {
            String line;
            while ((line = r.readLine()) != null) {
                line = line.trim();
                if (!line.isEmpty() && !line.startsWith("#")) {
                    out.add(line.toUpperCase(Locale.ROOT));
                }
            }
        } catch (java.io.IOException e) {
            throw new IllegalStateException(e);
        }
        if (out.size() < 500 || !out.contains("TIMEZONE") || !out.contains("STATE")) {
            throw new IllegalStateException("reserved-word list looks truncated: " + out.size());
        }
        return out;
    }

    /**
     * Throws the service's {@code ValidationException} when {@code expr} uses a reserved word bare, or names a
     * {@code #placeholder} that {@code names} does not define. Null or empty {@code expr} passes.
     */
    static void check(String kind, String expr, Map<String, String> names) {
        if (expr == null || expr.isEmpty()) {
            return;
        }
        Matcher m = TOKEN.matcher(expr);
        while (m.find()) {
            String prefix = m.group(1);
            String word = m.group(2);
            if (prefix.equals(":")) {
                continue;
            }
            if (prefix.equals("#")) {
                if (names == null || !names.containsKey("#" + word)) {
                    throw validation("Invalid " + kind + ": An expression attribute name used in the document path "
                            + "is not defined; attribute name: #" + word);
                }
                continue;
            }
            if (m.group(3) != null || SYNTAX.contains(word.toUpperCase(Locale.ROOT))) {
                continue;   // a function call such as begins_with( or a clause keyword
            }
            if (RESERVED.contains(word.toUpperCase(Locale.ROOT))) {
                throw validation("Invalid " + kind + ": Attribute name is a reserved keyword; reserved keyword: "
                        + word);
            }
        }
    }

    private static DynamoDbException validation(String message) {
        return (DynamoDbException) DynamoDbException.builder().message(message).statusCode(400)
                .awsErrorDetails(AwsErrorDetails.builder().errorCode("ValidationException").errorMessage(message)
                        .build())
                .build();
    }

    @Override
    public GetItemResponse getItem(GetItemRequest r) {
        check("ProjectionExpression", r.projectionExpression(), r.expressionAttributeNames());
        gets.add(r);
        return GetItemResponse.builder().item(item).build();
    }

    @Override
    public QueryResponse query(QueryRequest r) {
        check("KeyConditionExpression", r.keyConditionExpression(), r.expressionAttributeNames());
        check("FilterExpression", r.filterExpression(), r.expressionAttributeNames());
        check("ProjectionExpression", r.projectionExpression(), r.expressionAttributeNames());
        queries.add(r);
        return QueryResponse.builder().items(items).count(items.size()).build();
    }

    @Override
    public software.amazon.awssdk.services.dynamodb.paginators.QueryIterable queryPaginator(QueryRequest r) {
        return new software.amazon.awssdk.services.dynamodb.paginators.QueryIterable(this, r);
    }

    @Override
    public String serviceName() {
        return "dynamodb";
    }

    @Override
    public void close() {
    }
}
