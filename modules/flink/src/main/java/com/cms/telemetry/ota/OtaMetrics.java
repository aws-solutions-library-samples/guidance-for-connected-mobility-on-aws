// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import java.io.Serializable;

/**
 * Admission and refusal metrics of the OTA sync app (SDV OTA v1a spec, "Flink apps", OtaSyncProcessor item 4). The
 * names are what the Rollout Monitor and the alarms read, so they are pinned by tests.
 */
public interface OtaMetrics extends Serializable {

    String ADMITTED_PER_SECOND = "AdmittedPerSecond";
    String REFUSED_RULES_UNKNOWN = "RefusedRulesUnknown";
    String REFUSED_NOT_APPLICABLE = "RefusedNotApplicable";
    String REFUSED_WAVE_CLOSED = "RefusedWaveClosed";
    String REFUSED_RATE = "RefusedRate";
    /** Halt arrival time minus the halt's {@code decidedAt}, in ms (spec D30, S9); alarm at 10 s. */
    String HALT_PROPAGATION_MS = "HaltPropagationMs";
    /** A HOLD sent to a car of a halted wave at its checkin (D27 W1, D30). */
    String HOLD_AT_CHECKIN = "HoldAtCheckin";
    /** A revocation HOLD sent at halt arrival to a car admitted after {@code decidedAt} (S9, D30). */
    String HOLD_REVOKED = "HoldRevoked";
    /** An {@code OtaStatus} the status app dropped because it did not decode (D31, CVE-2024-7254 hardening). */
    String STATUS_MALFORMED = "StatusMalformed";

    /** Adds one to the counter {@code name}. */
    void inc(String name);

    /** Records one sample {@code value} of the measurement {@code name} (for example {@link #HALT_PROPAGATION_MS}). */
    void record(String name, long value);
}
