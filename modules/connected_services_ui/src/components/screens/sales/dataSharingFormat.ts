// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Words for the data-sharing codes the subscriptions API returns.
 *
 * Spec `.kiro/specs/2026-11-09-cs-data-products/` (Group 5). One place for every
 * label the Data Products detail, Grants, Consent & Privacy and vehicle-record
 * screens show, so a code never reaches the screen raw and two screens never word
 * the same code differently.
 *
 * Unknown codes are shown as "Unknown (<code>)" rather than hidden: the API may add
 * a code before the portal learns it, and a dropped row would misstate a count.
 */

/** Product purposes (`products.json` `purposes`). */
export const PURPOSE_LABELS: Readonly<Record<string, string>> = {
  fleet_operations: "Fleet operations",
  insurance: "Insurance",
  energy_and_charging: "Energy and charging",
  service_and_repair: "Service and repair",
  mapping: "Mapping",
};

/**
 * Why a record was held back from a subscriber. Codes and precedence are the
 * entitlement rule's (decisions.md 2026-11-09 ~19:20Z); the words say what the
 * operator can do about it.
 */
export const WITHHELD_REASON_LABELS: Readonly<Record<string, string>> = {
  recipient_barred: "Subscriber type may not receive this product",
  inactive: "Product or subscription not active",
  not_enrolled: "Car not in the subscription",
  not_in_product_format: "Record not in the product's format",
  not_granted: "Car not granted for this product",
  ownership_changed: "Car changed owner since its grant",
  consent_revoked: "Owner revoked consent",
  no_consent: "No consent for this purpose",
  below_min_group: "Group too small to share",
};

/** Grant row states (`GET /admin/grants`). */
export const GRANT_STATE_LABELS: Readonly<Record<string, string>> = {
  granted: "Granted",
  enrolled: "Granted, in a subscription",
  unclaimed: "Granted, not in a subscription",
  expired: "Expired",
  revoked: "Revoked",
};

/** Consent states, per purpose (`_lib/consent.py` `_CONSENT_STATES`, plus the grants route's `none`). */
export const CONSENT_STATE_LABELS: Readonly<Record<string, string>> = {
  granted: "Consented",
  revoked: "Revoked",
  none: "No consent",
};

/**
 * Consent history events (`_lib/consent.py` writes the new state as `event`), so the
 * codes are `_CONSENT_STATES`.
 */
export const CONSENT_EVENT_LABELS: Readonly<Record<string, string>> = {
  granted: "Consent given",
  revoked: "Consent revoked",
};

/** Whose consent covers a car (`subject_type`, as `_lib/consent.py` `_validate_subject_key` returns it). */
export const SUBJECT_TYPE_LABELS: Readonly<Record<string, string>> = {
  owner: "Owner",
  fleet_customer: "Fleet customer's agreement",
};

/** Subscriber types (`products.json` `recipient_categories`). */
export const RECIPIENT_CATEGORY_LABELS: Readonly<Record<string, string>> = {
  fleet_platform: "Fleet platform",
  insurer: "Insurer",
  energy_partner: "Energy partner",
  repair_network: "Repair network",
  consumer_reporting: "Consumer reporting agency",
};

/** Data categories (`products.json` `data_categories`). */
export const DATA_CATEGORY_LABELS: Readonly<Record<string, string>> = {
  vehicle_telemetry: "Vehicle telemetry",
  precise_location: "Precise location",
  driving_behavior: "Driving behavior",
  charging_sessions: "Charging sessions",
  vehicle_diagnostics: "Vehicle diagnostics",
};

/** Categories that need explicit purpose consent (spec D7). */
export const SENSITIVE_DATA_CATEGORIES: ReadonlySet<string> = new Set([
  "precise_location",
  "driving_behavior",
]);

/** Product sheet `consent_requirement` (`products.json`). */
export const CONSENT_REQUIREMENT_LABELS: Readonly<Record<string, string>> = {
  explicit_purpose: "Explicit consent for this purpose",
  standard: "Standard terms",
  none: "None",
};

/** Consent channels (`_lib/consent.py` `CHANNELS`). */
export const CONSENT_CHANNEL_LABELS: Readonly<Record<string, string>> = {
  companion_app: "Companion app",
  fleet_agreement: "Fleet agreement",
  // DEALER-AGGREGATE-OK: a consent channel code from the API (where an owner gave
  // consent), not a dealer workflow; the portal only labels it.
  dealer: "Dealer",
  call_center: "Call center",
};

/** Product sheet `status` (`products.json`; the Data Products list's own states). */
export const PRODUCT_STATUS_LABELS: Readonly<Record<string, string>> = {
  active: "Active",
  inactive: "Inactive",
  suspended: "Suspended",
};

/** Product sheet `delivery_mode` (`products.json`). */
export const DELIVERY_MODE_LABELS: Readonly<Record<string, string>> = {
  rest_pull: "REST pull (subscriber polls)",
};

/**
 * CMS fleet types (`fleetType` on the fleets table, as the grants route returns it in
 * `fleet_type`). The Fleet Intelligence vocabulary
 * (`services/fleet_intelligence/vehicle_record.py` `_VALID_FLEET_TYPES`) plus
 * `commercial`.
 */
export const FLEET_TYPE_LABELS: Readonly<Record<string, string>> = {
  rental: "Rental",
  delivery: "Delivery",
  field: "Field",
  field_service: "Field service",
  public: "Public",
  city: "City",
  commercial: "Commercial",
};

/** Data subject requests (`_lib/consent.py`). */
export const DSR_TYPE_LABELS: Readonly<Record<string, string>> = {
  access: "Access",
  deletion: "Deletion",
  opt_out_of_sharing: "Opt out of sharing",
};

/** DSR regimes (`_lib/consent.py` `DSR_DUE` keys). */
export const DSR_REGIME_LABELS: Readonly<Record<string, string>> = {
  ccpa: "CCPA",
  gdpr: "GDPR",
};

export const DSR_STATE_LABELS: Readonly<Record<string, string>> = {
  received: "Received",
  in_progress: "In progress",
  completed: "Completed",
  rejected: "Rejected",
};

/**
 * Due-date windows per regime, as the API computes them (`_lib/consent.py` `DSR_DUE`,
 * pinned by a test). They are general knowledge, not legal advice: the screen that
 * shows them says so once, in `DSR_DUE_NOTE`, rather than on every row.
 */
export const DSR_DUE_RULE_LABELS: Readonly<Record<string, string>> = {
  ccpa: "45 days",
  gdpr: "One month",
};

/** Shown once above the data subject request log. */
export const DSR_DUE_NOTE =
  "Due dates follow each regime's response window from the day a request is received. Check the windows against current law before relying on them.";

/** A count with thousands separators ("4,250"), or "—" for a missing value. */
export function formatCount(n: number | null | undefined): string {
  if (n === null || n === undefined || !Number.isFinite(n)) return "—";
  return n.toLocaleString("en-US");
}

/** Label for `code` from `labels`, or "Unknown (<code>)"; "—" for null/empty. */
export function labelFor(
  labels: Readonly<Record<string, string>>,
  code: string | null | undefined,
): string {
  if (code === null || code === undefined || code === "") return "—";
  return Object.prototype.hasOwnProperty.call(labels, code) ? labels[code] : `Unknown (${code})`;
}
