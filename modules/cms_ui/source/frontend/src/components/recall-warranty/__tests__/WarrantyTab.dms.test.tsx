// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Red-phase tests for WarrantyTab — task 1.7, item 6.
//
// Spec: .kiro/specs/2026-10-05-fi-recall-warranty-stage-c/spec.md § D15
//
// These tests MUST FAIL until task 6.3 creates WarrantyTab.tsx.
//
// Properties pinned here (spec D15):
//   - The Warranty tab shows DMS claim status, verdict text verbatim, and paid amounts.
//   - DMS's verdict text is shown word for word — it is never paraphrased.
//   - Paid amount comes from DMS, not from a local calculation.
//   - Claimed amount and paid amount are distinct fields; the fixture uses
//     paid_amount_usd = 950 and claimed_amount_usd = 980 for WC-FI-002 so
//     that a component conflating the two is caught.

import React from "react";
import { render, screen } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach } from "vitest";

vi.mock("../../../utils/authFetch", () => ({ authFetch: vi.fn() }));
vi.mock("../../../config/api", () => ({ getApiEndpoint: () => "https://api.example.invalid" }));

// WarrantyTab does not exist until task 6.3.  Component imports are placed
// inside each test so that a module-not-found error is caught as a test-level
// failure rather than a suite-level abort.  Every test is marked it.fails so
// that the suite stays green until the component lands.
//
// Using a module-level `string`-typed variable for the import path prevents
// vite:import-analysis from resolving it at transform time.
// eslint-disable-next-line @typescript-eslint/no-inferrable-types
const _warrantyTabPath: string = "../WarrantyTab";

// ---------------------------------------------------------------------------
// Fixtures
// ---------------------------------------------------------------------------

// DMS verdict texts — must be shown verbatim, spec D15.
const VERDICT_COVERED = "Covered under HV Battery warranty (8 yr / 100,000 mi). Approved for reimbursement.";
const VERDICT_DENIED = "Labor rate exceeds the maximum flat-rate reimbursement for LO-EV-HVB-001. Claim denied.";
const VERDICT_REVIEW = "Labor operation requires technical review before approval.";

const CLAIMS = [
  {
    claim_id: "WC-FI-001",
    vehicle_id: "MRDN0000000000001",
    vin: "MRDNAZ2024000001",
    status: "Submitted",
    verdict: null,
    verdict_reason: null,
    claimed_amount_usd: 1250.0,
    paid_amount_usd: null,
    labor_op: "LO-EV-HVB-001",
    component: "HV Battery",
    filed_date: "2026-10-03",
    avx_action_id: "ACTION-WARRANTY-001",
  },
  {
    claim_id: "WC-FI-002",
    vehicle_id: "MRDN0000000000002",
    vin: "MRDNAZ2024000002",
    status: "Paid",
    verdict: "Covered",
    verdict_reason: VERDICT_COVERED,
    claimed_amount_usd: 980.0,
    // paid_amount_usd intentionally differs from claimed_amount_usd so that a
    // component displaying claimed as paid is caught by the "appears exactly once"
    // test.  If paid = claimed = 980, showing both columns makes 980 appear twice
    // and the test fires on correct code.
    paid_amount_usd: 950.0,
    labor_op: "LO-EV-HVB-001",
    component: "HV Battery",
    filed_date: "2026-09-18",
    avx_action_id: "ACTION-WARRANTY-002",
  },
  {
    claim_id: "WC-FI-003",
    vehicle_id: "MRDN0000000000003",
    vin: "MRDNAZ2024000003",
    status: "Rejected",
    verdict: "Denied",
    verdict_reason: VERDICT_DENIED,
    claimed_amount_usd: 1400.0,
    paid_amount_usd: null,
    labor_op: "LO-EV-HVB-001",
    component: "HV Battery",
    filed_date: "2026-09-20",
    avx_action_id: "ACTION-WARRANTY-003",
  },
  {
    claim_id: "WC-FI-004",
    vehicle_id: "MRDN0000000000004",
    vin: "MRDNAZ2024000004",
    status: "Validated",
    verdict: "Requires Review",
    verdict_reason: VERDICT_REVIEW,
    claimed_amount_usd: 760.0,
    paid_amount_usd: null,
    labor_op: "LO-EV-DU-001",
    component: "Drive Unit",
    filed_date: "2026-10-01",
    avx_action_id: "ACTION-WARRANTY-004",
  },
];

