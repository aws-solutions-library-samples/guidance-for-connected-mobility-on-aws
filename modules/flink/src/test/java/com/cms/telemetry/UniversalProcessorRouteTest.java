// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry;

import static org.junit.Assert.assertNotNull;
import static org.junit.Assert.assertTrue;
import static org.junit.Assert.fail;

import org.junit.Test;

/**
 * The Managed Flink apps cms-&lt;stage&gt;-ota-sync and -ota-status set PROCESSOR_TYPE OtaSyncProcessor and
 * OtaStatusProcessor (deployment/stacks/ota_flink_apps); before T5 Group 5 step 1 the dispatcher had no case for
 * either, so both apps would fail at start. The OTA entries are run in a local environment with only
 * {@code ota.campaigns.table} set: each job then stops at its own first other required key, which shows the route
 * reached that job's main() (sync: lks.vehicle.state.table; status: ota.vehicle.status.table).
 */
public class UniversalProcessorRouteTest {

    private static final String[] ONLY_CAMPAIGNS_TABLE = {"--ota.campaigns.table", "cms-test-ota-campaigns"};

    @Test
    public void everyListedTypeHasAnEntry() {
        for (String type : UniversalProcessor.PROCESSOR_TYPES) {
            assertNotNull(type, UniversalProcessor.route(type));
        }
        assertTrue(UniversalProcessor.PROCESSOR_TYPES.contains("OtaSyncProcessor"));
        assertTrue(UniversalProcessor.PROCESSOR_TYPES.contains("OtaStatusProcessor"));
    }

    @Test
    public void otaSyncRoutesToTheSyncJob() {
        assertStopsAtRequiredKey("OtaSyncProcessor", "lks.vehicle.state.table");
    }

    @Test
    public void otaStatusRoutesToTheStatusJob() {
        assertStopsAtRequiredKey("OtaStatusProcessor", "ota.vehicle.status.table");
    }

    @Test
    public void unknownTypeIsRefusedAndNamesTheOtaTypes() {
        try {
            UniversalProcessor.route("OtaProcessor");
            fail("unknown type accepted");
        } catch (IllegalArgumentException e) {
            assertTrue(e.getMessage(), e.getMessage().contains("OtaSyncProcessor"));
            assertTrue(e.getMessage(), e.getMessage().contains("OtaStatusProcessor"));
        }
    }

    private static void assertStopsAtRequiredKey(String type, String key) {
        try {
            UniversalProcessor.route(type).run(ONLY_CAMPAIGNS_TABLE);
            fail(type + " ran with no " + key);
        } catch (Exception e) {
            assertTrue(type + ": " + e, String.valueOf(e.getMessage()).contains("'" + key + "'"));
        }
    }
}
