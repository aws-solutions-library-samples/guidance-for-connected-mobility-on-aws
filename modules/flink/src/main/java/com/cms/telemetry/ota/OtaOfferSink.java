// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import java.io.Serializable;
import java.net.URI;

import org.apache.flink.configuration.Configuration;
import org.apache.flink.streaming.api.functions.sink.RichSinkFunction;

import software.amazon.awssdk.core.SdkBytes;
import software.amazon.awssdk.regions.Region;
import software.amazon.awssdk.services.iotdataplane.IotDataPlaneClient;
import software.amazon.awssdk.services.iotdataplane.model.PublishRequest;

/**
 * Publishes {@code OtaOffer} bytes to {@code cms/fleetwise/vehicles/<thingName>/ota/offer} at QoS 1 (SDV OTA v1a
 * "MQTT topics"). The thing name comes from the caller's {@link Publish#thingName} (resolved from CMS's VIN to thing
 * mapping), never from payload text. A publish failure propagates so Flink retries from the last checkpoint.
 */
public class OtaOfferSink extends RichSinkFunction<OtaOfferSink.Publish> {

    private static final long serialVersionUID = 1L;

    /** MQTT QoS for offers (spec "MQTT topics"). */
    public static final int QOS = 1;

    /** One offer to publish to one car. */
    @org.apache.flink.api.common.typeinfo.TypeInfo(OtaTypes.Factory.class)
    public static final class Publish implements Serializable {
        private static final long serialVersionUID = 1L;
        public final String thingName;
        private final byte[] payload;

        public Publish(String thingName, byte[] payload) {
            this.thingName = thingName;
            this.payload = payload == null ? null : payload.clone();
        }

        public byte[] payload() {
            return payload == null ? null : payload.clone();
        }
    }

    /** Creates the IoT data-plane client in {@link #open}; injectable for tests. */
    public interface ClientFactory extends Serializable {
        IotDataPlaneClient create(String endpoint, String region);
    }

    /** Production factory: the account's IoT data endpoint, over HTTPS. */
    public static final class DefaultClientFactory implements ClientFactory {
        private static final long serialVersionUID = 1L;

        @Override
        public IotDataPlaneClient create(String endpoint, String region) {
            return IotDataPlaneClient.builder()
                    .region(Region.of(region))
                    .endpointOverride(URI.create("https://" + endpoint))
                    .build();
        }
    }

    private final String endpoint;
    private final String region;
    private final ClientFactory clientFactory;
    private transient IotDataPlaneClient client;

    public OtaOfferSink(String endpoint, String region) {
        this(endpoint, region, new DefaultClientFactory());
    }

    public OtaOfferSink(String endpoint, String region, ClientFactory clientFactory) {
        if (endpoint == null || endpoint.isEmpty()) {
            throw new IllegalArgumentException("IoT data endpoint is empty");
        }
        if (region == null || region.isEmpty()) {
            throw new IllegalArgumentException("region is empty");
        }
        if (clientFactory == null) {
            throw new IllegalArgumentException("clientFactory is null");
        }
        this.endpoint = endpoint;
        this.region = region;
        this.clientFactory = clientFactory;
    }

    @Override
    public void open(Configuration parameters) throws Exception {
        super.open(parameters);
        client = clientFactory.create(endpoint, region);
        if (client == null) {
            throw new IllegalStateException("client factory returned null");
        }
    }

    @Override
    public void invoke(Publish value, Context context) {
        if (value == null) {
            throw new IllegalArgumentException("null publish");
        }
        String topic = topicFor(value.thingName);
        byte[] payload = value.payload;
        if (payload == null || payload.length == 0) {
            throw new IllegalArgumentException("empty offer payload");
        }
        if (client == null) {
            throw new IllegalStateException("sink not opened");
        }
        client.publish(PublishRequest.builder()
                .topic(topic)
                .qos(QOS)
                .payload(SdkBytes.fromByteArray(payload))
                .build());
    }

    @Override
    public void close() throws Exception {
        if (client != null) {
            client.close();
            client = null;
        }
        super.close();
    }

    /**
     * Returns the offer topic for {@code thingName}.
     *
     * @throws IllegalArgumentException if the thing name is empty, not printable ASCII, or contains an MQTT level
     *     separator or wildcard ({@code / + #})
     */
    public static String topicFor(String thingName) {
        if (thingName == null || thingName.isEmpty()) {
            throw new IllegalArgumentException("thing name is empty");
        }
        for (int i = 0; i < thingName.length(); i++) {
            char c = thingName.charAt(i);
            if (c < 0x21 || c > 0x7e || c == '/' || c == '+' || c == '#') {
                throw new IllegalArgumentException("thing name is not a single topic level");
            }
        }
        return "cms/fleetwise/vehicles/" + thingName + "/ota/offer";
    }
}
