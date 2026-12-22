// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Every stylesheet under `src/` minifies with esbuild and zero warnings.
 *
 * Why: the CMS fleet UI's `src/App.css:364` carried a stray `}` that only
 * surfaced as a `[css-syntax-error] Unexpected "}"` line in a CI build log
 * (job 38071350); this portal's CSS was clean, and this keeps it so. Same
 * guard as `modules/cms_ui/source/frontend/src/__tests__/cssEsbuildClean.test.ts`:
 * the esbuild CSS parser the production build uses, run once per file, so a
 * warning names the file and line. (`cssScoped.test.ts` checks brace balance
 * by hand; this checks what the bundler actually reports.)
 * issues/2026-12-21-cms-ui-vitest-bundle-build-oom/.
 *
 * Files are found by walking `src/` rather than `git ls-files`, so the guard
 * also runs where git is absent; the walk is a superset of the tracked files.
 *
 * esbuild runs in a child `node` process: under jsdom (which `setupTests.ts`
 * needs) esbuild refuses to load, because jsdom's `TextEncoder` returns a
 * `Uint8Array` from another realm and esbuild checks that invariant.
 *
 * MUTANT (caught): a stray `}` appended to AppShell.css.
 */

import { execFileSync } from 'node:child_process';
import * as fs from 'node:fs';
import * as path from 'node:path';

import { describe, expect, it } from 'vitest';

const SRC_DIR = path.resolve(__dirname, '..');
const MODULE_ROOT = path.resolve(SRC_DIR, '..');

function cssFiles(dir: string): string[] {
  const out: string[] = [];
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const abs = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      if (entry.name !== 'node_modules') out.push(...cssFiles(abs));
    } else if (entry.isFile() && entry.name.endsWith('.css')) {
      out.push(abs);
    }
  }
  return out.sort();
}

/** Child script: stdin is `[[name, css], ...]`; stdout is `{name: [warning, ...]}`. */
const CHILD = `
const { transformSync } = require('esbuild');
const inputs = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const out = {};
for (const [file, css] of inputs) {
  const r = transformSync(css, { loader: 'css', minify: true, sourcefile: file, logLevel: 'silent' });
  out[file] = r.warnings.map((w) => file + ':' + (w.location ? w.location.line + ':' + w.location.column : '?') + ' ' + w.text);
}
process.stdout.write(JSON.stringify(out));
`;

/** esbuild warnings per input name, from one child process (cwd = module root, so `esbuild` resolves there). */
function warnings(inputs: Array<[string, string]>): Record<string, string[]> {
  const stdout = execFileSync(process.execPath, ['-e', CHILD], {
    cwd: MODULE_ROOT,
    input: JSON.stringify(inputs),
    encoding: 'utf8',
    timeout: 60_000,
  });
  return JSON.parse(stdout) as Record<string, string[]>;
}

const FILES = cssFiles(SRC_DIR).map((abs) => path.relative(SRC_DIR, abs));
const RESULTS = warnings([
  ['control.css', '.a { color: red; }\n}\n.b { color: blue; }\n'],
  ...FILES.map((rel): [string, string] => [rel, fs.readFileSync(path.join(SRC_DIR, rel), 'utf8')]),
]);

describe('esbuild CSS warnings', () => {
  it('finds the stylesheets (not vacuous)', () => {
    expect(FILES).toContain('AppShell.css');
    expect(FILES.length).toBeGreaterThanOrEqual(4);
  });

  it('flags a stray closing brace (positive control)', () => {
    expect(RESULTS['control.css']).not.toEqual([]);
  });

  it.each(FILES)('%s has no esbuild warnings', (rel) => {
    expect(RESULTS[rel]).toEqual([]);
  });
});
