// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// Red-phase tests for `deriveSourceLine` and the campaign pill (`showTelemetryPill`)
// in `vehicleStatus.ts`.
//
// Spec: `.kiro/specs/2026-10-22-vehicle-data-consistency/` § D5 and decision 7.
// Implementing task: 6.1 (screens). Backend check: task 2.4.
//
// All tests are wrapped in `it.fails` — vitest's strict xfail. While the body
// throws (function not yet exported), the test passes green. Once the function
// lands and the assertion passes, `it.fails` reports XPASS; drop the wrapper then.
//
// The two functions being tested live in the EXISTING `vehicleStatus.ts`. The module
// import succeeds; the functions are not exported yet. Loading via a runtime-
// resolved string path prevents vite:import-analysis from hoisting the import to
// transform time.
//
// Pinned interface (to be exported from vehicleStatus.ts in task 6.1):
//
//   export interface SourceLineInput {
//     /** 'vehicle-telemetry' | 'cloud-telemetry' — the fleet-expected path */
//     dataSource?: string | null;
//     /** Roster row: null means the roster read FAILED (no source line for any car,
//      *  not even a cloud-feed car). Use { onRoster: false } for a car explicitly
//      *  off the roster. */
//     liveTier?: { onRoster: boolean; mode?: 'fwe' | 'mqtt_direct' | null } | null;
//     /** Epoch ms of the most recent message from the onboard path (FleetWise or MQTT) */
//     onboardLastMsgAt?: number | null;
//     /** Tag on that message: 'fleetwise' | 'mqtt_direct' | other */
//     onboardLastMsgSource?: string | null;
//     /** Epoch ms of the most recent message from the carmaker cloud feed */
//     feedLastMsgAt?: number | null;
//     /** Reference epoch ms for the 15-minute threshold (default: Date.now()).
//      *  Pass explicitly in tests to avoid wall-clock drift. */
//     now?: number;
//   }
//
//   export interface SourceLine {
//     /** First line, e.g. "Onboard device, live" */
//     primary: string;
//     /** Second line, e.g. "FleetWise Edge agent" */
//     secondary: string;
//   }
//
//   /** Returns null for history-only cars with no device (no source line shown). */
//   export function deriveSourceLine(input: SourceLineInput): SourceLine | null
//
//   export interface TelemetryPillInput {
//     /** Only an explicit false means no certificate; undefined = not reported. */
//     hasCertificate?: boolean;
//     /** Onboard path mode from liveTier (null or undefined = not on roster / unknown). */
//     liveTierMode?: 'fwe' | 'mqtt_direct' | null;
//     /** Backend campaign-cover result: true=covered, false=not covered, null=unknown. */
//     hasCampaign: boolean | null | undefined;
//   }
//
//   // Pill = hasCertificate === true
//   //      AND liveTierMode === 'fwe'
//   //      AND hasCampaign === false
//   //
//   // decisions.md 2026-10-22 ~18:30Z: pill is about capability ("unless there is an IoT
//   // certificate and it CAN use FWE to collect data"), not agent liveness.
//   // fweAgentActive removed from the interface: check-ins never arrive tagged
//   // source:'fleetwise' without an active data-collection campaign, so the field
//   // could never be true for the car the pill exists for — fix-notes/F2.3.md.
//
//   /** Whether to show the "Telemetry not being collected" pill (decision 7). */
//   export function showTelemetryPill(input: TelemetryPillInput): boolean

import { describe, expect, it } from 'vitest';

// The module exists; the functions are not exported yet.
// eslint-disable-next-line @typescript-eslint/no-inferrable-types
const _statusModPath: string = '../vehicleStatus';

// ── Helpers ──────────────────────────────────────────────────────────────────

const NOW = Date.now();

/** Returns epoch ms that is `minutes` minutes in the past. */
function minsAgo(minutes: number): number {
  return NOW - minutes * 60 * 1000;
}

