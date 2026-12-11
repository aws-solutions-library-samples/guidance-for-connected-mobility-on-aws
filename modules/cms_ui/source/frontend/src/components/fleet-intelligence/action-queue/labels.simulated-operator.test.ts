// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Spec D10f: "simulated_fleet_operator" surfaces on every decider label.
// Tests all three surfaces so a future surface bypassing deciderLabel is caught.

import { describe, expect, it } from "vitest";
import { deciderLabel, decidedBySentence, groundedByKindLabel } from "./labels";
import { activityAgent } from "../overview/fiApiSources";
import type { QueueDecision, ActivityEvent } from "./actionQueueApi";

// ── helpers ──────────────────────────────────────────────────────────────────

function mkDecision(over: Partial<QueueDecision>): QueueDecision {
  return {
    actionId: "ACT-1", findingId: "FIND-1", actionKind: "acknowledge_only",
    targetSystem: "none", status: "approved", decision: "approved",
    decidedByKind: null, decidedByYou: false, decidedByName: null,
    createdAt: null, updatedAt: null, targetRef: null, auditTrail: [],
    ...over,
  };
}

function mkDecidedEvent(kind: string | null): ActivityEvent {
  return {
    type: "decided",
    at: "2026-11-02T10:00:00Z",
    findingId: "FIND-1",
    actionId: "ACT-1",
    feature: "fleet_health",
    decision: "approved",
    decidedByKind: kind,
    decidedByName: null,
  };
}

// ── deciderLabel ─────────────────────────────────────────────────────────────

describe("deciderLabel", () => {
  it("rule → 'Auto-approval rule'", () => {
    expect(deciderLabel("rule")).toBe("Auto-approval rule");
  });
  it("operator → 'Fleet operator'", () => {
    expect(deciderLabel("operator")).toBe("Fleet operator");
  });
  it("simulated_fleet_operator → 'Simulated fleet operator'", () => {
    /** L2 mutant: map to 'User' instead → fails here. */
    expect(deciderLabel("simulated_fleet_operator")).toBe("Simulated fleet operator");
  });
  it("user → 'User'", () => {
    expect(deciderLabel("user")).toBe("User");
  });
  it("unknown/null → 'User' fallback", () => {
    expect(deciderLabel(null)).toBe("User");
    expect(deciderLabel(undefined)).toBe("User");
    expect(deciderLabel("something_else")).toBe("User");
  });
});

// ── decidedBySentence ────────────────────────────────────────────────────────

describe("decidedBySentence – simulated_fleet_operator", () => {
  it("approved by simulated fleet operator produces the right sentence", () => {
    const d = mkDecision({ decidedByKind: "simulated_fleet_operator", decidedByYou: false });
    expect(decidedBySentence(d)).toBe("Approved by the simulated fleet operator");
  });

  it("name is ignored for simulated kind — no person to surface", () => {
    // A name should never appear for the simulated kind even if accidentally set.
    const d = mkDecision({
      decidedByKind: "simulated_fleet_operator",
      decidedByName: "Stand-in Operator",
      decidedByYou: false,
    });
    expect(decidedBySentence(d)).not.toContain("Stand-in Operator");
    expect(decidedBySentence(d)).toBe("Approved by the simulated fleet operator");
  });

  // Existing sentences must be unchanged.
  it("operator with no name still shows 'a fleet operator'", () => {
    expect(decidedBySentence(mkDecision({ decidedByKind: "operator", decidedByName: null }))).toBe(
      "Approved by a fleet operator"
    );
  });
  it("rule still shows 'an auto-approval rule'", () => {
    expect(decidedBySentence(mkDecision({ decidedByKind: "rule", decidedByName: null }))).toBe(
      "Approved by an auto-approval rule"
    );
  });
  it("user still shows 'a user'", () => {
    expect(decidedBySentence(mkDecision({ decidedByKind: "user", decidedByName: null }))).toBe(
      "Approved by a user"
    );
  });
  it("decidedByYou overrides kind including simulated", () => {
    const d = mkDecision({ decidedByKind: "simulated_fleet_operator", decidedByYou: true });
    expect(decidedBySentence(d)).toBe("Approved by you");
  });
});

// ── activityAgent ─────────────────────────────────────────────────────────────

describe("activityAgent – simulated_fleet_operator", () => {
  const agentLabels = new Map<string, string>();

  it("simulated_fleet_operator decided event → 'Simulated fleet operator'", () => {
    /** L2 mutant: activityAgent falls through to 'User' → fails here. */
    expect(activityAgent(mkDecidedEvent("simulated_fleet_operator"), agentLabels)).toBe(
      "Simulated fleet operator"
    );
  });

  it("rule decided event → 'Auto-approval rule'", () => {
    expect(activityAgent(mkDecidedEvent("rule"), agentLabels)).toBe("Auto-approval rule");
  });

  it("operator decided event → 'Fleet operator'", () => {
    expect(activityAgent(mkDecidedEvent("operator"), agentLabels)).toBe("Fleet operator");
  });

  it("user decided event → 'User'", () => {
    expect(activityAgent(mkDecidedEvent("user"), agentLabels)).toBe("User");
  });

  it("null kind decided event → 'User' fallback", () => {
    expect(activityAgent(mkDecidedEvent(null), agentLabels)).toBe("User");
  });
});

// ── grounding-history column label ───────────────────────────────────────────
// Imported from labels.ts (via ServiceRecallsTab.tsx) so L3 mutant (always 'Fleet operator') is caught.

describe("grounding-history groundedBy column label", () => {
  it("simulated_fleet_operator → 'Simulated fleet operator'", () => {
    /** L3 mutant: groundedByKindLabel always returns 'Fleet operator' → fails here. */
    expect(groundedByKindLabel("simulated_fleet_operator")).toBe("Simulated fleet operator");
  });
  it("null → 'Fleet operator'", () => {
    expect(groundedByKindLabel(null)).toBe("Fleet operator");
  });
  it("undefined → 'Fleet operator'", () => {
    expect(groundedByKindLabel(undefined)).toBe("Fleet operator");
  });
  it("operator → 'Fleet operator'", () => {
    expect(groundedByKindLabel("operator")).toBe("Fleet operator");
  });
});
