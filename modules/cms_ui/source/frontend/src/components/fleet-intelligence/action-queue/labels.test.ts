// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
import { describe, expect, it } from "vitest";
import { canDecideQueue, decidedBySentence, errorSentence, namesHave } from "./labels";
import type { QueueDecision } from "./actionQueueApi";

describe("labels", () => {
  it("API Gateway's own 504 reads as 'may have been recorded, reload'", () => {
    expect(errorSentence("request_failed", 504)).toBe(errorSentence("avx_unreachable", 504));
    expect(errorSentence("request_failed", 504)).toMatch(/may have been recorded, so reload/);
  });

  it("an unknown code is a sentence with the status, never the code", () => {
    expect(errorSentence("weird_code", 418)).toBe("The request didn't go through (HTTP 418).");
  });

  it("names agents with the right verb", () => {
    expect(namesHave(["A"])).toBe("A has");
    expect(namesHave(["A", "B"])).toBe("A and B have");
    expect(namesHave(["A", "B", "C"])).toBe("A, B and C have");
  });

  it("follows main_api's write gate", () => {
    const r = (o: Partial<{ isAdmin: boolean; isOperator: boolean; isViewer: boolean; isGuest: boolean }>) =>
      canDecideQueue({ isAdmin: false, isOperator: false, isViewer: false, isGuest: false, ...o });
    expect(r({ isOperator: true })).toBe(true);
    expect(r({ isAdmin: true })).toBe(true);
    expect(r({ isAdmin: true, isViewer: true })).toBe(false);
    expect(r({ isGuest: true })).toBe(false);
    expect(r({})).toBe(false);
  });
});

// ── G7: decidedBySentence with decidedByName ─────────────────────────────────

/** Minimal QueueDecision for decidedBySentence tests. */
function mkDecision(over: Partial<QueueDecision>): QueueDecision {
  return {
    actionId: "ACT-1", findingId: "FIND-1", actionKind: "acknowledge_only",
    targetSystem: "none", status: "approved", decision: "approved",
    decidedByKind: "operator", decidedByYou: false,
    decidedByName: null,
    createdAt: null, updatedAt: null, targetRef: null, auditTrail: [],
    ...over,
  };
}

describe("decidedBySentence (G7: decider name)", () => {
  it("shows the resolved name when decidedByName is present and not decidedByYou", () => {
    // Catches M-c (email fall-back) by asserting the exact name from the field.
    const d = mkDecision({ decidedByName: "Alice Arora", decidedByYou: false });
    expect(decidedBySentence(d)).toBe("Approved by Alice Arora");
  });

  it("'Approved by you' overrides the name when decidedByYou is true", () => {
    // The 'you' path takes precedence even when a name is present.
    const d = mkDecision({ decidedByName: "Alice Arora", decidedByYou: true });
    expect(decidedBySentence(d)).toBe("Approved by you");
  });

  it("falls back to 'a fleet operator' when name is null for operator kind", () => {
    // No name resolved: keep current generic text.
    const d = mkDecision({ decidedByName: null, decidedByKind: "operator", decidedByYou: false });
    expect(decidedBySentence(d)).toBe("Approved by a fleet operator");
  });

  it("falls back to 'a user' when name is null for user kind", () => {
    const d = mkDecision({ decidedByName: null, decidedByKind: "user", decidedByYou: false });
    expect(decidedBySentence(d)).toBe("Approved by a user");
  });

  it("rule decisions are unaffected (no name ever set for rules)", () => {
    const d = mkDecision({ decidedByName: null, decidedByKind: "rule", decidedByYou: false });
    expect(decidedBySentence(d)).toBe("Approved by an auto-approval rule");
  });

  it("rule decision with a name set still shows 'an auto-approval rule', not the name", () => {
    // Catches: dropping the `d.decidedByKind !== "rule"` guard in decidedBySentence.
    // Without the guard, a rule decision with a non-null name would show the name,
    // which would expose a rule's internal sub/identifier as a person's name.
    const d = mkDecision({ decidedByName: "ShouldNotAppear", decidedByKind: "rule", decidedByYou: false });
    expect(decidedBySentence(d)).toBe("Approved by an auto-approval rule");
    expect(decidedBySentence(d)).not.toContain("ShouldNotAppear");
  });
});
