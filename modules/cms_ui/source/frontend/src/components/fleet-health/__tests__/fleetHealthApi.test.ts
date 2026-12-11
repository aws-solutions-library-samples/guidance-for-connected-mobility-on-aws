// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { describe, it, expect, vi, beforeEach } from "vitest";

vi.mock("../../../utils/authFetch", () => ({ authFetch: vi.fn() }));
vi.mock("../../../config/api", () => ({ getApiEndpoint: () => "https://api.test.invalid" }));

import { authFetch } from "../../../utils/authFetch";
import contract from "../fleetHealthApiContract.json";
import {
  fetchFaults,
  fetchFaultSummary,
  fetchVehicleFaults,
  fetchHealthFindings,
  fetchPmCompliance,
  fetchPmPlans,
  createPmPlan,
  updatePmPlan,
  completePmPlan,
  faultRefusalMessage,
} from "../fleetHealthApi";

const mockFetch = authFetch as ReturnType<typeof vi.fn>;

function mockResp(status: number, body: unknown): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => body,
    statusText: status === 200 ? "OK" : "Error",
  } as unknown as Response;
}

beforeEach(() => { mockFetch.mockReset(); });

// ── fetchFaults ───────────────────────────────────────────────────────────────
describe("fetchFaults — fresh (from contract)", () => {
  const body = contract.faultsFresh.body;

  beforeEach(() => { mockFetch.mockResolvedValue(mockResp(200, body)); });

  it("returns kind:ok", async () => {
    const r = await fetchFaults({ fleetId: "flt-mrd-fhc-001" });
    expect(r.kind).toBe("ok");
  });

  it("parses data[0] fields the screen renders", async () => {
    const r = await fetchFaults({ fleetId: "flt-mrd-fhc-001" });
    if (r.kind !== "ok") throw new Error("expected ok");
    const row = r.data[0];
    expect(row.vin).toBe("MRDAZ2024FHC00001");
    expect(row.code).toBe("P0A0F");
    expect(row.severityBand).toBe("p0");
    expect(row.occurrences).toBe(3);
    expect(row.system).toBe("hv_battery");
    expect(row.status).toBe("open");
    expect(row.model).toBe("Azimuth");
    expect(row.modelYear).toBe(2024);
  });

  it("includes computedAt and total", async () => {
    const r = await fetchFaults({ fleetId: "flt-mrd-fhc-001" });
    if (r.kind !== "ok") throw new Error("expected ok");
    expect(r.computedAt).toBe("2026-10-10T11:00:00+00:00");
    expect(r.total).toBe(1);
  });
});

describe("fetchFaults — stale / unavailable (from contract)", () => {
  it("returns kind:unavailable, NOT kind:ok with empty list", async () => {
    mockFetch.mockResolvedValue(mockResp(200, contract.faultsStale.body));
    const r = await fetchFaults({ fleetId: "flt-mrd-fhc-001" });
    expect(r.kind).toBe("unavailable");
    if (r.kind !== "unavailable") throw new Error();
    expect(r.reason).toBe("stale");
    expect(r.lastComputedAt).toBe("2026-10-09T11:00:00+00:00");
  });

  it("403 → kind:error", async () => {
    mockFetch.mockResolvedValue(mockResp(403, { message: "Forbidden" }));
    const r = await fetchFaults({ fleetId: "x" });
    expect(r.kind).toBe("error");
    if (r.kind !== "error") throw new Error();
    expect(r.status).toBe(403);
  });

  it("500 → kind:error", async () => {
    mockFetch.mockResolvedValue(mockResp(500, { error: "internal" }));
    const r = await fetchFaults({ fleetId: "x" });
    expect(r.kind).toBe("error");
  });

  it("body missing data → kind:error", async () => {
    mockFetch.mockResolvedValue(mockResp(200, { computedAt: "2026-10-10T11:00:00+00:00" }));
    const r = await fetchFaults({ fleetId: "x" });
    expect(r.kind).toBe("error");
  });
});


