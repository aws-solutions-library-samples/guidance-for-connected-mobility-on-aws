// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * safeDecodeURIComponent — decode a URL path parameter without throwing.
 *
 * `decodeURIComponent` throws `URIError` on a malformed percent-sequence (`"cms%fleet"` is
 * enough). Detail routes decode their path parameter during render, so an uncaught throw
 * there takes the screen down. A value that cannot be decoded cannot match any record, so
 * returning it unchanged lets the screen fall through to the "not found" state it already
 * renders for an unknown id.
 *
 * Issue: issues/2026-09-20-no-errorboundary-malformed-url-blanks-spa/
 */
export function safeDecodeURIComponent(raw: string): string {
  try {
    return decodeURIComponent(raw);
  } catch {
    return raw;
  }
}
