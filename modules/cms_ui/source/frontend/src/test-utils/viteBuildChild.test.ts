import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';

import { describe, expect, it } from 'vitest';

import {
  BUILD_HEAP_MB,
  buildChildEnv,
  buildChildNodeOptions,
  buildHeap,
  buildTimeoutMs,
  currentBuildHeap,
  runViteBuild,
} from './viteBuildChild';

const FREE = { heapMb: 4096, capped: false };
const CAP_2G = { heapMb: 1331, capped: true };
const GiB = 1024 ** 3;

describe('build child timeout', () => {
  it('reads a positive integer from BUNDLE_BUILD_TIMEOUT_MS and defaults to 10 min otherwise', () => {
    expect(buildTimeoutMs('2700000')).toBe(2_700_000);
    for (const bad of [undefined, '', '0', '-5', '1.5', 'abc']) expect(buildTimeoutMs(bad)).toBe(600_000);
  });
});

describe('build child heap size', () => {
  it('is 4096 MB without a container limit', () => {
    expect(BUILD_HEAP_MB).toBe(4096);
    expect(buildHeap(0, 32 * GiB)).toEqual(FREE);
    // Docker without --memory reports a limit above the machine's memory: the machine's memory then decides.
    expect(buildHeap(2 ** 64, 8 * GiB)).toEqual(FREE);
    expect(buildHeap(Number.NaN, 8 * GiB)).toEqual(FREE);
    expect(buildHeap(0, 0)).toEqual(FREE);
  });

  it('is 65% of the machine memory when that is below the container limit or there is none', () => {
    expect(buildHeap(2 ** 64, 2 * GiB)).toEqual(CAP_2G);
    expect(buildHeap(0, 2 * GiB)).toEqual(CAP_2G);
    expect(buildHeap(4 * GiB, 3 * GiB)).toEqual({ heapMb: 1996, capped: true });
  });

  it('is 65% of a container limit, at most 4096 MB', () => {
    expect(buildHeap(2 * GiB, 6 * GiB)).toEqual(CAP_2G);
    expect(buildHeap(3 * GiB, 6 * GiB)).toEqual({ heapMb: 1996, capped: true });
    expect(buildHeap(8 * GiB, 32 * GiB)).toEqual(FREE);
  });

  it('this process gets a positive heap no larger than 4096 MB', () => {
    const h = currentBuildHeap();
    expect(h.heapMb).toBeGreaterThan(0);
    expect(h.heapMb).toBeLessThanOrEqual(4096);
  });
});

describe('build child NODE_OPTIONS without a container limit', () => {
  it('appends the 4096 MB heap to an empty or unrelated NODE_OPTIONS', () => {
    expect(buildChildNodeOptions(undefined, FREE)).toBe('--max-old-space-size=4096');
    expect(buildChildNodeOptions('', FREE)).toBe('--max-old-space-size=4096');
    expect(buildChildNodeOptions('--enable-source-maps', FREE)).toBe('--enable-source-maps --max-old-space-size=4096');
  });

  it('appends after a smaller inherited heap, so the larger one wins', () => {
    expect(buildChildNodeOptions('--max-old-space-size=950', FREE)).toBe('--max-old-space-size=950 --max-old-space-size=4096');
    expect(buildChildNodeOptions('--max-old-space-size 950', FREE)).toBe('--max-old-space-size 950 --max-old-space-size=4096');
  });

  it('keeps a larger or equal inherited heap unchanged', () => {
    expect(buildChildNodeOptions('--max-old-space-size=8192', FREE)).toBe('--max-old-space-size=8192');
    expect(buildChildNodeOptions('--max_old_space_size=6000', FREE)).toBe('--max_old_space_size=6000');
    expect(buildChildNodeOptions('--max-old-space-size=4096', FREE)).toBe('--max-old-space-size=4096');
    expect(buildChildNodeOptions('--max-old-space-size 8192', FREE)).toBe('--max-old-space-size 8192');
  });
});

describe('build child NODE_OPTIONS in a 2 GB container', () => {
  it('overrides a larger inherited heap (the job sets 4096 MB, which gets the child killed)', () => {
    expect(buildChildNodeOptions('--max-old-space-size=4096', CAP_2G)).toBe('--max-old-space-size=4096 --max-old-space-size=1331');
    expect(buildChildNodeOptions(undefined, CAP_2G)).toBe('--max-old-space-size=1331');
    expect(buildChildNodeOptions('--max-old-space-size=950', CAP_2G)).toBe('--max-old-space-size=950 --max-old-space-size=1331');
  });

  it('keeps an inherited heap equal to the cap unchanged', () => {
    expect(buildChildNodeOptions('--max-old-space-size=1331', CAP_2G)).toBe('--max-old-space-size=1331');
  });
});

