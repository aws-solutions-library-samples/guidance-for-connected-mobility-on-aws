// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import static org.junit.Assume.assumeTrue;

import org.junit.Test;

/**
 * Regenerates the committed OTA savepoint fixtures (T5.4j). Runs only with {@code -Dota.savepoint.regenerate=true};
 * a regenerated fixture is a state-shape change (see {@code src/test/resources/ota/savepoint/README.md}).
 */
public class OtaSavepointFixtureWriterTest {

    @Test
    public void regenerateFixtures() throws Exception {
        assumeTrue("set -Dota.savepoint.regenerate=true to rewrite the fixtures",
                Boolean.getBoolean("ota.savepoint.regenerate"));
        for (SavepointScenarios.Scenario s : SavepointScenarios.ALL) {
            s.write();
        }
    }
}
