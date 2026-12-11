// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * The label maps cover exactly the codes the backend defines, read from the
 * backend's own files, so a code added there fails here before it reaches a
 * screen as "Unknown (...)".
 */

import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";

import dataSharingContract from "../../../../api/__fixtures__/data-sharing-contract.json";
import grantsContract from "../../../../api/__fixtures__/grants-contract.json";
import productsContract from "../../../../api/__fixtures__/products-contract.json";
import {
  CONSENT_CHANNEL_LABELS,
  CONSENT_EVENT_LABELS,
  CONSENT_REQUIREMENT_LABELS,
  CONSENT_STATE_LABELS,
  DATA_CATEGORY_LABELS,
  DELIVERY_MODE_LABELS,
  DSR_DUE_RULE_LABELS,
  DSR_REGIME_LABELS,
  DSR_STATE_LABELS,
  DSR_TYPE_LABELS,
  FLEET_TYPE_LABELS,
  GRANT_STATE_LABELS,
  PRODUCT_STATUS_LABELS,
  PURPOSE_LABELS,
  RECIPIENT_CATEGORY_LABELS,
  SENSITIVE_DATA_CATEGORIES,
  SUBJECT_TYPE_LABELS,
  WITHHELD_REASON_LABELS,
  labelFor,
} from "../dataSharingFormat";

const SUBS_LIB = resolve(__dirname, "../../../../../../../services/connectors/subscriptions/_lib");

function pyTuple(file: string, name: string): string[] {
  const src = readFileSync(resolve(SUBS_LIB, file), "utf8");
  const m = new RegExp(`^${name}[^=]*=\\s*\\(([^)]*)\\)`, "m").exec(src);
  if (!m) throw new Error(`${name} not found in ${file}`);
  return [...m[1].matchAll(/"([a-z_]+)"/g)].map((x) => x[1]);
}

function pySrc(file: string): string {
  return readFileSync(resolve(SUBS_LIB, file), "utf8");
}

function pyReasons(): string[] {
  // An annotation (`REASON_X: Final = "x"`) is allowed, so a new constant can't hide.
  return [...pySrc("entitlement.py").matchAll(/^REASON_[A-Z_]+\s*(?::[^=\n]+)?=\s*"([a-z_]+)"/gm)].map(
    (x) => x[1],
  );
}

/** `DSR_DUE: dict[...] = {"ccpa": ("days", 45), ...}` as [regime, unit, amount]. */
function pyDsrDue(): [string, string, number][] {
  const m = /^DSR_DUE[^=]*=\s*\{([^}]*)\}/m.exec(pySrc("consent.py"));
  if (!m) throw new Error("DSR_DUE not found in consent.py");
  return [...m[1].matchAll(/"([a-z]+)":\s*\("([a-z]+)",\s*(\d+)\)/g)].map((x) => [x[1], x[2], Number(x[3])]);
}

/** The values `_validate_subject_key` returns. */
function pySubjectTypes(): string[] {
  const src = pySrc("consent.py");
  const start = src.indexOf("def _validate_subject_key");
  const end = src.indexOf("\ndef ", start + 1);
  if (start < 0) throw new Error("_validate_subject_key not found in consent.py");
  return [...src.slice(start, end).matchAll(/return "([a-z_]+)"/g)].map((x) => x[1]);
}

const contractValues = (doc: unknown, key: string): string[] =>
  [...new Set([...JSON.stringify(doc).matchAll(new RegExp(`"${key}":"([^"]+)"`, "g"))].map((x) => x[1]))];

const sorted = (xs: Iterable<string>) => [...xs].sort();

