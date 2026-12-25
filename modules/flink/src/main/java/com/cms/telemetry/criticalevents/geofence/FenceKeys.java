// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents.geofence;

import com.cms.telemetry.criticalevents.Episode;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;

import java.util.HashMap;
import java.util.Map;

/**
 * Fence episode subjects and keys (spec D4 "Episode identity per fence"). Subject {@code <eventId>@<geofenceId>};
 * keys are built by {@link Episode}'s builders on the subject, so a null geofenceId yields stage 2a's keys
 * byte for byte.
 */
public final class FenceKeys {
    private static final char SEP = '@';

    private FenceKeys() {}

    /** {@code eventId@geofenceId}; eventId alone when geofenceId is null. */
    public static String subject(String eventId, String geofenceId) {
        return geofenceId == null ? eventId : eventId + SEP + geofenceId;
    }

    /** {@code EP#<subject>#<ms>}; geofenceId null → {@link Episode#episodeKey(String, long)} unchanged. */
    public static String episodeKey(String eventId, String geofenceId, long openedAtCarMs) {
        return Episode.episodeKey(subject(eventId, geofenceId), openedAtCarMs);
    }

    /** {@code OPEN#<subject>}; geofenceId null → {@link Episode#markerKey(String)} unchanged. */
    public static String markerKey(String eventId, String geofenceId) {
        return Episode.markerKey(subject(eventId, geofenceId));
    }

    /** Strips {@code @…}; a non-fence subject is returned as is. */
    public static String eventIdOf(String subject) {
        int at = subject.indexOf(SEP);
        return at < 0 ? subject : subject.substring(0, at);
    }

    /** The part after {@code @}; null for a non-fence subject. */
    public static String geofenceIdOf(String subject) {
        int at = subject.indexOf(SEP);
        return at < 0 ? null : subject.substring(at + 1);
    }

    /** {eventId S, geofenceId S} for a fence subject; only eventId for a non-fence one. */
    public static Map<String, AttributeValue> attributes(String subject) {
        Map<String, AttributeValue> a = new HashMap<>();
        a.put("eventId", AttributeValue.builder().s(eventIdOf(subject)).build());
        String gf = geofenceIdOf(subject);
        if (gf != null) a.put("geofenceId", AttributeValue.builder().s(gf).build());
        return a;
    }
}
