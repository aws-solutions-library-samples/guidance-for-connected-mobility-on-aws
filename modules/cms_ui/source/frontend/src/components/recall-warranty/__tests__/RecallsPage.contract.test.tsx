// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Contract test — renders RecallsTab and WarrantyTab from recallApiContract.json
// and asserts every field the components show.

import React from "react";
import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

vi.mock("../../../utils/authFetch", () => ({ authFetch: vi.fn() }));
vi.mock("../../../config/api", () => ({ getApiEndpoint: () => "https://api.example.invalid" }));

import RecallsTab from "../RecallsTab";
import WarrantyTab from "../WarrantyTab";
import contract from "../recallApiContract.json";
import type { WarrantyCandidate, WarrantyClaim } from "../recallApi";

const FLEET = "flt-contract";

describe("RecallsTab — recallApiContract.json fixture", () => {
  const entry = (contract.recalls as Record<string, { status: number; body: unknown }>)[FLEET];
  const data = entry.body as Parameters<typeof RecallsTab>[0]["data"];

  it("shows campaign id and component in the header", () => {
    render(<RecallsTab data={data} fleetId={FLEET} />);
    expect(screen.getByText(/MRD-2026-004/)).toBeInTheDocument();
    expect(screen.getByText(/High-voltage battery module/i)).toBeInTheDocument();
  });

  it("shows confirmed=3 and population=7 as separate labelled counts", () => {
    render(<RecallsTab data={data} fleetId={FLEET} />);
    expect(screen.getAllByText(/confirmed/i).length).toBeGreaterThan(0);
    expect(screen.getAllByText(/population/i).length).toBeGreaterThan(0);
    expect(screen.getByText("3")).toBeInTheDocument();
    expect(screen.getByText("7")).toBeInTheDocument();
  });

  it("shows remedied count and grounded count", () => {
    render(<RecallsTab data={data} fleetId={FLEET} />);
    expect(screen.getAllByText(/remedied/i).length).toBeGreaterThan(0);
    expect(screen.getAllByText(/grounded/i).length).toBeGreaterThan(0);
  });

  it("shows the full safety_text verbatim via container.textContent", () => {
    const { container } = render(<RecallsTab data={data} fleetId={FLEET} />);
    expect(container.textContent).toContain(data.campaigns[0].safety_text);
  });

  it("shows do-not-drive notice for a do_not_drive campaign", () => {
    render(<RecallsTab data={data} fleetId={FLEET} />);
    expect(screen.getAllByText(/do not drive/i).length).toBeGreaterThan(0);
  });

  it("shows 'Unavailable' when available is false and no campaign fields", () => {
    render(<RecallsTab data={{ available: false, campaigns: [] }} fleetId={FLEET} />);
    expect(screen.getByText(/unavailable/i)).toBeInTheDocument();
    expect(screen.queryByText("3")).toBeNull();
    expect(screen.queryByText("7")).toBeNull();
  });
});

