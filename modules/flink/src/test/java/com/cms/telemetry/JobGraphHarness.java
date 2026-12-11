// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry;

import java.util.ArrayList;
import java.util.Collections;
import java.util.List;

import org.apache.flink.api.common.JobExecutionResult;
import org.apache.flink.api.common.functions.Function;
import org.apache.flink.configuration.Configuration;
import org.apache.flink.runtime.jobgraph.JobGraph;
import org.apache.flink.runtime.jobgraph.JobVertex;
import org.apache.flink.runtime.operators.coordination.OperatorCoordinator;
import org.apache.flink.streaming.api.environment.LocalStreamEnvironment;
import org.apache.flink.streaming.api.graph.StreamConfig;
import org.apache.flink.streaming.api.graph.StreamGraph;
import org.apache.flink.streaming.api.operators.SimpleUdfStreamOperatorFactory;
import org.apache.flink.streaming.api.operators.StreamOperatorFactory;
import org.apache.flink.util.InstantiationUtil;
import org.apache.flink.util.SerializedValue;

/**
 * Runs the checks Flink runs on a job before and when it starts, without running it (FWE parity 2b, review g8c W1).
 *
 * <p>{@link #check(JobGraph)}: serialize the JobGraph as the client does on submit, then do what the JobManager and each
 * TaskManager do at start: deserialize every vertex's operator coordinator providers and every chained operator
 * factory with the user-code class loader. A field that serializes but can't be deserialized passes the client side and
 * fails only here, as a task restart loop on Managed Flink while the app reports RUNNING. The deserialized user
 * functions are returned so a test can read back the settings a TaskManager would run with.
 *
 * <p>{@link #runMain(JobMain)}: for apps whose job is built inside {@code execute(args)} (no separate build method), swap
 * the context environment for a local one whose {@code execute} calls {@link #check} and stops with {@link Built}.
 */
final class JobGraphHarness {

    private JobGraphHarness() {
    }

    /** What the started job would run: vertex count, chained operator names, and the deserialized user functions. */
    static final class Started {
        final int vertices;
        final List<String> operatorNames;
        final List<Function> userFunctions;

        Started(int vertices, List<String> operatorNames, List<Function> userFunctions) {
            this.vertices = vertices;
            this.operatorNames = Collections.unmodifiableList(operatorNames);
            this.userFunctions = Collections.unmodifiableList(userFunctions);
        }

        /** The one deserialized user function of {@code type}; fails if there are none or several. */
        <T> T only(Class<T> type) {
            T found = null;
            for (Function f : userFunctions) {
                if (type.isInstance(f)) {
                    if (found != null) {
                        throw new AssertionError("more than one " + type.getSimpleName() + " in the job");
                    }
                    found = type.cast(f);
                }
            }
            if (found == null) {
                throw new AssertionError("no " + type.getSimpleName() + " in the job; functions: " + userFunctions);
            }
            return found;
        }
    }

    /** Serializes {@code jobGraph}, then deserializes what the JobManager and TaskManagers deserialize at start. */
    static Started check(JobGraph jobGraph) throws Exception {
        InstantiationUtil.serializeObject(jobGraph);
        ClassLoader cl = JobGraphHarness.class.getClassLoader();
        List<String> names = new ArrayList<>();
        List<Function> functions = new ArrayList<>();
        for (JobVertex v : jobGraph.getVertices()) {
            for (SerializedValue<OperatorCoordinator.Provider> p : v.getOperatorCoordinators()) {
                p.deserializeValue(cl);
            }
            StreamConfig head = new StreamConfig(v.getConfiguration());
            for (StreamConfig c : head.getTransitiveChainedTaskConfigsWithSelf(cl).values()) {
                StreamOperatorFactory<?> factory = c.getStreamOperatorFactory(cl);
                names.add(c.getOperatorName());
                if (factory instanceof SimpleUdfStreamOperatorFactory) {
                    functions.add(((SimpleUdfStreamOperatorFactory<?>) factory).getUserFunction());
                }
            }
        }
        return new Started(jobGraph.getNumberOfVertices(), names, functions);
    }

    /** Thrown by {@link CapturingEnv#execute} once the job has been checked. */
    static final class Built extends RuntimeException {
        private static final long serialVersionUID = 1L;
        final transient Started started;

        Built(Started started) {
            super("job checked: " + started.vertices + " vertices, operators " + started.operatorNames);
            this.started = started;
        }
    }

    /** A LocalStreamEnvironment (the apps read their parameters from args in local runs) that checks and stops. */
    static final class CapturingEnv extends LocalStreamEnvironment {
        CapturingEnv() {
            super(new Configuration());
        }

        @Override
        public JobExecutionResult execute(StreamGraph streamGraph) throws Exception {
            throw new Built(check(streamGraph.getJobGraph()));
        }

        static void install() {
            // Built before the factory is installed: LocalStreamEnvironment's constructor refuses to run while a
            // context environment is set.
            CapturingEnv env = new CapturingEnv();
            initializeContextEnvironment(conf -> env);
        }

        static void reset() {
            resetContextEnvironment();
        }
    }

    interface JobMain {
        void run() throws Exception;
    }

    /** Runs {@code main} up to its {@code env.execute}, checks the job and returns what it would start. */
    static Started runMain(JobMain main) throws Exception {
        CapturingEnv.install();
        try {
            main.run();
            throw new AssertionError("execute(args) returned without reaching env.execute");
        } catch (Built built) {
            return built.started;
        } finally {
            CapturingEnv.reset();
        }
    }
}