/** Calls deriveSourceLine from the module, throwing if the export is absent. */
async function loadFn(): Promise<{
  deriveSourceLine: (...args: unknown[]) => unknown;
  showTelemetryPill: (...args: unknown[]) => unknown;
}> {
  const mod = (await import(/* @vite-ignore */ _statusModPath)) as Record<string, unknown>;
  if (typeof mod['deriveSourceLine'] !== 'function') {
    throw new TypeError('deriveSourceLine is not exported from vehicleStatus');
  }
  if (typeof mod['showTelemetryPill'] !== 'function') {
    throw new TypeError('showTelemetryPill is not exported from vehicleStatus');
  }
  return {
    deriveSourceLine: mod['deriveSourceLine'] as (...args: unknown[]) => unknown,
    showTelemetryPill: mod['showTelemetryPill'] as (...args: unknown[]) => unknown,
  };
}

// ── Source-line cases (spec § D5 table) ──────────────────────────────────────

describe('deriveSourceLine — spec § D5 table (task 1.3 red phase)', () => {
  // Row 1: on the roster, sending, MQTT-direct
  it('roster MQTT-direct sending → "Onboard device, live" / "Live simulator"', async () => {
    const { deriveSourceLine } = await loadFn();
    const result = deriveSourceLine({
      dataSource: 'vehicle-telemetry',
      liveTier: { onRoster: true, mode: 'mqtt_direct' },
      onboardLastMsgAt: minsAgo(1),
      onboardLastMsgSource: 'mqtt_direct',
      now: NOW,
    }) as { primary: string; secondary: string } | null;
    expect(result).not.toBeNull();
    expect(result?.primary).toBe('Onboard device, live');
    expect(result?.secondary).toBe('Live simulator');
  });

  // Row 2: FWE agent actively sending (source: fleetwise, within last 15 min)
  it('FWE agent sending ≤15 min → "Onboard device, live" / "FleetWise Edge agent"', async () => {
    const { deriveSourceLine } = await loadFn();
    const result = deriveSourceLine({
      dataSource: 'vehicle-telemetry',
      liveTier: { onRoster: false },   // off roster, but FWE is live
      onboardLastMsgAt: minsAgo(5),
      onboardLastMsgSource: 'fleetwise',
      now: NOW,
    }) as { primary: string; secondary: string } | null;
    expect(result).not.toBeNull();
    expect(result?.primary).toBe('Onboard device, live');
    expect(result?.secondary).toBe('FleetWise Edge agent');
  });

  // Row 3a: onboard device last sent >15 min ago, MQTT — "last received"
  it('roster off-duty (MQTT) → "Onboard device, last received <date>"', async () => {
    const { deriveSourceLine } = await loadFn();
    const lastAt = minsAgo(120);
    const result = deriveSourceLine({
      dataSource: 'vehicle-telemetry',
      liveTier: { onRoster: true, mode: 'mqtt_direct' },
      onboardLastMsgAt: lastAt,
      onboardLastMsgSource: 'mqtt_direct',
      now: NOW,
    }) as { primary: string; secondary: string } | null;
    // "disconnected, on roster" — shows last received date
    expect(result).not.toBeNull();
    expect(result?.primary).toContain('Onboard device, last received');
    expect(result?.primary).not.toContain('live');
    expect(result?.secondary).toBe('Live simulator');
    // The date is in the primary line; check it's a recognisable date string
    expect(result?.primary).toMatch(/\d{1,2}[/\-]\d{1,2}|[A-Z][a-z]{2}\s+\d{1,2}/);
  });

  // Row 3b: FWE agent stopped >15 min ago — "last received" with FWE second line
  it('FWE agent stopped >15 min → "Onboard device, last received <date>" / "FleetWise Edge agent"', async () => {
    const { deriveSourceLine } = await loadFn();
    const lastAt = minsAgo(30);
    const result = deriveSourceLine({
      dataSource: 'vehicle-telemetry',
      liveTier: { onRoster: true, mode: 'fwe' },
      onboardLastMsgAt: lastAt,
      onboardLastMsgSource: 'fleetwise',
      now: NOW,
    }) as { primary: string; secondary: string } | null;
    expect(result).not.toBeNull();
    expect(result?.primary).toContain('Onboard device, last received');
    expect(result?.secondary).toBe('FleetWise Edge agent');
  });

  // Row 4: carmaker cloud feed, data received.
  // liveTier is { onRoster: false } — an explicit off-roster answer — NOT null.
  // null means the roster READ FAILED, which suppresses the source line for any car.
  // A cloud-feed car is explicitly not on the onboard roster; use { onRoster: false }.
  it('cloud feed with data → "Carmaker cloud feed, last received <date>"', async () => {
    const { deriveSourceLine } = await loadFn();
    const feedAt = minsAgo(60 * 24);  // 24 h ago
    const result = deriveSourceLine({
      dataSource: 'cloud-telemetry',
      liveTier: { onRoster: false },    // off-roster answer (not a failed read)
      feedLastMsgAt: feedAt,
    }) as { primary: string; secondary: string } | null;
    expect(result).not.toBeNull();
    expect(result?.primary).toContain('Carmaker cloud feed, last received');
    expect(result?.primary).not.toContain('live');
  });

  // Row 5: carmaker cloud feed, nothing received yet (also off-roster answer, not null).
  it('cloud feed, no data → "Carmaker cloud feed, nothing received yet"', async () => {
    const { deriveSourceLine } = await loadFn();
    const result = deriveSourceLine({
      dataSource: 'cloud-telemetry',
      liveTier: { onRoster: false },    // off-roster answer (not a failed read)
      feedLastMsgAt: null,
    }) as { primary: string; secondary: string } | null;
    expect(result).not.toBeNull();
    expect(result?.primary).toBe('Carmaker cloud feed, nothing received yet');
  });

  // Row 6a: history-only onboard car with no device
  // No onboard messages AND not on roster → null (no source line shown).
  // Mutation: "always return a line" → test fails when null is not returned.
  it('history-only onboard car, no messages, not on roster → null', async () => {
    const { deriveSourceLine } = await loadFn();
    expect(
      deriveSourceLine({
        dataSource: 'vehicle-telemetry',
        liveTier: { onRoster: false },
        onboardLastMsgAt: null,
        onboardLastMsgSource: null,
      }),
    ).toBeNull();
  });

  // Row 6b: cloud-typed car with no feed messages → "nothing received yet", NOT null.
  // A cloud-feed car always has a source line even when no data has arrived yet.
  // Mutation: "return null for all no-message cases" → test fails when "nothing received yet" is absent.
  it('cloud-typed car, never received anything → NOT null (shows "nothing received yet")', async () => {
    const { deriveSourceLine } = await loadFn();
    const result = deriveSourceLine({
      dataSource: 'cloud-telemetry',
      liveTier: { onRoster: false },
      feedLastMsgAt: null,
    });
    expect(result).not.toBeNull();
    expect((result as { primary: string } | null)?.primary).toBe(
      'Carmaker cloud feed, nothing received yet',
    );
  });

  // W3: legacy 'cloud-oem1' enters the same cloud rows 4-5 as 'cloud-telemetry'.
  // Mutation: "only match cloud-telemetry literally" → both tests below produce null
  //   (falls through isCloud to the onboard-at branch) → .toContain/'nothing received' fails.
  it('legacy cloud-oem1 with feed data → carmaker cloud feed, last received', async () => {
    const { deriveSourceLine } = await loadFn();
    const result = deriveSourceLine({
      dataSource: 'cloud-oem1',
      liveTier: { onRoster: false },
      feedLastMsgAt: minsAgo(60),
      now: NOW,
    }) as { primary: string } | null;
    expect(result).not.toBeNull();
    expect(result?.primary).toContain('Carmaker cloud feed, last received');
  });

  it('legacy cloud-oem1 with no feed data → carmaker cloud feed, nothing received yet', async () => {
    const { deriveSourceLine } = await loadFn();
    const result = deriveSourceLine({
      dataSource: 'cloud-oem1',
      liveTier: { onRoster: false },
      feedLastMsgAt: null,
    }) as { primary: string } | null;
    expect(result).not.toBeNull();
    expect(result?.primary).toBe('Carmaker cloud feed, nothing received yet');
  });

  // 15-minute FWE boundary (decision 7 / § D5 row 2 vs row 3).
  // Pass `now: NOW` so both threshold checks use the same reference epoch,
  // not a wall-clock read that may drift 1-2 ms from when `minsAgo()` ran.
  // Mutation: "use 20-minute threshold" → 14m59s case flips to "last received".
  it('FWE agent 14m59s ago → live; 15m01s ago → last received', async () => {
    const { deriveSourceLine } = await loadFn();
    const FOURTEEN_MIN_59S_AGO = NOW - (14 * 60 + 59) * 1000;
    const FIFTEEN_MIN_01S_AGO = NOW - (15 * 60 + 1) * 1000;
    const fweBase = {
      dataSource: 'vehicle-telemetry',
      liveTier: { onRoster: false },
      onboardLastMsgSource: 'fleetwise',
      now: NOW,
    };
    const justLive = deriveSourceLine({ ...fweBase, onboardLastMsgAt: FOURTEEN_MIN_59S_AGO }) as { primary: string } | null;
    expect(justLive?.primary).toBe('Onboard device, live');

    const justOver = deriveSourceLine({ ...fweBase, onboardLastMsgAt: FIFTEEN_MIN_01S_AGO }) as { primary: string } | null;
    expect(justOver?.primary).toContain('Onboard device, last received');
  });

  // S3: pin the exact 15:00 boundary (code uses `<`, so exactly 15 min is "last received").
  // Title: "≤15 min → live" in the previous test is imprecise — this nails the boundary.
  // Mutation: change `<` to `<=` → exactly-15-min flips to "live" → test fails.
  it('FWE message exactly 15 min old → "last received" (boundary: < not <=)', async () => {
    const { deriveSourceLine } = await loadFn();
    const EXACTLY_15_MIN_AGO = NOW - 15 * 60 * 1000;   // now - onboardAt === 900000ms (not < 900000)
    const result = deriveSourceLine({
      dataSource: 'vehicle-telemetry',
      liveTier: { onRoster: false },
      onboardLastMsgSource: 'fleetwise',
      onboardLastMsgAt: EXACTLY_15_MIN_AGO,
      now: NOW,
    }) as { primary: string } | null;
    expect(result?.primary).toContain('Onboard device, last received');
    expect(result?.primary).not.toContain('live');
  });

  // Fail-safe: liveTier null or missing = roster read failed → null regardless of other fields.
  // Unlike Row 6a (no messages), this car HAS a fresh onboard message — the null is purely
  // because the roster answer is absent. Treating "unknown roster" as "off-roster" would pass
  // the message-based check and return a source line; this test rejects that.
  // Mutation: "treat missing liveTier as off-roster" → test fails when null is not returned.
  it('roster read failed (liveTier: undefined) with fresh message → null (fail safe)', async () => {
    const { deriveSourceLine } = await loadFn();
    expect(
      deriveSourceLine({
        dataSource: 'vehicle-telemetry',
        liveTier: undefined,           // roster read never returned
        onboardLastMsgAt: minsAgo(1),  // fresh message — confirms null is from failed read, not no message
        onboardLastMsgSource: 'mqtt_direct',
        now: NOW,
      }),
    ).toBeNull();
  });

  // W3: liveTier: null (explicit null, not missing) is also a failed-read signal.
  // The pinned interface documents null separately from undefined so that a future
  // implementation cannot treat null as { onRoster: false } (explicit off-roster answer).
  // Mutation: "treat null as off-roster" → off-roster + fresh MQTT msg → non-null line
  //   returned → toBeNull() fails → mutant caught.
  it('roster read failed (liveTier: null) with fresh message → null (fail safe)', async () => {
    const { deriveSourceLine } = await loadFn();
    expect(
      deriveSourceLine({
        dataSource: 'vehicle-telemetry',
        liveTier: null,                // explicit null = roster read returned nothing
        onboardLastMsgAt: minsAgo(1),
        onboardLastMsgSource: 'mqtt_direct',
        now: NOW,
      }),
    ).toBeNull();
  });
});

