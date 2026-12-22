// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * campaignTargetsText (CMS PO prompt 442): the Software Campaigns Targets cell, in words.
 * Expected strings are written by hand from ADP's draft shapes (engineering interface § 12,
 * ADP prompt 433): every model and every model year (0–9999), narrowed only by the cause.
 */

import { describe, expect, it } from "vitest";

import type { SoftwareCampaignItem } from "../../../../api/populationClient";
import { campaignTargetsText } from "../campaignTargets";

const ALL_MODELS = ["Trailwind", "Azimuth", "Windrose", "Crestwind", "Zephyr", "Sirocco", "Mistral"];

function item(over: Partial<SoftwareCampaignItem>): SoftwareCampaignItem {
  return {
    campaignId: "MRD-SW-2026-ABC123",
    campaignName: null,
    status: "draft",
    releaseVersion: null,
    targetModels: ALL_MODELS,
    targetModelYearMin: 0,
    targetModelYearMax: 9999,
    targetPlants: null,
    targetComponentLots: null,
    targetBuildFrom: null,
    targetBuildTo: null,
    targetSoftwareVersions: null,
    overTheAir: true,
    leadTimeWeeks: 2,
    affectedVinsCount: 32,
    threadId: "thread-0123456789abcdef",
    issuedAt: null,
    createdAt: "2026-11-12T00:10:00+00:00",
    ...over,
  };
}

describe("campaignTargetsText: ADP draft shapes", () => {
  it("o1's draft (supplier lot cause) names the lot and no year range", () => {
    expect(campaignTargetsText(item({ targetComponentLots: ["SUP-B/DUI-L05-B"] }))).toBe(
      "Trailwind, Azimuth, Windrose, Crestwind, Zephyr, Sirocco, Mistral · all model years · component lot SUP-B/DUI-L05-B",
    );
  });

  it("never shows ADP's every-year range as numbers", () => {
    const text = campaignTargetsText(item({ targetComponentLots: ["SUP-B/DUI-L05-B"] }));
    expect(text).not.toMatch(/9999|\b0\b|–\s*$/);
  });

  it("a model cause", () => {
    expect(campaignTargetsText(item({ targetModels: ["Azimuth"] }))).toBe("Azimuth · all model years");
  });

  it("a model-year cause", () => {
    expect(campaignTargetsText(item({ targetModelYearMin: 2023, targetModelYearMax: 2023 }))).toBe(
      "Trailwind, Azimuth, Windrose, Crestwind, Zephyr, Sirocco, Mistral · model year 2023",
    );
  });

  it("a plant cause", () => {
    expect(campaignTargetsText(item({ targetPlants: ["CGA"] }))).toBe(
      "Trailwind, Azimuth, Windrose, Crestwind, Zephyr, Sirocco, Mistral · all model years · plant CGA",
    );
  });

  it("a build-window cause shows the build dates", () => {
    expect(campaignTargetsText(item({ targetBuildFrom: "2023-03-01", targetBuildTo: "2023-05-31" }))).toBe(
      "Trailwind, Azimuth, Windrose, Crestwind, Zephyr, Sirocco, Mistral · all model years · built Mar 1, 2023 – May 31, 2023",
    );
  });

  it("a software-version cause shows the version", () => {
    expect(campaignTargetsText(item({ targetSoftwareVersions: ["3.2.1"] }))).toBe(
      "Trailwind, Azimuth, Windrose, Crestwind, Zephyr, Sirocco, Mistral · all model years · software version 3.2.1",
    );
  });
});

describe("campaignTargetsText: every target, plurals, open bounds", () => {
  it("lists every target the row carries, in order", () => {
    expect(
      campaignTargetsText(
        item({
          targetModels: ["Azimuth", "Zephyr"],
          targetModelYearMin: 2022,
          targetModelYearMax: 2024,
          targetPlants: ["CGA", "RNO"],
          targetBuildFrom: "2024-01-01",
          targetBuildTo: "2024-02-29",
          targetComponentLots: ["SUP-A/L05", "SUP-B/DUI-L05-B"],
          targetSoftwareVersions: ["3.2.1", "3.2.2"],
        }),
      ),
    ).toBe(
      "Azimuth, Zephyr · model years 2022–2024 · plants CGA, RNO · built Jan 1, 2024 – Feb 29, 2024 · " +
        "component lots SUP-A/L05, SUP-B/DUI-L05-B · software versions 3.2.1, 3.2.2",
    );
  });

  it("one open year bound", () => {
    expect(campaignTargetsText(item({ targetModels: ["Azimuth"], targetModelYearMin: 2023, targetModelYearMax: 9999 }))).toBe(
      "Azimuth · model year 2023 and later",
    );
    expect(campaignTargetsText(item({ targetModels: ["Azimuth"], targetModelYearMin: 0, targetModelYearMax: 2024 }))).toBe(
      "Azimuth · model years up to 2024",
    );
    expect(campaignTargetsText(item({ targetModels: ["Azimuth"], targetModelYearMin: 2023, targetModelYearMax: null }))).toBe(
      "Azimuth · model year 2023 and later",
    );
  });

  it("one build date", () => {
    expect(campaignTargetsText(item({ targetModels: ["Azimuth"], targetBuildFrom: "2023-03-01" }))).toBe(
      "Azimuth · all model years · built from Mar 1, 2023",
    );
    expect(campaignTargetsText(item({ targetModels: ["Azimuth"], targetBuildTo: "2023-05-31" }))).toBe(
      "Azimuth · all model years · built up to May 31, 2023",
    );
  });

  it("a generated campaign (one model, a year range, nothing else)", () => {
    expect(
      campaignTargetsText(
        item({ status: "generated", targetModels: ["Azimuth"], targetModelYearMin: 2024, targetModelYearMax: 2025 }),
      ),
    ).toBe("Azimuth · model years 2024–2025");
  });

  it("an older server without the build and software fields", () => {
    const { targetBuildFrom: _f, targetBuildTo: _t, targetSoftwareVersions: _s, ...rest } = item({
      targetComponentLots: ["SUP-B/DUI-L05-B"],
    });
    expect(campaignTargetsText(rest as SoftwareCampaignItem)).toBe(
      "Trailwind, Azimuth, Windrose, Crestwind, Zephyr, Sirocco, Mistral · all model years · component lot SUP-B/DUI-L05-B",
    );
  });

  it("no targets at all reads as a dash; blank entries are skipped", () => {
    expect(
      campaignTargetsText(
        item({ targetModels: null, targetModelYearMin: null, targetModelYearMax: null, targetPlants: ["", "  "] }),
      ),
    ).toBe("—");
  });
});
