// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

/** A store call failed after its retries (spec § Failure behaviour). */
public class EpisodeStoreException extends Exception {
    private static final long serialVersionUID = 1L;

    public EpisodeStoreException(String message, Throwable cause) {
        super(message, cause);
    }
}
