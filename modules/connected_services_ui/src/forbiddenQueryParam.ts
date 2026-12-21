// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * The query parameter that must never be forwarded or written back into a URL.
 *
 * `?session=alias:group` was the transport for Talos Critical 69d7f6e6; its reader
 * (auth.ts) and parser (index.tsx) are deleted. Every redirect and every URL writer
 * that copies the current search string strips it, so the value can't travel on in a
 * URL that gets copied, logged and shared. See App.tsx's LegacyRedirect note.
 *
 * One source for the rule: App.tsx's redirects, the vehicle record's tab writer and the
 * Vehicles list's filter writer (security review 8.2 cycle 1 W1) all use it.
 */
export const FORBIDDEN_QUERY_PARAM = "session";

/** A copy of `params` without the forbidden parameter. */
export function withoutForbiddenParam(params: URLSearchParams): URLSearchParams {
  const next = new URLSearchParams(params);
  next.delete(FORBIDDEN_QUERY_PARAM);
  return next;
}