describe("WarrantyTab — recallApiContract.json fixture", () => {
  const entry = (contract.warrantyClaims as Record<string, { status: number; body: unknown }>)[FLEET];
  const data = entry.body as Parameters<typeof WarrantyTab>[0]["data"];

  it("shows both claim ids", () => {
    render(<WarrantyTab data={data} fleetId={FLEET} />);
    expect(screen.getByText("CLM-CONTRACT-001")).toBeInTheDocument();
    expect(screen.getByText("CLM-CONTRACT-002")).toBeInTheDocument();
  });

  it("shows DMS statuses verbatim", () => {
    render(<WarrantyTab data={data} fleetId={FLEET} />);
    expect(screen.getByText("Paid")).toBeInTheDocument();
    expect(screen.getByText("Pending")).toBeInTheDocument();
  });

  it("shows verdict and verdict_reason verbatim", () => {
    render(<WarrantyTab data={data} fleetId={FLEET} />);
    expect(screen.getAllByText("approved").length).toBeGreaterThan(0);
    expect(screen.getByText("valid claim — part within coverage window")).toBeInTheDocument();
    expect(screen.getByText("additional documentation requested")).toBeInTheDocument();
  });

  it("shows claimed amounts for both claims", () => {
    render(<WarrantyTab data={data} fleetId={FLEET} />);
    expect(screen.getByText(/850/)).toBeInTheDocument();
    expect(screen.getByText(/320/)).toBeInTheDocument();
  });

  it("shows paid amount only for the Paid claim (750, not for Pending)", () => {
    render(<WarrantyTab data={data} fleetId={FLEET} />);
    const matches = screen.queryAllByText(/\$?\s*750/);
    expect(matches.length).toBe(1);
  });

  it("shows each candidate's repair order, VIN, date, labor op, fault code, coverage and verdict text", () => {
    render(<WarrantyTab data={data} fleetId={FLEET} />);
    const cand = (data.candidates ?? [])[0];
    expect(cand).toBeDefined();
    expect(screen.getByText(`${cand.ro_id} · line ${cand.line_no}`)).toBeInTheDocument();
    expect(screen.getByText(cand.repair_date as string)).toBeInTheDocument();
    expect(screen.getByText(cand.labor_op as string)).toBeInTheDocument();
    expect(screen.getByText(cand.fault_code as string)).toBeInTheDocument();
    expect(screen.getByText(cand.coverage_group as string)).toBeInTheDocument();
    expect(screen.getByText(cand.verdict_reason)).toBeInTheDocument();
  });

  it("a candidate carries no amount, so no money is shown for it (DMS has none; spec D15)", () => {
    // The contract is generated through recall_source._parse_candidate: a column formatting an
    // amount the writer never sends crashed the whole tab live (issue 2026-10-14-warranty-tab-candidates-crash).
    const cand = (data.candidates ?? [])[0] as unknown as Record<string, unknown>;
    expect(Object.keys(cand).some((k) => /amount|usd/.test(k))).toBe(false);
    const { container } = render(<WarrantyTab data={{ ...data, claims: [] }} fleetId={FLEET} />);
    expect(container.textContent ?? "").not.toMatch(/\$\d/);
  });

  it("renders a claim with a null claimed amount as a dash instead of throwing", () => {
    const claims = data.claims.map((c, i) => (i === 0 ? { ...c, claimed_amount_usd: null } : c));
    render(<WarrantyTab data={{ ...data, claims, candidates: [] }} fleetId={FLEET} />);
    const row = screen.getByText("CLM-CONTRACT-001").closest("tr") as HTMLElement;
    expect(row).not.toBeNull();
    const cells = [...row.querySelectorAll("td")].map((td) => (td.textContent ?? "").trim());
    // Columns: Claim #, VIN, Status, Verdict, Verdict reason, Claimed, Amount paid.
    expect(cells[5]).toBe("—");
    expect(cells[6]).toBe("$750.00");
  });

  it("renders a candidate whose nullable fields are all null (the parser allows null) without throwing", () => {
    // _parse_candidate allows null for line_no, repair_date, labor_op, fault_code, coverage_group,
    // and _fill_vehicle_ids writes a null vehicle_id for a VIN not in the vehicles table.
    const cand = (data.candidates ?? [])[0];
    const bare = { ...cand, line_no: null, repair_date: null, labor_op: null, fault_code: null,
                   coverage_group: null, vehicle_id: null };
    render(<WarrantyTab data={{ ...data, claims: [], candidates: [bare] }} fleetId={FLEET} />);
    const row = screen.getByText(cand.ro_id).closest("tr") as HTMLElement;
    expect(row).not.toBeNull();
    expect(row.textContent ?? "").not.toContain("line");
    expect((row.textContent ?? "").split("—").length - 1).toBe(4);
    const link = row.querySelector("a[href]") as HTMLAnchorElement;
    expect(link.getAttribute("href")).toBe(`/vehicles/management/${cand.vin}`);
    expect(row.textContent ?? "").toContain(cand.verdict_reason);
  });

  it("the contract's rows are assignable to the types the tab renders from (checked by tsc / the ratchet)", () => {
    // Type-level pin, enforced by `yarn typecheck:ratchet`, not by vitest: a required field in
    // WarrantyCandidate or WarrantyClaim that the writer never sends (the 2026-10-14 crash's
    // estimated_amount_usd) makes these assignments a type error in this file.
    const body = contract.warrantyClaims["flt-contract"].body;
    const candidates: WarrantyCandidate[] = body.candidates;
    const claims: WarrantyClaim[] = body.claims;
    expect(candidates.length).toBeGreaterThan(0);
    expect(claims.length).toBeGreaterThan(0);
  });

  it("VIN links to the vehicle management page", () => {
    render(<WarrantyTab data={data} fleetId={FLEET} />);
    const links = [...document.querySelectorAll("a[href]")] as HTMLAnchorElement[];
    expect(links.some(a => a.href.includes("/vehicles/management/"))).toBe(true);
  });

  it("shows 'Unavailable' when available is false", () => {
    render(<WarrantyTab data={{ available: false, claims: [] }} fleetId={FLEET} />);
    expect(screen.getByText(/unavailable/i)).toBeInTheDocument();
    expect(screen.queryByText("CLM-CONTRACT-001")).toBeNull();
  });
});
