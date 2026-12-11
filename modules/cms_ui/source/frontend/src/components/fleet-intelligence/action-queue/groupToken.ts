// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// How one Action Queue group is named across screens (spec 2026-11-02-fi-tile-groups D5): the
// overview tile links to a group with `?group=<token>` and the screens' panel matches its page
// groups on the same token. Kept out of actionQueueApi.ts, which many tests replace wholesale.

import type { QueueGroup } from "./actionQueueApi";

/** The key a view=page group is known by: its `key`, or for a recall group `campaignId\0dealerId`. */
export function pageGroupKey(g: QueueGroup): string {
  return g.groupType === "recall_booking" ? `${g.campaignId}\0${g.dealerId ?? ""}` : g.key;
}

/**
 * The `?group=` token naming one group in a URL: `groupType:key`, with the key's NUL
 * separators written as `~` (the overview tile links with it; the screens match on it).
 */
export function groupToken(groupType: string, key: string): string {
  return `${groupType}:${key.split("\0").join("~")}`;
}