const WARRANTY_DATA = {
  available: true,
  claims: CLAIMS,
  summary: {
    recoverable_usd: 2010.0,    // open AVX warranty items total
    // W-4 fix: use 875, not 950, so it doesn't collide with WC-FI-002's
    // paid_amount_usd=950. A WarrantyTab that shows the summary it is passed
    // ("Recovered this year: $875") would show 875, while the paid-amount
    // tests assert on 950 (WC-FI-002 only). With recovered_ytd_usd=950 the
    // two numbers were identical and showing either summary or claim data
    // produced the same screen text, making the paid-amount "appears once"
    // test fail on correct code (show_summary correct-code variant, W-4).
    recovered_ytd_usd: 875.0,
    coverage_expiring_30d_vehicles: 12,
  },
};

beforeEach(() => {
  vi.clearAllMocks();
});

// ---------------------------------------------------------------------------
// 1 — DMS claim status shown
// ---------------------------------------------------------------------------

describe("WarrantyTab — DMS claim status", () => {
  it("shows DMS claim statuses for each claim", async () => {
    const { default: WarrantyTab } = await import(/* @vite-ignore */ _warrantyTabPath);
    render(<WarrantyTab data={WARRANTY_DATA} fleetId="flt-meridian-range-001" />);

    // Each claim's status as DMS returns it.
    expect(screen.getByText("Submitted")).toBeInTheDocument();
    expect(screen.getByText("Paid")).toBeInTheDocument();
    expect(screen.getByText("Rejected")).toBeInTheDocument();
    expect(screen.getByText("Validated")).toBeInTheDocument();
  });

  it("shows all four claim ids", async () => {
    const { default: WarrantyTab } = await import(/* @vite-ignore */ _warrantyTabPath);
    render(<WarrantyTab data={WARRANTY_DATA} fleetId="flt-meridian-range-001" />);

    for (const claim of CLAIMS) {
      expect(screen.getByText(claim.claim_id)).toBeInTheDocument();
    }
  });
});

// ---------------------------------------------------------------------------
// 2 — DMS verdict text verbatim
// ---------------------------------------------------------------------------

describe("WarrantyTab — DMS verdict text verbatim", () => {
  it("shows covered verdict text word for word", async () => {
    const { default: WarrantyTab } = await import(/* @vite-ignore */ _warrantyTabPath);
    render(<WarrantyTab data={WARRANTY_DATA} fleetId="flt-meridian-range-001" />);

    // Must include the full text from DMS verbatim.
    expect(screen.getByText(new RegExp("Covered under HV Battery warranty", "i"))).toBeInTheDocument();
  });

  it("shows denied verdict reason verbatim", async () => {
    const { default: WarrantyTab } = await import(/* @vite-ignore */ _warrantyTabPath);
    render(<WarrantyTab data={WARRANTY_DATA} fleetId="flt-meridian-range-001" />);

    // The denial reason must include the key phrase from DMS verbatim.
    expect(screen.getByText(new RegExp("Labor rate exceeds the maximum flat-rate", "i"))).toBeInTheDocument();
  });

  it("shows review verdict reason verbatim", async () => {
    const { default: WarrantyTab } = await import(/* @vite-ignore */ _warrantyTabPath);
    render(<WarrantyTab data={WARRANTY_DATA} fleetId="flt-meridian-range-001" />);

    expect(screen.getByText(new RegExp("requires technical review before approval", "i"))).toBeInTheDocument();
  });

  it("does not paraphrase or shorten the verdict text (exact full text present)", async () => {
    const { default: WarrantyTab } = await import(/* @vite-ignore */ _warrantyTabPath);
    render(<WarrantyTab data={WARRANTY_DATA} fleetId="flt-meridian-range-001" />);

    // The paid claim shows its full reason verbatim — not just "Approved".
    // Use an exact-text match on the full string rather than a slice-derived
    // RegExp (a 40-character slice of VERDICT_COVERED ends in "(8 yr " which is
    // an unterminated group and throws on RegExp construction).
    expect(screen.getByText(VERDICT_COVERED)).toBeInTheDocument();
  });
});

// ---------------------------------------------------------------------------
// 3 — Paid amount from DMS
// ---------------------------------------------------------------------------

describe("WarrantyTab — paid amount from DMS", () => {
  it("shows the paid amount for a Paid claim", async () => {
    const { default: WarrantyTab } = await import(/* @vite-ignore */ _warrantyTabPath);
    render(<WarrantyTab data={WARRANTY_DATA} fleetId="flt-meridian-range-001" />);

    // WC-FI-002 paid_amount_usd = 950.00 (distinct from claimed_amount_usd = 980).
    expect(screen.getByText(/\$?\s*950/)).toBeInTheDocument();
  });

  it("does not show a paid amount for a Submitted or Rejected claim", async () => {
    const { default: WarrantyTab } = await import(/* @vite-ignore */ _warrantyTabPath);
    render(<WarrantyTab data={WARRANTY_DATA} fleetId="flt-meridian-range-001" />);

    // WC-FI-003 is Rejected with paid_amount_usd=null.
    // The paid amount 950 should appear exactly once (WC-FI-002 only).
    // Because claimed (980) and paid (950) differ, a component conflating the
    // two would show 980 here, not 950, making this test moot — which is exactly
    // why the fixture keeps them distinct.
    const matches = screen.queryAllByText(/\$?\s*950/);
    expect(matches.length).toBe(1);
  });
});

