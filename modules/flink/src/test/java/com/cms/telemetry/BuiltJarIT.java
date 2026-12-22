// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertNotNull;
import static org.junit.Assert.assertTrue;

import java.io.File;
import java.util.jar.JarFile;

import org.junit.Test;

/**
 * Checks the shaded JAR that the deploy ships (FWE parity 2b, review g8c W3). Runs in `mvn verify`, after `package`
 * (maven-failsafe-plugin). Every other test runs on the reactor classpath, so a dependency left out of the shade
 * includes passes them all and fails on staging with NoClassDefFoundError. Since 2b, the FWE protos and the upload
 * decoder come from the shaded com.cms:fwe-decode module; FWTelemetryProcessor, CampaignSyncProcessor, SyncIds and
 * ConditionTreeBuilder load them.
 */
public class BuiltJarIT {

    private static final String JAR = "target/cms-telemetry-processor-1.0.0.jar";

    private static final String[] REQUIRED = {
        // com.cms:fwe-decode: the decoder and its resolvers
        "com/cms/fwedecode/FweUploadDecoder.class",
        "com/cms/fwedecode/DdbSignalNameResolver.class",
        "com/cms/fwedecode/DdbVehicleIdResolver.class",
        // com.cms:fwe-decode: the FWE protos
        "com/amazonaws/iot/autobahn/schemas/CommonTypes.class",
        "com/amazonaws/iot/autobahn/schemas/CollectionSchemesOuterClass.class",
        "com/amazonaws/iot/autobahn/schemas/DecoderManifestOuterClass.class",
        "com/amazonaws/iot/autobahn/schemas/VehicleDataOuterClass.class",
        "com/cms/telemetry/proto/CheckinProto.class",
        // this module: the LKS proto and the car-time guard script
        "com/cms/telemetry/proto/StateTemplatesProto.class",
        "car_time_guard.lua",
        // the processors the live apps start
        "com/cms/telemetry/FWTelemetryProcessor.class",
        "com/cms/telemetry/EventDrivenTelemetryProcessor.class",
        "com/cms/telemetry/CampaignSyncProcessor.class",
    };

    @Test
    public void shadedJarCarriesWhatTheAppsLoad() throws Exception {
        File jar = new File(JAR);
        assertTrue("built JAR " + jar.getAbsolutePath() + " exists (run after package)", jar.isFile());
        try (JarFile jf = new JarFile(jar)) {
            for (String entry : REQUIRED) {
                assertNotNull("shaded JAR has " + entry, jf.getEntry(entry));
            }
            assertEquals("com.cms.telemetry.UniversalProcessor",
                    jf.getManifest().getMainAttributes().getValue("Main-Class"));
        }
    }
}
