// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * useValidateDebounced — debounced POST to /campaigns/validate (spec 2026-12-02 §D7, T7.1b).
 *
 * Sends the caller-supplied body to the data-processing API's /campaigns/validate endpoint
 * after a configurable debounce interval (default 350 ms). Returns the parsed ValidateResult
 * plus loading and error state.
 *
 * Production path: uses `authFetch` from utils/authFetch (keeps Bearer auth headers).
 * Test path:       caller injects a `fetcher` prop to avoid real network calls.
 *
 * Implementation note — why bodyJson (string) rather than body (object) in deps:
 * The body is computed inline in the caller component on every render. Using the object
 * reference as a dependency would re-trigger the effect after every hook-driven state
 * update (loading:true → re-render → new object → new effect → …), causing an infinite
 * loop. JSON.stringify produces a stable string that only changes when the content changes,
 * breaking the cycle.
 */

import { useEffect, useRef, useState } from 'react';
import { getDataProcessingApiEndpoint } from '../../../config/api';
import { authFetch } from '../../../utils/authFetch';

// ---------------------------------------------------------------------------
// Public types
// ---------------------------------------------------------------------------

export interface ValidateResult {
  ok: boolean;
  errors: Array<{ code: string; message: string }>;
  warnings: Array<{ code: string; message: string }>;
  tree: unknown;
  depth: number | null;
  display: string;
  partitions: Array<{
    id: string | null;
    uploadTree: unknown;
    uploadDepth: number | null;
    uploadDisplay: string | null;
  }>;
  coverageByModel?: Array<{
    modelManifestName: string;
    decoderManifest: string | null;
    undecodableSignals: number[];
    conditionDecodable: boolean;
    /** Retire D3: why this model's manifest doesn't resolve (code MANIFEST_UNRESOLVED); null when it resolves. */
    unresolvedReason: string | null;
    code: string | null;
  }>;
}

export interface UseValidateDebouncedInput {
  /**
   * The full /validate body — campaignName, decoderManifestId, collectionScheme, etc.
   * Pass `null` to suppress all calls; the hook returns its "idle" shape.
   */
  body: Record<string, unknown> | null;
  /** Debounce delay in milliseconds. Default: 350. */
  debounceMs?: number;
  /**
   * Dependency injection for tests. When provided, this function is called
   * instead of `authFetch`. Must NOT be used in production code paths.
   */
  fetcher?: (url: string, init: RequestInit) => Promise<Response>;
}

export interface UseValidateDebouncedState {
  result: ValidateResult | null;
  loading: boolean;
  /**
   * Transport-level error (network failure, 5xx, body not parseable as JSON).
   * API validation errors returned by the server live inside `result.errors`.
   */
  error: string | null;
}

// ---------------------------------------------------------------------------
// Idle state — returned when body is null
// ---------------------------------------------------------------------------

const IDLE: UseValidateDebouncedState = { result: null, loading: false, error: null };

// ---------------------------------------------------------------------------
// Hook
// ---------------------------------------------------------------------------

export function useValidateDebounced({
  body,
  debounceMs = 350,
  fetcher,
}: UseValidateDebouncedInput): UseValidateDebouncedState {
  const [state, setState] = useState<UseValidateDebouncedState>(IDLE);

  // Keep a stable ref to the fetcher so changing it doesn't restart the debounce.
  const fetcherRef = useRef(fetcher);
  useEffect(() => {
    fetcherRef.current = fetcher;
  }, [fetcher]);

  // Serialize body to a string — stable across renders when content is unchanged.
  // This prevents the effect from re-firing on every render due to new object refs.
  const bodyJson: string | null = body === null ? null : JSON.stringify(body);

  useEffect(() => {
    if (bodyJson === null) {
      setState(IDLE);
      return;
    }

    // Show spinner immediately so the UI doesn't feel unresponsive while debouncing.
    // Guard against spurious re-renders: skip if loading is already set and there is
    // no prior error to clear.
    setState((prev) =>
      prev.loading && prev.error === null ? prev : { ...prev, loading: true, error: null },
    );

    let abortController: AbortController | null = null;
    // Stale flag: set by cleanup when a newer body replaces this one.
    let stale = false;

    const timerId = setTimeout(async () => {
      abortController = new AbortController();
      const { signal } = abortController;

      const url = `${getDataProcessingApiEndpoint()}campaigns/validate`;
      const init: RequestInit = {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        // bodyJson is already the serialised form of the body object.
        body: bodyJson,
        signal,
      };

      try {
        const fn = fetcherRef.current ?? authFetch;
        const response = await fn(url, init);

        if (stale) return; // a newer body already won — discard this response

        let parsed: ValidateResult;
        try {
          parsed = (await response.json()) as ValidateResult;
        } catch {
          setState({ result: null, loading: false, error: 'Invalid response from server' });
          return;
        }

        // Both 200 and 400 carry a ValidateResult body (ok:true or ok:false respectively).
        // Any other status is treated as a transport-level error.
        if (response.ok || response.status === 400) {
          setState({ result: parsed, loading: false, error: null });
        } else {
          setState({ result: null, loading: false, error: `Server error: ${response.status}` });
        }
      } catch (err: unknown) {
        if (stale) return;
        // AbortError means cleanup cancelled this call — leave state unchanged.
        if (err instanceof Error && err.name === 'AbortError') return;
        setState({
          result: null,
          loading: false,
          error: err instanceof Error ? err.message : String(err),
        });
      }
    }, debounceMs);

    return () => {
      stale = true;
      clearTimeout(timerId);
      abortController?.abort();
    };
    // bodyJson is a stable string — changes only when body content changes.
    // debounceMs is primitive, safe as dependency.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [bodyJson, debounceMs]);

  return state;
}