// ---------------------------------------------------------------------------
// 4 — Unavailable state
// ---------------------------------------------------------------------------

describe("WarrantyTab — unavailable state", () => {
  it("shows unavailable when data is not available", async () => {
    const { default: WarrantyTab } = await import(/* @vite-ignore */ _warrantyTabPath);
    render(<WarrantyTab data={{ available: false, claims: [], summary: null }} fleetId="flt-meridian-range-001" />);

    expect(screen.getByText(/unavailable/i)).toBeInTheDocument();
  });

  it("does not show claim ids when unavailable", async () => {
    const { default: WarrantyTab } = await import(/* @vite-ignore */ _warrantyTabPath);
    render(<WarrantyTab data={{ available: false, claims: [], summary: null }} fleetId="flt-meridian-range-001" />);

    for (const claim of CLAIMS) {
      expect(screen.queryByText(claim.claim_id)).toBeNull();
    }
  });
});


// ---------------------------------------------------------------------------
// Source-quality guards — moved from WarrantyDashboard.controls.test.tsx
// (WarrantyDashboard.tsx removed by FI spec stage-C task 6.5)
// ---------------------------------------------------------------------------

import { readFileSync } from "fs";
import { join } from "path";

const MOUNTED_SOURCES = [
  "components/recall-warranty/WarrantyTab.tsx",
  "components/recall-warranty/WarrantyPage.tsx",
  "components/recall-warranty/RecallActionQueue.tsx",
  "components/fleet-intelligence/action-queue/ActionQueuePanel.tsx",
  "components/tco/AutoApprovalRules.tsx",
  "components/alerts/maintenance/ServiceDashboard.tsx",
];
const SRC_ROOT = join(__dirname, "..", "..", "..");

describe("Recalls & Coverage and Service sources", () => {
  const read = (f: string) => readFileSync(join(SRC_ROOT, f), "utf8");

  it("have no <Link> without a target (a link with no href or onFollow is a control that does nothing)", () => {
    const opening = MOUNTED_SOURCES.flatMap((f) => [...read(f).matchAll(/<Link\b[^>]*>/g)].map((m) => ({ f, tag: m[0] })));
    expect(opening.some(({ tag }) => /href=/.test(tag))).toBe(true); // positive control: VIN links are found
    const dead = opening.filter(({ tag }) => !/\b(href|onFollow)\s*=/.test(tag)).map(({ f, tag }) => `${f}: ${tag}`);
    expect(dead).toEqual([]);
  });

  it("have no <Button> without a handler or a link", () => {
    const opening = MOUNTED_SOURCES.flatMap((f) => [...read(f).matchAll(/<Button\b[^>]*>/g)].map((m) => ({ f, tag: m[0] })));
    // positive control: Service's Refresh (onClick={fetchAlerts}) is found and passes
    expect(opening.some(({ f, tag }) => f.endsWith("ServiceDashboard.tsx") && /onClick=\{fetchAlerts\}/.test(tag))).toBe(true);
    const dead = opening.filter(({ tag }) => !/\b(onClick|href|onFollow)\s*=/.test(tag)).map(({ f, tag }) => `${f}: ${tag}`);
    expect(dead).toEqual([]);
  });
});


// S-M1: Paid column guard is tested with a Pending claim that has a non-null paid_amount_usd.
// Without the c.status === "Paid" guard, the Pending row would show the paid amount.
describe("M1: Paid column only shows for Paid claims (mutation: drop status guard)", () => {
  it("a Pending claim with non-null paid_amount_usd shows no paid amount (mutation M1 must fail)", async () => {
    const { default: WarrantyTab } = await import(/* @vite-ignore */ _warrantyTabPath);
    const { container } = render(
      <WarrantyTab
        data={{
          available: true,
          claims: [
            { claim_id: "CLM-PENDING-M1", vin: "VIN-TEST", status: "Pending",
              verdict: "requires_review", verdict_reason: "documentation needed",
              claimed_amount_usd: 400.00, paid_amount_usd: 99.00, paid_at: null },
          ],
        }}
        fleetId="flt-test"
      />,
    );
    // The 99 paid_amount_usd must NOT appear — status is Pending, not Paid
    expect(container.textContent).not.toContain("99");
    // The claimed amount 400 DOES appear
    expect(container.textContent).toContain("400");
  });
});