// ── query-param encoding ──────────────────────────────────────────────────────
describe("fetchFaults — query params encoded", () => {
  it("encodes fleetId, code, severity, pageToken, limit", async () => {
    mockFetch.mockResolvedValue(mockResp(200, contract.faultsFresh.body));
    await fetchFaults({ fleetId: "flt a&b", code: "P0A0F", severity: "p0", pageToken: "tok=1", limit: 50 });
    const url = mockFetch.mock.calls[0][0] as string;
    expect(url).toContain("fleetId=flt+a%26b");
    expect(url).toContain("code=P0A0F");
    expect(url).toContain("severity=p0");
    expect(url).toContain("pageToken=tok%3D1");
    expect(url).toContain("limit=50");
  });
});

// ── fetchFaultSummary ─────────────────────────────────────────────────────────
describe("fetchFaultSummary — fresh (from contract)", () => {
  const body = contract.faultsSummaryFresh.body;

  it("returns kind:ok with data[0] fields", async () => {
    mockFetch.mockResolvedValue(mockResp(200, body));
    const r = await fetchFaultSummary("flt-mrd-fhc-001");
    expect(r.kind).toBe("ok");
    if (r.kind !== "ok") throw new Error();
    const row = r.data[0];
    expect(row.code).toBe("P0A0F");
    expect(row.vehiclesOpen).toBe(1);
    expect(row.vehiclesGrounded).toBe(1);
    expect(r.groundedVehicles).toBe(1);
    expect(r.computedAt).toBe("2026-10-10T11:00:00+00:00");
  });

  it("encodes fleetId in URL", async () => {
    mockFetch.mockResolvedValue(mockResp(200, body));
    await fetchFaultSummary("flt x");
    const url = mockFetch.mock.calls[0][0] as string;
    expect(url).toContain("/faults/summary");
    expect(url).toContain("fleetId=flt+x");
  });
});

// ── fetchVehicleFaults ────────────────────────────────────────────────────────
describe("fetchVehicleFaults — from contract", () => {
  const body = contract.vehicleFaults["MRDAZ2024FHC00001"].body;

  it("returns kind:ok with vin and data[0] fields", async () => {
    mockFetch.mockResolvedValue(mockResp(200, body));
    const r = await fetchVehicleFaults("MRDAZ2024FHC00001", "flt-mrd-fhc-001");
    expect(r.kind).toBe("ok");
    if (r.kind !== "ok") throw new Error();
    expect(r.vin).toBe("MRDAZ2024FHC00001");
    expect(r.data[0].code).toBe("P0A0F");
    expect(r.data[0].severityBand).toBe("p0");
    expect(r.data[0].occurrences).toBe(3);
  });

  it("VIN is URI-encoded in path", async () => {
    mockFetch.mockResolvedValue(mockResp(200, body));
    await fetchVehicleFaults("VIN/TEST", "flt-1");
    const url = mockFetch.mock.calls[0][0] as string;
    expect(url).toContain("/vehicles/VIN%2FTEST/faults");
  });

  it("body missing vin → kind:error", async () => {
    mockFetch.mockResolvedValue(mockResp(200, { data: [] }));
    const r = await fetchVehicleFaults("V", "f");
    expect(r.kind).toBe("error");
  });
});

// ── fetchHealthFindings ───────────────────────────────────────────────────────
describe("fetchHealthFindings — fresh (from contract)", () => {
  const body = contract.healthFindingsFresh.body;

  it("returns kind:ok with summary and data[0] fields", async () => {
    mockFetch.mockResolvedValue(mockResp(200, body));
    const r = await fetchHealthFindings({ fleetId: "flt-mrd-fhc-001" });
    expect(r.kind).toBe("ok");
    if (r.kind !== "ok") throw new Error();
    expect(r.summary.attention).toBe(1);
    expect(r.total).toBe(1);
    const row = r.data[0];
    expect(row.findingId).toBe("FIND-FHC-001");
    expect(row.kind).toBe("tire_wear");
    expect(row.severity).toBe("attention");
    expect(row.headline).toContain("Left front tire");
    expect(row.evidence[0].metric).toBe("tread_depth_mm");
  });

  it("missing summary → kind:error", async () => {
    mockFetch.mockResolvedValue(mockResp(200, { data: [] }));
    const r = await fetchHealthFindings({ fleetId: "x" });
    expect(r.kind).toBe("error");
  });
});