describe('build child environment', () => {
  it('puts the heap into NODE_OPTIONS and keeps the rest', () => {
    const env = buildChildEnv({ PATH: '/bin', NODE_OPTIONS: '--max-old-space-size=950' }, FREE);
    expect(env.PATH).toBe('/bin');
    expect(env.NODE_OPTIONS).toBe('--max-old-space-size=950 --max-old-space-size=4096');
    expect(buildChildEnv({}, CAP_2G).NODE_OPTIONS).toBe('--max-old-space-size=1331');
  });
});

describe('runViteBuild', () => {
  it('runs `npx vite build <args>` with the heap in the child NODE_OPTIONS', () => {
    // A fake `npx` first on PATH prints what the child received.
    const bin = fs.mkdtempSync(path.join(os.tmpdir(), 'fake-npx-'));
    fs.writeFileSync(path.join(bin, 'npx'), '#!/bin/sh\necho "ARGS=$*"\necho "NODE_OPTIONS=$NODE_OPTIONS"\n', { mode: 0o755 });
    const saved = { PATH: process.env.PATH, NODE_OPTIONS: process.env.NODE_OPTIONS };
    process.env.PATH = `${bin}${path.delimiter}${saved.PATH ?? ''}`;
    process.env.NODE_OPTIONS = '--max-old-space-size=950';
    try {
      const out = runViteBuild(bin, ['--outDir', '/tmp/x']);
      expect(out).toContain('ARGS=vite build --outDir /tmp/x');
      expect(out).toContain(`NODE_OPTIONS=--max-old-space-size=950 --max-old-space-size=${currentBuildHeap().heapMb}`);
    } finally {
      process.env.PATH = saved.PATH;
      if (saved.NODE_OPTIONS === undefined) delete process.env.NODE_OPTIONS;
      else process.env.NODE_OPTIONS = saved.NODE_OPTIONS;
      fs.rmSync(bin, { recursive: true, force: true });
    }
  });
});

// Guard: a test that spawns `vite build` itself gets Node's default heap (~950 MB on the CI runner) and dies with
// `Reached heap limit`. Every such test must go through runViteBuild.
const FRONTEND_ROOT = path.resolve(__dirname, '..', '..');
const HELPER = path.join(FRONTEND_ROOT, 'src', 'test-utils', 'viteBuildChild.ts');
/** `'vite', 'build'` as argv, or a `vite build` command string handed to exec/spawn. */
const SPAWNS_VITE_BUILD = [
  /['"`]vite['"`]\s*,\s*['"`]build['"`]/,
  /\b(?:exec|execSync|execFile|execFileSync|spawn|spawnSync)\s*\(\s*['"`][^'"`]*\bvite\s+build\b/,
];

function testFiles(dir: string, out: string[] = []): string[] {
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    if (entry.name === 'node_modules' || entry.name === 'build' || entry.name.startsWith('.')) continue;
    const abs = path.join(dir, entry.name);
    if (entry.isDirectory()) testFiles(abs, out);
    else if (/\.(test|spec)\.[cm]?[jt]sx?$/.test(entry.name)) out.push(abs);
  }
  return out;
}

function spawnsViteBuild(text: string): boolean {
  return SPAWNS_VITE_BUILD.some((re) => re.test(text));
}

describe('vite build children go through runViteBuild', () => {
  it('the pattern recognises the helper itself (positive control)', () => {
    expect(spawnsViteBuild(fs.readFileSync(HELPER, 'utf8'))).toBe(true);
    expect(spawnsViteBuild("execFileSync('npx', ['vite', 'build', '--outDir', d], {})")).toBe(true);
    expect(spawnsViteBuild('execSync("npx vite build")')).toBe(true);
    expect(spawnsViteBuild("steps.indexOf('vite build')")).toBe(false);
  });

  it('no test file spawns vite build itself', () => {
    const files = [...testFiles(path.join(FRONTEND_ROOT, 'src')), ...testFiles(path.join(FRONTEND_ROOT, 'scripts'))];
    expect(files.length).toBeGreaterThan(100);
    const offenders = files
      .filter((f) => f !== __filename)
      .filter((f) => spawnsViteBuild(fs.readFileSync(f, 'utf8')))
      .map((f) => path.relative(FRONTEND_ROOT, f));
    expect(offenders).toEqual([]);
  });

  it('the two build tests use the helper', () => {
    for (const rel of ['src/__tests__/connectedServicesBundleHygiene.test.ts', 'src/__tests__/publicAssets.test.ts']) {
      const text = fs.readFileSync(path.join(FRONTEND_ROOT, rel), 'utf8');
      expect(text, rel).toMatch(/\brunViteBuild\(/);
      expect(text, rel).toMatch(/from ['"][./]*(?:\.\.\/)?test-utils\/viteBuildChild['"]/);
    }
  });
});
