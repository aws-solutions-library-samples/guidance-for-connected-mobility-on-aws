// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// T4.3 red-phase guard: VIN column must show vehicle_id when the vin field is blank.
//
// Spec 2026-10-26-fi-screens-fix-batch § Design § Group 4 T4.3.
// The WarrantyClaim type declares `vin: string` but the API can return an empty
// string (older rows whose VIN was never back-filled). The pre-fix cell renders
// {c.vin} directly — an empty string shows as a blank link. The fix shows
// `c.vin || c.vehicle_id` so the operator sees the internal id rather than nothing.

import React from "react";
import { render, screen } from "@testing-library/react";
import { describe, it, expect, vi } from "vitest";

vi.mock("../../../utils/authFetch", () => ({ authFetch: vi.fn() }));
vi.mock("../../../config/api", () => ({ getApiEndpoint: () => "https://api.example.invalid" }));

// Dynamic import path so Vite's import-analysis does not resolve the module at
// transform time (same pattern as WarrantyTab.dms.test.tsx).
// eslint-disable-next-line @typescript-eslint/no-inferrable-types
const _warrantyTabPath: string = "../WarrantyTab";

// ---------------------------------------------------------------------------
// Fixtures
// ---------------------------------------------------------------------------

const BLANK_VIN_CLAIM = {
  claim_id: "WC-BLANK-VIN-001",
  vin: "",           // empty string — the field that triggers the blank cell
  vehicle_id: "VEH-MRDN-BLANK-001",
  status: "Submitted",
  verdict: null,
  verdict_reason: null,
  claimed_amount_usd: 500.0,
  paid_amount_usd: null,
};

const REAL_VIN_CLAIM = {
  claim_id: "WC-REAL-VIN-002",
  vin: "MRDNAZ2024REF002",
  vehicle_id: "MRDN0000000000002",
  status: "Paid",
  verdict: "Covered",
  verdict_reason: "Within warranty",
  claimed_amount_usd: 800.0,
  paid_amount_usd: 750.0,
};

// ---------------------------------------------------------------------------
// T4.3 VIN column: blank-vin claim shows vehicle_id (M-T4.3-vin-blank)
// ---------------------------------------------------------------------------

describe("WarrantyTab — T4.3 VIN column blank fix", () => {
  it("M-T4.3-vin-blank: shows vehicle_id as link text when vin is empty (mutant: revert to c.vin alone → this test FAILS)", async () => {
    // RED before fix: WarrantyTab renders {c.vin} which is "" → no visible text.
    // GREEN after fix: renders {c.vin || c.vehicle_id} → "VEH-MRDN-BLANK-001".
    //
    // Mutation guard (per ~/.kiro/steering/testing.md):
    //   Mutant: change cell back to `{c.vin}` → cell shows empty string →
    //   getByText("VEH-MRDN-BLANK-001") finds nothing → this test FAILs. ✓
    const { default: WarrantyTab } = await import(/* @vite-ignore */ _warrantyTabPath);
    const data = {
      available: true,
      claims: [BLANK_VIN_CLAIM],
    };
    render(<WarrantyTab data={data} fleetId="flt-test" />);
    // The link text must be the vehicle_id when vin is blank.
    expect(screen.getByRole("link", { name: "VEH-MRDN-BLANK-001" })).toBeInTheDocument();
  }, 15_000);

  it("shows the real VIN when vin is non-empty (regression guard)", async () => {
    const { default: WarrantyTab } = await import(/* @vite-ignore */ _warrantyTabPath);
    const data = {
      available: true,
      claims: [REAL_VIN_CLAIM],
    };
    render(<WarrantyTab data={data} fleetId="flt-test" />);
    // When vin is populated the VIN itself is the link text, not vehicle_id.
    expect(screen.getByRole("link", { name: "MRDNAZ2024REF002" })).toBeInTheDocument();
  });
});