describe("dataSharingFormat covers the backend's codes", () => {
  const body = productsContract.products.body;

  it("purposes match products.json", () => {
    expect(sorted(Object.keys(PURPOSE_LABELS))).toEqual(sorted(body.purposes));
  });

  it("recipient categories match products.json", () => {
    expect(sorted(Object.keys(RECIPIENT_CATEGORY_LABELS))).toEqual(
      sorted(body.recipient_categories),
    );
  });

  it("every product data category has a label, and the sensitive set is the restricted one", () => {
    const used = new Set(body.products.flatMap((p) => p.data_categories));
    for (const c of used) expect(DATA_CATEGORY_LABELS).toHaveProperty(c);
    const m = /^SENSITIVE_CATEGORIES[^=]*=\s*frozenset\(\{([^}]*)\}\)/m.exec(pySrc("entitlement.py"));
    if (!m) throw new Error("SENSITIVE_CATEGORIES not found in entitlement.py");
    expect(sorted(SENSITIVE_DATA_CATEGORIES)).toEqual(sorted([...m[1].matchAll(/"([a-z_]+)"/g)].map((x) => x[1])));
  });

  it("withheld reasons match entitlement.py's REASON_ constants", () => {
    const reasons = pyReasons();
    expect(reasons.length).toBeGreaterThanOrEqual(9);
    expect(sorted(Object.keys(WITHHELD_REASON_LABELS))).toEqual(sorted(reasons));
  });

  it("consent channels and DSR codes match consent.py", () => {
    expect(sorted(Object.keys(CONSENT_CHANNEL_LABELS))).toEqual(sorted(pyTuple("consent.py", "CHANNELS")));
    expect(sorted(Object.keys(DSR_TYPE_LABELS))).toEqual(sorted(pyTuple("consent.py", "_DSR_REQUEST_TYPES")));
    expect(sorted(Object.keys(DSR_STATE_LABELS))).toEqual(sorted(pyTuple("consent.py", "_DSR_STATES")));
  });

  it("DSR regimes and due windows match consent.py DSR_DUE", () => {
    const due = pyDsrDue();
    expect(due.length).toBeGreaterThanOrEqual(2);
    expect(sorted(Object.keys(DSR_REGIME_LABELS))).toEqual(sorted(due.map(([r]) => r)));
    expect(sorted(Object.keys(DSR_DUE_RULE_LABELS))).toEqual(sorted(due.map(([r]) => r)));
    for (const [regime, unit, n] of due) {
      const words =
        unit === "days" ? `${n} days` : unit === "months" && n === 1 ? "One month" : `${n} ${unit}`;
      expect(DSR_DUE_RULE_LABELS[regime]).toBe(words);
    }
  });

  it("consent states, history events and subject types match consent.py", () => {
    const states = pyTuple("consent.py", "_CONSENT_STATES");
    expect(sorted(Object.keys(CONSENT_STATE_LABELS))).toEqual(sorted([...states, "none"]));
    expect(sorted(Object.keys(CONSENT_EVENT_LABELS))).toEqual(sorted(states));
    for (const e of contractValues(dataSharingContract, "event")) expect(CONSENT_EVENT_LABELS).toHaveProperty(e);
    expect(sorted(Object.keys(SUBJECT_TYPE_LABELS))).toEqual(sorted(pySubjectTypes()));
  });

  it("grant states are the five the grants route returns (also the Grants filter values)", () => {
    const rows = grantsContract.list.body.rows as { state: string }[];
    expect(sorted(Object.keys(GRANT_STATE_LABELS))).toEqual(sorted(new Set(rows.map((r) => r.state))));
  });

  it("every fleet type in the grants contract has a label", () => {
    const types = contractValues(grantsContract, "fleet_type");
    expect(types.length).toBeGreaterThan(0);
    for (const t of types) expect(FLEET_TYPE_LABELS).toHaveProperty(t);
  });

  it("every product's status, delivery mode and consent requirement has a label", () => {
    for (const p of body.products as { status: string; delivery_mode: string; consent_requirement: string }[]) {
      expect(PRODUCT_STATUS_LABELS).toHaveProperty(p.status);
      expect(DELIVERY_MODE_LABELS).toHaveProperty(p.delivery_mode);
      expect(CONSENT_REQUIREMENT_LABELS).toHaveProperty(p.consent_requirement);
    }
  });
});

describe("labelFor", () => {
  it("returns the label, an Unknown marker, or a dash", () => {
    expect(labelFor(PURPOSE_LABELS, "insurance")).toBe("Insurance");
    expect(labelFor(PURPOSE_LABELS, "astrology")).toBe("Unknown (astrology)");
    expect(labelFor(PURPOSE_LABELS, null)).toBe("—");
    expect(labelFor(PURPOSE_LABELS, "")).toBe("—");
    // Not fooled by inherited keys.
    expect(labelFor(PURPOSE_LABELS, "toString")).toBe("Unknown (toString)");
  });
});