// ── Campaign pill (decision 7) ────────────────────────────────────────────────

describe('showTelemetryPill — decision 7 (task 1.3 red phase)', () => {
  // Pill = hasCertificate === true AND liveTierMode === 'fwe' AND hasCampaign === false
  // (decisions.md 2026-10-22 ~18:30Z; fweAgentActive removed per fix-notes/F2.3.md)
  //
  // One mutant per condition (scratch: /tmp/2026-10-22-vehicle-data-consistency-f34/):
  //   M_cert:     drop hasCertificate check → caught by test t4 (no-cert → false)
  //   M_path:     !== 'mqtt_direct' instead of === 'fwe' → caught by test t5 (null → false)
  //   M_campaign: treat null as false → caught by test t7 (null → false)

  // MQTT-direct live car with certificate → pill never shown (Q1 approved: MQTT-direct skip)
  it('MQTT-direct live car with certificate → no pill', async () => {
    const { showTelemetryPill } = await loadFn();
    // MQTT-direct, cert present, no campaign
    const shown = showTelemetryPill({
      hasCertificate: true,
      liveTierMode: 'mqtt_direct',
      hasCampaign: false,
    });
    expect(shown).toBe(false);
  });

  // FleetWise live car with a campaign covering it → no pill
  it('FWE live car covered by a campaign → no pill', async () => {
    const { showTelemetryPill } = await loadFn();
    const shown = showTelemetryPill({
      hasCertificate: true,
      liveTierMode: 'fwe',
      hasCampaign: true,       // covered
    });
    expect(shown).toBe(false);
  });

  // FleetWise live car with no covering campaign → pill shown
  // Mutation: "ignore hasCampaign" (always false) → test fails when pill is absent.
  it('FWE live car with cert and no campaign → pill shown', async () => {
    const { showTelemetryPill } = await loadFn();
    const shown = showTelemetryPill({
      hasCertificate: true,
      liveTierMode: 'fwe',
      hasCampaign: false,      // not covered
    });
    expect(shown).toBe(true);
  });

  // W4 / per-condition cases ─────────────────────────────────────────────────

  // t4: FWE car WITHOUT a certificate → no pill regardless of campaign status.
  // Mutation M_cert: drop hasCertificate check → this test catches it (got true, expected false).
  it('FWE car without a certificate → no pill (cert prerequisite not met)', async () => {
    const { showTelemetryPill } = await loadFn();
    const shown = showTelemetryPill({
      hasCertificate: false,   // no certificate
      liveTierMode: 'fwe',
      hasCampaign: false,
    });
    expect(shown).toBe(false);
  });

  // t5: FWE agent car that is off the roster (liveTierMode: null) → no pill.
  // null means the car has no assigned mode; it is not on the confirmed FWE path.
  // Mutation M_path: use !== 'mqtt_direct' → null !== 'mqtt_direct' = true → pill
  // shown → toBe(false) fails → mutant caught.
  it('FWE agent off the roster (liveTierMode: null) → no pill', async () => {
    const { showTelemetryPill } = await loadFn();
    const shown = showTelemetryPill({
      hasCertificate: true,
      liveTierMode: null,       // not on roster / unknown mode
      hasCampaign: false,
    });
    expect(shown).toBe(false);
  });

  // t5b: Off-roster car whose last onboard message is tagged 'fleetwise' — the
  // second branch of decision 7's condition 2 (decisions 2026-10-24 ~15:40Z).
  // liveTierMode: null = explicitly off roster (not a failed read, which is undefined).
  // Mutation: remove onboardLastMsgSource === 'fleetwise' check → t5 catches it
  // (liveTierMode: null, no source → still false).
  it('off-roster car with fleetwise evidence + cert + no campaign → pill (off-roster FWE)', async () => {
    const { showTelemetryPill } = await loadFn();
    const shown = showTelemetryPill({
      hasCertificate: true,
      liveTierMode: null,
      onboardLastMsgSource: 'fleetwise',
      hasCampaign: false,
    });
    expect(shown).toBe(true);
  });

  // t6: History-only / carmaker-feed car with a certificate → no pill.
  // The pill is only for FleetWise cars (liveTierMode: 'fwe'). A cloud-feed car or a
  // history-only car has no FWE collection path and cannot be helped by a campaign.
  it('history-only car with a certificate → no pill (not a FleetWise car)', async () => {
    const { showTelemetryPill } = await loadFn();
    const shown = showTelemetryPill({
      hasCertificate: true,
      liveTierMode: undefined,  // not on roster at all
      hasCampaign: false,
    });
    expect(shown).toBe(false);
  });

  // t7: hasCampaign: null → "Couldn't verify" state → no pill.
  // Uncertain state must not raise a false alarm (decisions.md 18:30Z: "hasCampaign null shows no pill").
  // Mutation M_campaign: treat null as false (hasCampaign !== true) → null treated as
  // not-covered → pill shown → toBe(false) fails → mutant caught.
  it('hasCampaign: null ("Couldn\'t verify") → no pill shown', async () => {
    const { showTelemetryPill } = await loadFn();
    const shown = showTelemetryPill({
      hasCertificate: true,
      liveTierMode: 'fwe',
      hasCampaign: null,        // unknown
    });
    expect(shown).toBe(false);
  });
});

