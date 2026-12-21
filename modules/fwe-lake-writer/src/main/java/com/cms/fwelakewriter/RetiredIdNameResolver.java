package com.cms.fwelakewriter;

import com.cms.fwedecode.SignalNameResolver;

import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;

/**
 * Wraps a {@link SignalNameResolver} so a retired signal ID resolves to its canonical's name (spec D10): the
 * decoder looks a sample's name up by the wire ID, and {@link RetiredIds#canonicalNames} gives each retired ID the
 * canonical's name when the manifest has the canonical. {@link SampleRows} then replaces the ID itself.
 *
 * <p>The delegate caches its maps; this keeps the derived map per decoder sync ID while the delegate returns the
 * same map instance, so the derivation runs once per manifest, not once per upload.
 */
final class RetiredIdNameResolver implements SignalNameResolver {

    private static final int MAX_CACHED = 10_000;

    private final SignalNameResolver delegate;
    private final Map<String, Map<Integer, String>[]> cache = new ConcurrentHashMap<>();

    RetiredIdNameResolver(SignalNameResolver delegate) {
        this.delegate = delegate;
    }

    @Override
    @SuppressWarnings("unchecked")
    public Map<Integer, String> resolve(String decoderSyncId) {
        Map<Integer, String> source = delegate.resolve(decoderSyncId);
        if (source.isEmpty() || decoderSyncId == null) {
            return source;
        }
        Map<Integer, String>[] hit = cache.get(decoderSyncId);
        if (hit != null && hit[0] == source) {
            return hit[1];
        }
        Map<Integer, String> derived = RetiredIds.canonicalNames(source);
        if (cache.size() < MAX_CACHED) {
            cache.put(decoderSyncId, new Map[] {source, derived});
        }
        return derived;
    }

    /** Delegates (spec 2026-12-07 D11): the snapshot's unit marker doesn't depend on the retired-ID names. */
    @Override
    public VssUnits vssUnits(String decoderSyncId) {
        return delegate.vssUnits(decoderSyncId);
    }
}
