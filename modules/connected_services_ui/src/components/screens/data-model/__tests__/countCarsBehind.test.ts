/**
 * `countCarsBehind` and the per-car `EXPIRED` sync status (spec 2026-12-23-campaign-schedule, Fix Group 4).
 *
 * The campaign-sync processor writes `EXPIRED` for a car that dropped a campaign whose schedule ended. That is the
 * car doing what it was told, so the screen must not count it as behind (the Command Center tile doesn't either:
 * `services/command_center/providers/data_collection.py` `_BEHIND`). Mutant caught: `EXPIRED` added to
 * `BEHIND_SYNC_STATUSES`.
 */
import { describe, expect, it } from "vitest";

import { countCarsBehind } from "../DataCollectionCampaignsView";

describe("countCarsBehind", () => {
  it("counts OUTDATED, MISSING and NOT_SENT, not EXPIRED, HEALTHY or PENDING", () => {
    const n = countCarsBehind([
      {
        modelManifestName: "meridian-azimuth-v1",
        cars: 9,
        byStatus: { OUTDATED: 1, MISSING: 2, NOT_SENT: 1, EXPIRED: 3, HEALTHY: 1, PENDING: 1 },
        byReason: {},
      },
    ]);
    expect(n).toBe(4);
  });

  it("a campaign whose cars all expired has none behind", () => {
    expect(
      countCarsBehind([{ modelManifestName: "m", cars: 2, byStatus: { EXPIRED: 2 }, byReason: {} }]),
    ).toBe(0);
  });
});
