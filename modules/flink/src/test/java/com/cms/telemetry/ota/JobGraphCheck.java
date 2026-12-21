// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import java.lang.reflect.Field;
import java.lang.reflect.Method;
import java.util.List;

import org.apache.flink.runtime.jobgraph.JobGraph;

/**
 * Calls the package-private {@code com.cms.telemetry.JobGraphHarness.check} (serialize the JobGraph, then deserialize
 * what the JobManager and TaskManagers deserialize at start) from the OTA package, and returns the operator names.
 */
final class JobGraphCheck {

    private JobGraphCheck() {
    }

    @SuppressWarnings("unchecked")
    static List<String> checkAndListOperators(JobGraph jobGraph) throws Exception {
        Class<?> harness = Class.forName("com.cms.telemetry.JobGraphHarness");
        Method check = harness.getDeclaredMethod("check", JobGraph.class);
        check.setAccessible(true);
        Object started;
        try {
            started = check.invoke(null, jobGraph);
        } catch (java.lang.reflect.InvocationTargetException e) {
            if (e.getCause() instanceof Exception) {
                throw (Exception) e.getCause();
            }
            throw e;
        }
        Field names = started.getClass().getDeclaredField("operatorNames");
        names.setAccessible(true);
        return (List<String>) names.get(started);
    }
}
