package com.cms.telemetry;

/**
 * Manifest context for a specific car (spec 2026-12-01-fwe-per-model-manifests D6).
 * Carries per-car manifest tracking fields written to the status sink.
 */
final class CarManifestContext {
    /** Name of the model manifest the car is on (may be null for legacy/unmodeled cars). */
    final String modelManifestName;
    /** sync_id of the decoder manifest the car resolved to. */
    final String decoderManifestSyncId;
    /** Non-null iff the car fell back to the baseline manifest (the fallback reason string). */
    final String manifestFallback;

    /**
     * Scheme sync ID CMS sent this car for this row (name@hash for the car's manifest); the status item's
     * {@code syncId}/{@code syncIdSince}/{@code previousSyncIds} track it (spec D6; decisions 2026-12-03 16:54Z).
     * May be null (no scheme sent).
     */
    final String schemeSyncId;

    CarManifestContext(String modelManifestName, String decoderManifestSyncId, String manifestFallback) {
        this(modelManifestName, decoderManifestSyncId, manifestFallback, null);
    }

    CarManifestContext(String modelManifestName, String decoderManifestSyncId, String manifestFallback,
                       String schemeSyncId) {
        this.modelManifestName    = modelManifestName;
        this.decoderManifestSyncId = decoderManifestSyncId;
        this.manifestFallback     = manifestFallback;
        this.schemeSyncId         = schemeSyncId;
    }
}
