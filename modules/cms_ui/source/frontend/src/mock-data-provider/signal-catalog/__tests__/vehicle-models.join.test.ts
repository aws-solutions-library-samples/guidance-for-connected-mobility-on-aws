// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// The engineering mock models join to their ECU configs by ecuConfigId, and the seeded engineering vehicles carry
// the same ids (issue 2026-12-24-engineering-model-names). Before p487 the Windrose model pointed at a config that
// didn't exist, so its ECU list was empty. The mock model ids equal real seeded model names, so the Signal Catalog
// header quotes their decoder manifest: it must be the seeded one.
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, expect, it } from 'vitest';
import { ECU_CONFIGS } from '../ecus';
import { VEHICLE_MODELS } from '../vehicle-models';

const SCRIPTS = resolve(__dirname, '../../../../../../../../deployment/scripts');
const read = (name: string) => readFileSync(resolve(SCRIPTS, name), 'utf8');

describe('engineering mock models', () => {
  it('every model joins to an ECU config and lists its ECUs', () => {
    for (const m of VEHICLE_MODELS) {
      expect(Object.keys(ECU_CONFIGS)).toContain(m.ecuConfigId);
      expect(m.ecus.length).toBeGreaterThan(0);
    }
  });

  it("the engineering seeder's ecuConfigId values are mock ECU configs", () => {
    const seeded = [...read('seed_engineering_fleets.py').matchAll(/'ecuConfigId':\s*'([^']+)'/g)].map((x) => x[1]);
    expect(seeded.length).toBeGreaterThan(1);
    for (const id of seeded) expect(Object.keys(ECU_CONFIGS)).toContain(id);
  });

  it("each mock model's decoder manifest is the one the model-manifest seeder writes", () => {
    const seed = read('seed_model_manifests.py');
    for (const m of VEHICLE_MODELS) {
      const name = m.modelId.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
      // [^}]*? keeps the match inside this model's dict literal.
      const row = new RegExp(`'modelManifestName':\\s*'${name}'[^}]*?'decoderManifestRef':\\s*'([^']+)'`).exec(seed);
      expect(row, `${m.modelId} is seeded`).not.toBeNull();
      expect(m.decoderManifestRef).toBe(row![1]);
    }
  });
});