// ── fetchPmCompliance ─────────────────────────────────────────────────────────
describe("fetchPmCompliance — fresh (from contract)", () => {
  const body = contract.pmComplianceFresh.body;

  it("returns kind:ok with summary and data rows", async () => {
    mockFetch.mockResolvedValue(mockResp(200, body));
    const r = await fetchPmCompliance({ fleetId: "flt-mrd-fhc-001" });
    expect(r.kind).toBe("ok");
    if (r.kind !== "ok") throw new Error();
    expect(r.total).toBe(4);
    expect(r.summary!.byStatus.overdue).toBe(1);
    const row = r.data[0];
    expect(row.taskCode).toBe("TIRE_ROTATION");
    expect(row.status).toBe("overdue");
    expect(row.basis).toBe("mileage");
  });

  it("summary null (counts unknown) is ok; a missing summary is a malformed body", async () => {
    mockFetch.mockResolvedValue(mockResp(200, { ...body, summary: null }));
    const known = await fetchPmCompliance({ fleetId: "flt-mrd-fhc-001" });
    expect(known.kind).toBe("ok");
    if (known.kind === "ok") expect(known.summary).toBeNull();
    const { summary: _drop, ...noSummary } = body as Record<string, unknown>;
    mockFetch.mockResolvedValue(mockResp(200, noSummary));
    const missing = await fetchPmCompliance({ fleetId: "flt-mrd-fhc-001" });
    expect(missing.kind).toBe("error");
  });

  it("unavailable → kind:unavailable (not empty list)", async () => {
    mockFetch.mockResolvedValue(mockResp(200, contract.pmComplianceUnavailable.body));
    const r = await fetchPmCompliance({ fleetId: "flt-mrd-fhc-001" });
    expect(r.kind).toBe("unavailable");
    if (r.kind !== "unavailable") throw new Error();
    expect(r.reason).toBe("not_computed");
    expect(r.lastComputedAt).toBeNull();
  });

  it("encodes taskCode and status params", async () => {
    mockFetch.mockResolvedValue(mockResp(200, body));
    await fetchPmCompliance({ fleetId: "flt-1", taskCode: "TIRE_ROTATION", status: "overdue" });
    const url = mockFetch.mock.calls[0][0] as string;
    expect(url).toContain("taskCode=TIRE_ROTATION");
    expect(url).toContain("status=overdue");
  });
});

// ── fetchPmPlans ──────────────────────────────────────────────────────────────
describe("fetchPmPlans — from contract", () => {
  it("empty list → kind:ok with data:[]", async () => {
    mockFetch.mockResolvedValue(mockResp(200, contract.pmPlansListEmpty.body));
    const r = await fetchPmPlans("flt-mrd-fhc-001");
    expect(r.kind).toBe("ok");
    if (r.kind !== "ok") throw new Error();
    expect(r.data).toHaveLength(0);
  });

  it("returns kind:ok with plan fields", async () => {
    mockFetch.mockResolvedValue(mockResp(200, contract.pmPlansList.body));
    const r = await fetchPmPlans("flt-mrd-fhc-001");
    expect(r.kind).toBe("ok");
    if (r.kind !== "ok") throw new Error();
    const plan = r.data[0];
    expect(plan.planId).toBe("plan-aaaabbbb-cccc-dddd-eeee-ffffaaaabbbb");
    expect(plan.taskCode).toBe("TIRE_ROTATION");
    expect(plan.basis).toBe("mileage");
    expect(plan.intervalValue).toBe(15000);
    expect(plan.appliesTo.powertrains).toEqual(["ev"]);
  });

  it("encodes vehicleId when provided", async () => {
    mockFetch.mockResolvedValue(mockResp(200, contract.pmPlansListEmpty.body));
    await fetchPmPlans("flt-1", "VEH/1");
    const url = mockFetch.mock.calls[0][0] as string;
    expect(url).toContain("vehicleId=VEH%2F1");
  });
});

