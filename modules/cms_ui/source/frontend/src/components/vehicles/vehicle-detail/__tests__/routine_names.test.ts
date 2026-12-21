// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * routine_names.ts: every catalog routine has a readable name, and the fallback
 * never shows a raw id. Issue 2026-11-10-cms-diagnostics-routine-raw-ids.
 *
 * The catalog lives in Python (`services/_shared/routine_catalog.py`); the parity
 * test reads it so an id added there without a name here fails CI instead of
 * reaching the Diagnostics tab as "Run some_new_test".
 */

import { readFileSync } from 'fs';
import { resolve } from 'path';
import { describe, expect, it } from 'vitest';
import { ROUTINE_NAMES, routineDisplayName } from '../routine_names';

const CATALOG_PY = resolve(__dirname, '../../../../../../../../../services/_shared/routine_catalog.py');

function catalogIds(): Set<string> {
  const src = readFileSync(CATALOG_PY, 'utf8');
  // Every catalog entry is built by `_r("<routine_id>", <safety class>[, reason])`,
  // sometimes with the id on the next line.
  const ids = [...src.matchAll(/\b_r\(\s*"([a-z0-9_]+)"/g)].map(m => m[1]);
  return new Set(ids);
}

describe('ROUTINE_NAMES matches the routine catalog', () => {
  it('reads the catalog (precondition: the parser finds the known entries)', () => {
    const ids = catalogIds();
    // Fails loudly if the path or the _r(...) shape changes, rather than
    // comparing two empty sets.
    expect(ids.size).toBeGreaterThanOrEqual(18);
    for (const id of ['lamp_self_check', 'pack_isolation_test', 'cell_balance_check', 'dpf_regeneration']) {
      expect(ids.has(id), `${id} not parsed from routine_catalog.py`).toBe(true);
    }
  });

  it('has a name for exactly the catalog ids, no more and no fewer', () => {
    expect(new Set(Object.keys(ROUTINE_NAMES))).toEqual(catalogIds());
  });

  it('every name is words, not the id', () => {
    for (const [id, name] of Object.entries(ROUTINE_NAMES)) {
      expect(name, id).not.toBe(id);
      expect(name, id).not.toMatch(/_/);
      expect(name.trim(), id).toBe(name);
      expect(name.length, id).toBeGreaterThan(3);
    }
  });
});

describe('routineDisplayName', () => {
  it('names the routines the self-test row and the first-call video show', () => {
    expect(routineDisplayName('lamp_self_check')).toBe('Lamp self-check');
    expect(routineDisplayName('pack_isolation_test')).toBe('Battery pack isolation test');
    expect(routineDisplayName('cell_balance_check')).toBe('Cell balance check');
    expect(routineDisplayName('abs_pump_cycle')).toBe('ABS pump cycle');
  });

  it('turns an id the table does not know into words, keeping abbreviations upper-case', () => {
    expect(routineDisplayName('new_ecu_reset_test')).toBe('New ECU reset test');
    expect(routineDisplayName('hv_contactor_check')).toBe('HV contactor check');
    expect(routineDisplayName('evap_seal_check')).toBe('EVAP seal check');
  });

  it('returns the fallback for a missing or empty id', () => {
    expect(routineDisplayName(undefined)).toBe('Routine');
    expect(routineDisplayName(null)).toBe('Routine');
    expect(routineDisplayName('')).toBe('Routine');
    expect(routineDisplayName('', 'command')).toBe('command');
  });
});
