package com.cms.telemetry;

import org.junit.Test;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;

/**
 * Which {@code cms-telemetry-processed} records {@link TelemetryDataProcessor} writes to the
 * telemetry table (issue {@code 2026-11-07-live-tier-fwe-telemetry-rows-dropped}).
 *
 * <p>The FleetWise fixtures follow {@code FWTelemetryProcessor}'s output: top-level
 * {@code vehicleId, vin, timestamp, source, messageType, decoderManifest, campaignSyncId,
 * tripId}, a nested {@code signals} object, then CMS-named fields.
 */
public class TelemetryDataProcessorFilterTest {

    private static String fleetwise(String campaignSyncId) {
        return "{\"vehicleId\":\"MRDAZ01S0PC00G16K\",\"vin\":\"MRDAZ01S0PC00G16K\","
                + "\"timestamp\":1794080000000,\"source\":\"fleetwise\",\"messageType\":\"TELEMETRY\","
                + "\"decoderManifest\":\"cms-fleet-v3\",\"campaignSyncId\":\"" + campaignSyncId + "\","
                + "\"tripId\":\"MRDAZ01S0PC00G16K-1794079900000-ab12cd\","
                + "\"signals\":{\"Vehicle.Speed\":44.3,\"Vehicle.Powertrain.TractionBattery.StateOfCharge.Current\":71.5},"
                + "\"speed\":44.3,\"lat\":38.58,\"lng\":-121.49,\"powertrainEVStateOfCharge\":71.5,"
                + "\"ignitionOn\":true}";
    }

    // The simulator's MQTT-direct frames carry no campaignSyncId (memory cms-telemetry-rows-missing-vin).
    private static final String MQTT_DIRECT =
            "{\"vehicleId\":\"MRDAZ01S0PC00G16K\",\"messageType\":\"TELEMETRY\",\"timestamp\":1794080000000,"
                    + "\"speed\":40.0,\"lat\":38.58,\"lng\":-121.49,\"soc\":72.0,\"abs_act\":0}";

    // ---- the live tier's campaign (the defect) -------------------------------------------

    @Test
    public void liveVehicleCampaignFrame_isKept() {
        assertTrue(TelemetryDataProcessor.keepForTelemetryTable(fleetwise("cms-live-vehicle-signals")));
    }

    // ---- campaigns kept before this change are still kept ---------------------------------

    @Test
    public void fleetGpsFrame_isKept() {
        assertTrue(TelemetryDataProcessor.keepForTelemetryTable(fleetwise("cms-fleet-gps-10s")));
    }

    @Test
    public void fleetTelemetryFrames_areKept() {
        assertTrue(TelemetryDataProcessor.keepForTelemetryTable(fleetwise("cms-fleet-telemetry-30s")));
        assertTrue(TelemetryDataProcessor.keepForTelemetryTable(fleetwise("cms-fleet-telemetry-60s")));
    }

    @Test
    public void mqttDirectFrameWithoutCampaign_isKept() {
        assertTrue(TelemetryDataProcessor.keepForTelemetryTable(MQTT_DIRECT));
    }

    // ---- records that must stay out of the telemetry table --------------------------------

    @Test
    public void safetyCampaignRecords_areDropped() {
        for (String c : new String[] {
                "cms-safety-harsh-braking", "cms-safety-harsh-accel", "cms-safety-harsh-cornering",
                "cms-safety-speeding", "cms-safety-aeb-activation", "cms-safety-esc-activation",
                "cms-safety-lane-departure"}) {
            assertFalse(c, TelemetryDataProcessor.keepForTelemetryTable(fleetwise(c)));
        }
    }

    @Test
    public void udsFetchCampaignRecords_areDropped() {
        assertFalse(TelemetryDataProcessor.keepForTelemetryTable(fleetwise("uds-dtc-polling")));
        assertFalse(TelemetryDataProcessor.keepForTelemetryTable(fleetwise("uds-dtc-MRDN00000000-4306b2d2")));
    }

    @Test
    public void udsDtcSyntheticRecord_isDropped_evenOnALiveCampaign() {
        // FWTelemetryProcessor.parseDtcInfoToEvents's key order.
        String rec = "{\"record_kind\":\"uds_dtc\",\"source\":\"fleetwise\",\"vehicleId\":\"MRDAZ01S0PC00G16K\","
                + "\"vin\":\"MRDAZ01S0PC00G16K\",\"timestamp\":1794080000000,\"dtc_code\":\"C1234\","
                + "\"system\":\"CHASSIS\",\"signal_name\":\"Vehicle.OBD.DTC_INFO\","
                + "\"campaignSyncId\":\"cms-live-vehicle-signals\"}";
        assertFalse(TelemetryDataProcessor.keepForTelemetryTable(rec));
    }

    @Test
    public void campaignNameInAnotherField_doesNotKeepASafetyRecord() {
        // The old rule searched the whole JSON; only the campaignSyncId value decides now.
        String rec = "{\"vehicleId\":\"MRDAZ01S0PC00G16K\",\"campaignSyncId\":\"cms-safety-speeding\","
                + "\"note\":\"cms-fleet-gps-10s\",\"timestamp\":1794080000000}";
        assertFalse(TelemetryDataProcessor.keepForTelemetryTable(rec));
    }

    @Test
    public void unknownCampaign_isDropped() {
        assertFalse(TelemetryDataProcessor.keepForTelemetryTable(fleetwise("customer-campaign-1")));
    }

    @Test
    public void listedNameNotAtTheStart_isDropped() {
        assertFalse(TelemetryDataProcessor.keepForTelemetryTable(fleetwise("copy-of-cms-live-vehicle-signals")));
    }

    @Test
    public void nonStringCampaignSyncId_isDropped() {
        assertFalse(TelemetryDataProcessor.keepForTelemetryTable(
                "{\"vehicleId\":\"X\",\"campaignSyncId\":null,\"timestamp\":1}"));
        assertFalse(TelemetryDataProcessor.keepForTelemetryTable(
                "{\"vehicleId\":\"X\",\"campaignSyncId\":7,\"timestamp\":1}"));
    }

    @Test
    public void spacedJson_isReadTheSameWay() {
        String rec = "{ \"vehicleId\" : \"X\", \"campaignSyncId\" : \"cms-live-vehicle-signals\", \"timestamp\" : 1 }";
        assertTrue(TelemetryDataProcessor.keepForTelemetryTable(rec));
    }

    @Test
    public void nullRecord_isDropped() {
        assertFalse(TelemetryDataProcessor.keepForTelemetryTable(null));
    }

    @Test
    public void prefixListIsExactlyTheThreeTelemetryFamilies() {
        assertEquals(java.util.List.of("cms-fleet-telemetry", "cms-fleet-gps", "cms-live-vehicle-signals"),
                TelemetryDataProcessor.TELEMETRY_TABLE_CAMPAIGN_PREFIXES);
    }
}