// ── Fixture-based tests (vehicle-contract-5.1.json) ──────────────────────────
// Each case is rendered from the real handler's output; `now` is pinned per
// fixture so the 15-minute FWE threshold is deterministic.

import fixture from '../../__fixtures__/vehicle-contract-5.1.json';

// b_live_fwe_fresh: FWE message is ~1761177600999; we pass now = msg + 5 min.
const FWE_NOW = fixture.b_live_fwe_fresh.onboardLastMsgAt + 5 * 60 * 1000;
// c_onboard_stale: last MQTT msg is ~1760659200000; now is 6+ days later.
const STALE_NOW = fixture.b_live_fwe_fresh.onboardLastMsgAt;

describe('deriveSourceLine — fixture cases (vehicle-contract-5.1.json)', () => {
  it('(a) history-only car: no messages, not on roster → null', async () => {
    const { deriveSourceLine } = await loadFn();
    const car = fixture.a_history_only;
    expect(deriveSourceLine({
      dataSource: car.dataSource,
      liveTier: car.liveTier,
      onboardLastMsgAt: car.onboardLastMsgAt,
      onboardLastMsgSource: car.onboardLastMsgSource,
      feedLastMsgAt: car.feedLastMsgAt,
    })).toBeNull();
  });

  it('(b) FWE fresh message → "Onboard device, live" / "FleetWise Edge agent"', async () => {
    const { deriveSourceLine } = await loadFn();
    const car = fixture.b_live_fwe_fresh;
    const result = deriveSourceLine({
      dataSource: car.dataSource,
      liveTier: car.liveTier,
      onboardLastMsgAt: car.onboardLastMsgAt,
      onboardLastMsgSource: car.onboardLastMsgSource,
      feedLastMsgAt: car.feedLastMsgAt,
      now: FWE_NOW,
    }) as { primary: string; secondary: string } | null;
    expect(result).not.toBeNull();
    expect(result?.primary).toBe('Onboard device, live');
    expect(result?.secondary).toBe('FleetWise Edge agent');
  });

  it('(c) stale onboard MQTT message → "Onboard device, last received <date>"', async () => {
    const { deriveSourceLine } = await loadFn();
    const car = fixture.c_onboard_stale;
    const result = deriveSourceLine({
      dataSource: car.dataSource,
      liveTier: car.liveTier,
      onboardLastMsgAt: car.onboardLastMsgAt,
      onboardLastMsgSource: car.onboardLastMsgSource,
      feedLastMsgAt: car.feedLastMsgAt,
      now: STALE_NOW,
    }) as { primary: string; secondary: string } | null;
    expect(result).not.toBeNull();
    expect(result?.primary).toContain('Onboard device, last received');
    expect(result?.secondary).toBe('Live simulator');
  });

  it('(d) cloud feed with data → "Carmaker cloud feed, last received <date>"', async () => {
    const { deriveSourceLine } = await loadFn();
    const car = fixture.d_cloud_feed;
    const result = deriveSourceLine({
      dataSource: car.dataSource,
      liveTier: car.liveTier,
      onboardLastMsgAt: car.onboardLastMsgAt,
      onboardLastMsgSource: car.onboardLastMsgSource,
      feedLastMsgAt: car.feedLastMsgAt,
    }) as { primary: string; secondary: string } | null;
    expect(result).not.toBeNull();
    expect(result?.primary).toContain('Carmaker cloud feed, last received');
  });

  it('(e) no snapshot, no messages → null', async () => {
    const { deriveSourceLine } = await loadFn();
    const car = fixture.e_no_snapshot;
    expect(deriveSourceLine({
      dataSource: car.dataSource,
      liveTier: car.liveTier,
      onboardLastMsgAt: car.onboardLastMsgAt,
      onboardLastMsgSource: car.onboardLastMsgSource,
      feedLastMsgAt: car.feedLastMsgAt,
    })).toBeNull();
  });

  it('(f) snapshot error, no messages → null', async () => {
    const { deriveSourceLine } = await loadFn();
    const car = fixture.f_snap_error;
    expect(deriveSourceLine({
      dataSource: car.dataSource,
      liveTier: car.liveTier,
      onboardLastMsgAt: car.onboardLastMsgAt,
      onboardLastMsgSource: car.onboardLastMsgSource,
      feedLastMsgAt: car.feedLastMsgAt,
    })).toBeNull();
  });
});
