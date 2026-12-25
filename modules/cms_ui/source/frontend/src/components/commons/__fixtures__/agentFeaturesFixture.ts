// SPDX-License-Identifier: Apache-2.0
//
// Shared fixture helper for agent-features mock responses.
// Loads the contract fixture and allows selective feature overrides.
// Throws on any feature key not present in the fixture (catches typos early).

import CONTRACT from './agentFeatures.contract.json';

type ContractFeaturesMap = typeof CONTRACT['features'];

/**
 * Returns the full agent-features contract fixture with selective overrides.
 *
 * @param featureOverrides  Feature flags to override (must be keys in the fixture).
 * @param opts.bufferAboveOne  Override the top-level bufferAboveOne field.
 * @param opts.fetch  Override the fetch sub-object.
 * @param opts.reasons  Add or override reasons (the fixture itself is the endpoint's real output; never edit it by hand).
 *
 * Throws if any key in featureOverrides is not present in the fixture's features map.
 */
export function contractFeatures(
  featureOverrides: Partial<Record<keyof ContractFeaturesMap, boolean>> = {},
  opts: {
    fetch?: { min_trigger_interval_ms?: number };
    bufferAboveOne?: boolean;
    /** Reasons the endpoint adds dynamically (e.g. include_active_dtcs_lake, only when the switch is on and the lake off). */
    reasons?: Record<string, string>;
  } = {},
): typeof CONTRACT {
  for (const key of Object.keys(featureOverrides)) {
    if (!(key in CONTRACT.features)) {
      throw new Error(
        `Unknown feature key '${key}' in contractFeatures() — not present in agentFeatures.contract.json`,
      );
    }
  }
  return {
    ...CONTRACT,
    features: { ...CONTRACT.features, ...featureOverrides } as ContractFeaturesMap,
    ...(opts.bufferAboveOne !== undefined ? { bufferAboveOne: opts.bufferAboveOne } : {}),
    ...(opts.fetch ? { fetch: { ...CONTRACT.fetch, ...opts.fetch } } : {}),
    ...(opts.reasons ? { reasons: { ...CONTRACT.reasons, ...opts.reasons } } : {}),
  } as typeof CONTRACT;
}
