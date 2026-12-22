// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import static org.junit.Assert.assertArrayEquals;
import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertTrue;
import static org.junit.Assert.fail;

import java.io.ByteArrayInputStream;
import java.io.ByteArrayOutputStream;
import java.io.ObjectInputStream;
import java.io.ObjectOutputStream;
import java.util.ArrayList;
import java.util.List;

import org.apache.flink.configuration.Configuration;
import org.junit.Test;

import software.amazon.awssdk.services.iotdataplane.IotDataPlaneClient;
import software.amazon.awssdk.services.iotdataplane.model.PublishRequest;
import software.amazon.awssdk.services.iotdataplane.model.PublishResponse;

/** T5.4c: the offer sink publishes to the car's thing topic at QoS 1 with the payload unchanged. */
public class OtaOfferSinkTest {

    /** Thing name deliberately unlike any payload field (VIN, offerId, campaignId). */
    private static final String THING = "meridian-thing-0007";
    private static final String VIN = "MRDN0000000000003";

    static final List<PublishRequest> PUBLISHED = new ArrayList<>();
    static final List<String> CREATED_WITH = new ArrayList<>();

    /** Serializable factory returning a fake client that records each publish. */
    static final class RecordingFactory implements OtaOfferSink.ClientFactory {
        private static final long serialVersionUID = 1L;

        @Override
        public IotDataPlaneClient create(String endpoint, String region) {
            CREATED_WITH.add(endpoint + "|" + region);
            return new IotDataPlaneClient() {
                @Override
                public PublishResponse publish(PublishRequest request) {
                    PUBLISHED.add(request);
                    return PublishResponse.builder().build();
                }

                @Override
                public String serviceName() {
                    return "iotdata";
                }

                @Override
                public void close() {
                }
            };
        }
    }

    private static OtaOfferSink openedSink() throws Exception {
        PUBLISHED.clear();
        CREATED_WITH.clear();
        OtaOfferSink sink = new OtaOfferSink("example-ats.iot.us-west-2.amazonaws.com", "us-west-2",
                new RecordingFactory());
        sink.open(new Configuration());
        return sink;
    }

    @Test
    public void publishesToTheThingTopicAtQos1WithThePayloadUnchanged() throws Exception {
        OtaOfferSink sink = openedSink();
        byte[] payload = OtaOfferBuilder.hold("camp-0001", 2, VIN, 1_765_000_030_000L);
        sink.invoke(new OtaOfferSink.Publish(THING, payload), null);
        assertEquals(1, PUBLISHED.size());
        PublishRequest r = PUBLISHED.get(0);
        assertEquals("cms/fleetwise/vehicles/" + THING + "/ota/offer", r.topic());
        assertEquals(Integer.valueOf(1), r.qos());
        assertArrayEquals(payload, r.payload().asByteArray());
        assertEquals("example-ats.iot.us-west-2.amazonaws.com|us-west-2", CREATED_WITH.get(0));
        sink.close();
    }

    @Test
    public void thingNameThatIsNotOneTopicLevelIsRefusedBeforePublish() throws Exception {
        OtaOfferSink sink = openedSink();
        byte[] payload = OtaOfferBuilder.hold("camp-0001", 2, VIN, 1_765_000_030_000L);
        for (String bad : new String[] {null, "", "a/b", "+", "#", "car 1", "car\u00e9"}) {
            try {
                sink.invoke(new OtaOfferSink.Publish(bad, payload), null);
                fail("thing name accepted: " + bad);
            } catch (IllegalArgumentException expected) {
                // refused
            }
        }
        assertTrue("nothing published", PUBLISHED.isEmpty());
    }

    @Test
    public void emptyPayloadIsRefused() throws Exception {
        OtaOfferSink sink = openedSink();
        try {
            sink.invoke(new OtaOfferSink.Publish(THING, new byte[0]), null);
            fail("empty payload accepted");
        } catch (IllegalArgumentException expected) {
            assertTrue(PUBLISHED.isEmpty());
        }
    }

    @Test
    public void sinkSerializesWithoutAClient() throws Exception {
        OtaOfferSink sink = openedSink();
        ByteArrayOutputStream bos = new ByteArrayOutputStream();
        try (ObjectOutputStream oos = new ObjectOutputStream(bos)) {
            oos.writeObject(sink);
        }
        try (ObjectInputStream ois = new ObjectInputStream(new ByteArrayInputStream(bos.toByteArray()))) {
            OtaOfferSink copy = (OtaOfferSink) ois.readObject();
            try {
                copy.invoke(new OtaOfferSink.Publish(THING, new byte[] {1}), null);
                fail("unopened copy published");
            } catch (IllegalStateException expected) {
                // the client is transient and created in open()
            }
        }
    }
}
