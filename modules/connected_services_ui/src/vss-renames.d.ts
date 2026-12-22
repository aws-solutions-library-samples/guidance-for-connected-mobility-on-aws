// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Alias declared in vite.config.ts `resolve.alias`; resolves to the canonical
 * `deployment/config/vss/renames-6.1.json` (old VSS path -> VSS 6.1 path).
 */
declare module "@vss/renames-6.1.json" {
  const renames: Readonly<Record<string, string>>;
  export default renames;
}
