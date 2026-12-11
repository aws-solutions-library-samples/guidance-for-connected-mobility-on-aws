// SPDX-License-Identifier: Apache-2.0

/**
 * Every `api/commands/*` URL must be built from the **commands** API base, never
 * from the UI API base.
 *
 * Issue: `issues/2026-09-29-dtc-commands-posted-to-ui-api-host/`. Three sites
 * (`ClearDTCModal`, and two in `VehicleDTCsTable`) built their URL as
 * `${getApiEndpoint()}api/commands/${vehicleId}`. `getApiEndpoint()` returns the
 * **UI** API (`cms-{stage}-ui`), which has no `/api/commands` resource — the
 * request fell through its `/{proxy+}` to the main API Lambda and came back
 * `404 {"error":"Endpoint not found"}`. Clear-DTC, Full Scan and per-ECU Read DTCs
 * were all dead, and the attestation payload on a clear was silently never
 * recorded.
 *
 * Why a SOURCE assertion, and why scanning rather than three explicit cases.
 * The pre-existing suites DID cover these components and DID assert the request
 * URL — `ClearDTCModal.test.tsx:203` and `VehicleDTCsTable.sovd.test.tsx:198`
 * both use `toContain`/`stringContaining` on the **path**. A path assertion
 * cannot distinguish the two hosts, so the defect shipped with green tests. The
 * missing property was never "does it call /api/commands" but "which host does it
 * reach", and adding three more per-component cases would guard the three sites
 * that have already been fixed while leaving the next one unguarded. This scans
 * instead, so a newly-written fourth site is covered the day it is written.
 *
 * Deliberately NOT asserted here: that the base is non-empty at runtime.
 * `getCommandsApiBase()` returns `''` when `runtimeConfig.commandsApiEndpoint` is
 * unset, yielding a relative `/api/commands/...`. That is the module's documented
 * fallback and is covered by `utils/api-config.test.ts`; conflating it with host
 * selection would make this test fail for an unrelated reason.
 */
import { readFileSync, readdirSync, statSync } from 'node:fs';
import { join } from 'node:path';
import { describe, expect, it } from 'vitest';

const SRC_ROOT = join(__dirname, '..', '..');

/** Bases that resolve to the UI API — never valid for an api/commands URL. */
const UI_API_ACCESSORS = ['getApiEndpoint'];

function sourceFiles(dir: string, acc: string[] = []): string[] {
  for (const entry of readdirSync(dir)) {
    const full = join(dir, entry);
    if (statSync(full).isDirectory()) {
      if (entry === '__tests__' || entry === 'node_modules' || entry === 'mock') continue;
      sourceFiles(full, acc);
      continue;
    }
    if (!/\.tsx?$/.test(entry)) continue;
    if (/\.test\.tsx?$/.test(entry) || /\.d\.ts$/.test(entry)) continue;
    acc.push(full);
  }
  return acc;
}

/**
 * Identifiers interpolated immediately before an `api/commands` path segment.
 *
 * Matches both URL shapes in use:
 *   `${base}/api/commands/...`  (leading slash on the path — base has none)
 *   `${base}api/commands/...`   (no slash — base carries a trailing one)
 * The second shape is the bug's signature, but the identifier is what is judged,
 * not the slash.
 */
function commandsUrlBases(text: string): string[] {
  const found: string[] = [];
  const re = /\$\{\s*([A-Za-z_$][\w$]*)\s*(?:\(\s*\))?\s*\}\/?api\/commands/g;
  let m: RegExpExecArray | null;
  while ((m = re.exec(text)) !== null) found.push(m[1]);
  return found;
}

/**
 * Resolve an identifier to the source text of its definition, so the definition
 * can be judged for which base it returns.
 *
 * Handles both forms in use: a `const` binding, and a `function` declaration.
 * The function form is not incidental — `sovdScanClient.resolveApiBase()` wraps
 * `getCommandsApiBase()` in a try/catch, and a const-only resolver reports that
 * correct site as a violation.
 */
function definitionText(text: string, name: string): string | null {
  const constMatch = text.match(
    new RegExp(`(?:const|let|var)\\s+${name}\\s*=\\s*([^;\\n]+)`),
  );
  if (constMatch) return constMatch[1];

  const fnMatch = text.match(new RegExp(`function\\s+${name}\\s*\\([^)]*\\)[^{]*\\{`));
  if (fnMatch?.index !== undefined) {
    const rest = text.slice(fnMatch.index);
    const end = rest.search(/\n\}/);
    return end === -1 ? rest : rest.slice(0, end);
  }

  return null;
}

describe('api/commands URLs are built from the commands API base', () => {
  const files = sourceFiles(SRC_ROOT).filter(f =>
    readFileSync(f, 'utf8').includes('api/commands'),
  );

  it('finds the call sites it claims to guard (anti-vacuity)', () => {
    // If this fails, the scanner stopped matching real code and every assertion
    // below is passing on an empty set.
    const withBases = files.filter(f => commandsUrlBases(readFileSync(f, 'utf8')).length > 0);
    expect(withBases.length).toBeGreaterThanOrEqual(3);
  });

  it('never builds an api/commands URL from a UI-API base', () => {
    const violations: string[] = [];

    for (const file of files) {
      const text = readFileSync(file, 'utf8');
      for (const base of commandsUrlBases(text)) {
        const def = definitionText(text, base);
        // An unresolvable base is reported, not skipped — silence here is how the
        // original defect would slip through a "best effort" check.
        if (def === null) {
          violations.push(`${file}: base \`${base}\` has no resolvable definition`);
          continue;
        }
        for (const accessor of UI_API_ACCESSORS) {
          if (def.includes(accessor)) {
            violations.push(`${file}: api/commands URL built from \`${base}\` -> ${accessor}`);
          }
        }
      }
    }

    expect(violations).toEqual([]);
  });
});
