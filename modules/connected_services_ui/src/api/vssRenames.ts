// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * VSS 6.1 path renames, read from the single source copy
 * `deployment/config/vss/renames-6.1.json` via the `@vss/renames-6.1.json` alias
 * (vite.config.ts). Spec: `.kiro/specs/2026-12-07-vss-6-1-signal-alignment/spec.md`
 * D8 "Inputs that name signals by path only".
 */

import renames from "@vss/renames-6.1.json";

/**
 * Return the VSS 6.1 path an old path was renamed to, or `undefined` if `path`
 * is not an old path in the renames file.
 */
export function renamedVssPath(path: string): string | undefined {
  return Object.prototype.hasOwnProperty.call(renames, path) ? renames[path] : undefined;
}

export const VSS_RENAMES: Readonly<Record<string, string>> = renames;
