// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import static org.junit.Assert.assertEquals;

import java.util.ArrayList;
import java.util.Arrays;
import java.util.Comparator;
import java.util.List;

import org.apache.flink.streaming.api.environment.StreamExecutionEnvironment;
import org.apache.flink.streaming.api.graph.StreamGraph;
import org.apache.flink.streaming.api.graph.StreamNode;
import org.junit.Test;

/** Pins the OTA status job's operator uids and names in StreamGraph order (savepoint compatibility, R4). */
public class OtaStatusUidTest {

    private static final List<String> EXPECTED = Arrays.asList(
            "ota-status-status-source|Source: OTA Status Source",
            "ota-status-critical-source|Source: OTA Critical Events Source",
            "ota-status-critical-parser|OTA Critical Events Parser",
            "ota-status-control-source|Source: OTA Control Source",
            "ota-status-control-parser|OTA Control Parser",
            "ota-status-vehicle-status|OTA Vehicle Status",
            "ota-status-wave-health|OTA Wave Health",
            "ota-status-control-publisher|OTA Control Publisher: Writer",
            "Sink Committer: ota-status-control-publisher|OTA Control Publisher: Committer");

    @Test
    public void operatorUidsAndNamesArePinnedInOrder() {
        StreamExecutionEnvironment env = StreamExecutionEnvironment.getExecutionEnvironment();
        OtaStatusProcessor.buildJob(env, OtaStatusJobGraphTest.stagingLikeParams());
        StreamGraph graph = env.getStreamGraph();
        List<StreamNode> nodes = new ArrayList<>(graph.getStreamNodes());
        nodes.sort(Comparator.comparingInt(StreamNode::getId));
        List<String> actual = new ArrayList<>();
        for (StreamNode n : nodes) {
            actual.add(n.getTransformationUID() + "|" + n.getOperatorName());
        }
        assertEquals(EXPECTED, actual);
        List<String> uids = new ArrayList<>();
        for (String e : EXPECTED) {
            String uid = e.substring(0, e.indexOf('|'));
            if (OtaStatusProcessor.OPERATOR_UIDS.contains(uid)) {
                uids.add(uid);
            }
        }
        assertEquals("OPERATOR_UIDS matches the graph", OtaStatusProcessor.OPERATOR_UIDS, uids);
    }
}