// ── createPmPlan ──────────────────────────────────────────────────────────────
describe("createPmPlan", () => {
  it("sends POST with JSON body and returns ok:true with planId", async () => {
    mockFetch.mockResolvedValue(mockResp(201, contract.pmPlansCreate201.body));
    const payload = { fleetId: "flt-mrd-fhc-001", taskCode: "TIRE_ROTATION" };
    const r = await createPmPlan(payload);
    expect(r.ok).toBe(true);
    if (!r.ok) throw new Error();
    expect(r.planId).toBe("plan-aaaabbbb-cccc-dddd-eeee-ffffaaaabbbb");
    const [url, init] = mockFetch.mock.calls[0] as [string, RequestInit];
    expect(url).toContain("/pm/plans");
    expect(init.method).toBe("POST");
    expect(JSON.parse(init.body as string)).toEqual(payload);
  });

  it("server error → ok:false with status and message", async () => {
    mockFetch.mockResolvedValue(mockResp(422, { error: "invalid body" }));
    const r = await createPmPlan({});
    expect(r.ok).toBe(false);
    if (r.ok) throw new Error();
    expect(r.status).toBe(422);
    expect(r.message).toBe("invalid body");
  });
});


// ── updatePmPlan ──────────────────────────────────────────────────────────────
describe("updatePmPlan", () => {
  it("sends PUT to correct path with fleetId QS and returns ok:true", async () => {
    mockFetch.mockResolvedValue(mockResp(200, contract.pmPlansUpdate200.body));
    const r = await updatePmPlan("plan-aaaabbbb-cccc-dddd-eeee-ffffaaaabbbb", "flt-mrd-fhc-001", { intervalValue: 20000 });
    expect(r.ok).toBe(true);
    if (!r.ok) throw new Error();
    expect(r.planId).toBe("plan-aaaabbbb-cccc-dddd-eeee-ffffaaaabbbb");
    expect(r.intervalValue).toBe(20000);
    const [url, init] = mockFetch.mock.calls[0] as [string, RequestInit];
    expect(url).toContain("/pm/plans/plan-aaaabbbb");
    expect(url).toContain("fleetId=flt-mrd-fhc-001");
    expect(init.method).toBe("PUT");
  });

  it("encodes planId with special chars", async () => {
    mockFetch.mockResolvedValue(mockResp(200, contract.pmPlansUpdate200.body));
    await updatePmPlan("plan/test", "flt-1", {});
    const url = mockFetch.mock.calls[0][0] as string;
    expect(url).toContain("/pm/plans/plan%2Ftest");
  });
});

// ── completePmPlan ────────────────────────────────────────────────────────────
describe("completePmPlan", () => {
  it("sends POST to /complete path and returns ok:true with planId and completion", async () => {
    mockFetch.mockResolvedValue(mockResp(200, contract.pmPlansComplete200.body));
    const body = { vehicleId: "VEH-MFHC-0001", completedDate: "2026-10-10" };
    const r = await completePmPlan("plan-aaaabbbb-cccc-dddd-eeee-ffffaaaabbbb", body);
    expect(r.ok).toBe(true);
    if (!r.ok) throw new Error();
    expect(r.planId).toBe("plan-aaaabbbb-cccc-dddd-eeee-ffffaaaabbbb");
    expect(r.completion.vehicleId).toBe("VEH-MFHC-0001");
    expect(r.completion.source).toBe("operator");
    const [url, init] = mockFetch.mock.calls[0] as [string, RequestInit];
    expect(url).toContain("/pm/plans/plan-aaaabbbb-cccc-dddd-eeee-ffffaaaabbbb/complete");
    expect(init.method).toBe("POST");
  });
});

// ── faultRefusalMessage ───────────────────────────────────────────────────────
describe("faultRefusalMessage", () => {
  it("returns message from 409 body", () => {
    const msg = faultRefusalMessage(contract.groundingsRts409FaultNotRepaired.body);
    expect(msg).toBe("No repair is recorded for P0A0F yet.");
  });

  it("returns fallback for null body", () => {
    const msg = faultRefusalMessage(null);
    expect(msg).toBe("Cannot return vehicle to service.");
  });
});

// ── network error ─────────────────────────────────────────────────────────────
describe("network error → kind:error status 0", () => {
  it("fetchFaults network failure", async () => {
    mockFetch.mockRejectedValue(new Error("offline"));
    const r = await fetchFaults({ fleetId: "x" });
    expect(r.kind).toBe("error");
    if (r.kind !== "error") throw new Error();
    expect(r.status).toBe(0);
    expect(r.message).toBe("network_error");
  });

  it("createPmPlan network failure → ok:false status 0", async () => {
    mockFetch.mockRejectedValue(new Error("offline"));
    const r = await createPmPlan({});
    expect(r.ok).toBe(false);
    if (r.ok) throw new Error();
    expect(r.status).toBe(0);
  });
});
