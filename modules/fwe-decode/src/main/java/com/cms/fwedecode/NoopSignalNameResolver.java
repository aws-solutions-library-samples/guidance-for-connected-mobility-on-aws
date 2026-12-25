package com.cms.fwedecode;

import java.util.Collections;
import java.util.Map;

/**
 * Signal-name resolver that returns an empty map for every sync ID, causing
 * {@link FweUploadDecoder} to fall back to {@code "signal_<id>"} names.
 *
 * <p>Used in golden tests that need no DDB connectivity.
 *
 * <p>spec: 2026-12-01-fwe-every-sample-stored T4.1
 */
public final class NoopSignalNameResolver implements SignalNameResolver {
    @Override
    public Map<Integer, String> resolve(String decoderSyncId) {
        return Collections.emptyMap();
    }
}
