// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * The static files the site serves ship in every build.
 *
 * Until 2026-10-04 `.gitignore` ignored all of `public/`, so favicon.png,
 * manifest.json and robots.txt existed only in the shared checkout. A build in
 * a worktree lacked them, and `make ui-quick-deploy` (which syncs `build/` with
 * `--delete`) removed them from the live site
 * (issues/2026-10-04-cms-ui-public-assets-gitignored/).
 *
 * Three layers:
 *   1. the files are in `public/` and git tracks them, while runtimeConfig*.json
 *      and images/ stay ignored;
 *   2. a real `vite build` (into a temp dir, so `build/` is untouched) contains
 *      them byte-for-byte;
 *   3. `scripts/assert-public-assets.js`, which `yarn build` runs after every
 *      build, fails on an incomplete build.
 */

import { spawnSync } from 'node:child_process';
import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';

import { afterAll, beforeAll, describe, expect, it } from 'vitest';

import { runViteBuild } from '../test-utils/viteBuildChild';

const FRONTEND_ROOT = path.resolve(__dirname, '..', '..');
const PUBLIC_DIR = path.join(FRONTEND_ROOT, 'public');
const CHECK_SCRIPT = path.join(FRONTEND_ROOT, 'scripts', 'assert-public-assets.js');

// Literal on purpose: the test must not take its list from the code it checks.
const STATIC_FILES = ['favicon.png', 'manifest.json', 'robots.txt'];

function git(args: string[]): { status: number | null; stdout: string } {
  const r = spawnSync('git', args, { cwd: FRONTEND_ROOT, encoding: 'utf8' });
  return { status: r.status, stdout: (r.stdout ?? '').trim() };
}

const inGitWorkTree = git(['rev-parse', '--is-inside-work-tree']).stdout === 'true';

/** Width and height from a PNG's IHDR chunk. */
function pngSize(file: string): string {
  const buf = fs.readFileSync(file);
  expect(buf.subarray(1, 4).toString('latin1')).toBe('PNG');
  return `${buf.readUInt32BE(16)}x${buf.readUInt32BE(20)}`;
}

function runCheck(dir: string): { status: number | null; stdout: string; stderr: string } {
  const r = spawnSync(process.execPath, [CHECK_SCRIPT, dir], { encoding: 'utf8' });
  return { status: r.status, stdout: r.stdout ?? '', stderr: r.stderr ?? '' };
}

/** The line the check prints only after it has looked and found everything. */
const CHECK_PASSED = 'build contains every static file the site serves';

describe('public/ static files', () => {
  it.each(STATIC_FILES)('%s is in public/ and not empty', (name) => {
    const file = path.join(PUBLIC_DIR, name);
    expect(fs.existsSync(file)).toBe(true);
    expect(fs.statSync(file).size).toBeGreaterThan(0);
  });

  it.skipIf(!inGitWorkTree).each(STATIC_FILES)('%s is tracked by git and not ignored', (name) => {
    const rel = `public/${name}`;
    // --no-index: judge the ignore rules themselves. Without it, check-ignore
    // reports any tracked file as not ignored, whatever .gitignore says.
    expect(git(['check-ignore', '--no-index', '-q', rel]).status).toBe(1);
    expect(git(['ls-files', '--error-unmatch', rel]).status).toBe(0);
  });

  it.skipIf(!inGitWorkTree).each([
    'public/runtimeConfig.json',
    'public/runtimeConfig.default.json',
    'public/runtimeConfig.someone-CMS.json',
    'public/images/any.png',
  ])('%s stays ignored', (rel) => {
    // Per-developer and per-deploy config (Cognito pool, identity pool, API
    // endpoints) must not be committed; images/ is used by no reachable code.
    expect(git(['check-ignore', '--no-index', '-q', rel]).status).toBe(0);
  });

  it.skipIf(!inGitWorkTree)('git tracks no runtimeConfig file and nothing under images/', () => {
    expect(git(['ls-files', '--', 'public/runtimeConfig*', 'public/images']).stdout).toBe('');
  });

  it("manifest.json parses and each icon exists at its declared size", () => {
    const manifest = JSON.parse(fs.readFileSync(path.join(PUBLIC_DIR, 'manifest.json'), 'utf8'));
    expect(Array.isArray(manifest.icons) && manifest.icons.length).toBeTruthy();
    for (const icon of manifest.icons as Array<{ src: string; sizes: string }>) {
      const file = path.join(PUBLIC_DIR, icon.src);
      expect(fs.existsSync(file)).toBe(true);
      expect(pngSize(file)).toBe(icon.sizes);
    }
  });
});

describe('vite build output', () => {
  let outDir = '';

  beforeAll(() => {
    outDir = fs.mkdtempSync(path.join(os.tmpdir(), 'cms-public-assets-build-'));
    try {
      // runViteBuild gives the child a 4096 MB heap: with Node's default (~970 MB on the CI runner) this build died
      // with `Reached heap limit` (v0.6.2 tag pipeline, cms-ui-vitest; issues/2026-12-24-test-vite-build-heap/).
      runViteBuild(FRONTEND_ROOT, ['--outDir', outDir, '--emptyOutDir']);
    } catch (err) {
      const e = err as { stdout?: string; stderr?: string; message?: string };
      throw new Error(
        `vite build failed, so the build output cannot be checked.\n${e.stderr ?? ''}\n${e.stdout ?? ''}\n${e.message ?? ''}`,
      );
    }
  }, 600_000);

  afterAll(() => {
    if (outDir) fs.rmSync(outDir, { recursive: true, force: true });
  });

  it('produced an index.html that links the favicon and the manifest', () => {
    // Positive control: proves outDir holds this app's build.
    const html = fs.readFileSync(path.join(outDir, 'index.html'), 'utf8');
    expect(html).toMatch(/<link rel="icon" href="\/favicon\.png"/);
    expect(html).toMatch(/<link rel="manifest" href="\/manifest\.json"/);
  });

  it.each(STATIC_FILES)('contains %s, byte-identical to public/', (name) => {
    const built = path.join(outDir, name);
    expect(fs.existsSync(built)).toBe(true);
    expect(fs.readFileSync(built).equals(fs.readFileSync(path.join(PUBLIC_DIR, name)))).toBe(true);
  });

  it('passes scripts/assert-public-assets.js', () => {
    const r = runCheck(outDir);
    expect(r.stderr).toBe('');
    expect(r.stdout).toContain(CHECK_PASSED);
    expect(r.status).toBe(0);
  });
});

describe('scripts/assert-public-assets.js', () => {
  it.each(['build', 'build:clean', 'build:prod'])('`yarn %s` runs the check after vite build', (name) => {
    // ui-quick-deploy and build-ui call `yarn build`; the check only protects a
    // deploy if the build script runs it.
    const pkg = JSON.parse(fs.readFileSync(path.join(FRONTEND_ROOT, 'package.json'), 'utf8'));
    const steps = String(pkg.scripts[name]).split('&&').map((s) => s.trim());
    const viteAt = steps.indexOf('vite build');
    const checkAt = steps.indexOf('node scripts/assert-public-assets.js');
    expect(viteAt).toBeGreaterThanOrEqual(0);
    expect(checkAt).toBeGreaterThan(viteAt);
  });

  let dir = '';

  /** `linked: false` writes an index.html and manifest that reference none of the
   *  static files, so only the required-file list can report them missing. */
  function writeCompleteBuild({ linked = true }: { linked?: boolean } = {}): void {
    fs.rmSync(dir, { recursive: true, force: true });
    fs.mkdirSync(path.join(dir, 'assets'), { recursive: true });
    fs.writeFileSync(
      path.join(dir, 'index.html'),
      '<html><head>'
        + (linked ? '<link rel="icon" href="/favicon.png" /><link rel="manifest" href="/manifest.json" />' : '')
        + '<link rel="preconnect" href="https://example.com/x" />'
        + '<script src="//cdn.example.com/lib.js"></script>'
        + '<script type="module" src="/assets/index-abc.js?v=1"></script></head></html>',
    );
    fs.writeFileSync(path.join(dir, 'assets', 'index-abc.js'), 'console.log(1)');
    fs.writeFileSync(path.join(dir, 'favicon.png'), 'png');
    fs.writeFileSync(
      path.join(dir, 'manifest.json'),
      JSON.stringify({ icons: linked ? [{ src: 'favicon.png' }] : [] }),
    );
    fs.writeFileSync(path.join(dir, 'robots.txt'), 'User-agent: *\n');
  }

  beforeAll(() => {
    dir = fs.mkdtempSync(path.join(os.tmpdir(), 'cms-public-assets-check-'));
  });

  afterAll(() => {
    fs.rmSync(dir, { recursive: true, force: true });
  });

  it('exits 0 for a complete build, ignoring external and protocol-relative links', () => {
    writeCompleteBuild();
    const r = runCheck(dir);
    expect(r.stderr).toBe('');
    expect(r.stdout).toContain(CHECK_PASSED);
    expect(r.status).toBe(0);
  });

  it.each(STATIC_FILES)('exits 1 and names %s when it is missing', (name) => {
    writeCompleteBuild();
    fs.rmSync(path.join(dir, name));
    const r = runCheck(dir);
    expect(r.status).toBe(1);
    expect(r.stderr).toContain(`- ${name}`);
  });

  it.each(STATIC_FILES)('exits 1 and names %s when it is missing and index.html does not link it', (name) => {
    writeCompleteBuild({ linked: false });
    fs.rmSync(path.join(dir, name));
    const r = runCheck(dir);
    expect(r.status).toBe(1);
    expect(r.stderr).toContain(`- ${name}`);
  });

  it('exits 1 when index.html refers outside the build, even to a file that exists', () => {
    writeCompleteBuild();
    const outsideName = `${path.basename(dir)}-outside.txt`;
    const outside = path.join(dir, '..', outsideName);
    fs.writeFileSync(outside, 'not served');
    try {
      fs.writeFileSync(
        path.join(dir, 'index.html'),
        `<html><head><link rel="icon" href="/favicon.png" /><script src="/../${outsideName}"></script></head></html>`,
      );
      const r = runCheck(dir);
      expect(r.status).toBe(1);
      expect(r.stderr).toContain(`(outside the build)`);
    } finally {
      fs.rmSync(outside, { force: true });
    }
  });

  it('exits 1 when manifest.json is not valid JSON', () => {
    writeCompleteBuild();
    fs.writeFileSync(path.join(dir, 'manifest.json'), '{ not json');
    const r = runCheck(dir);
    expect(r.status).toBe(1);
    expect(r.stderr).toContain('manifest.json (not valid JSON)');
  });

  it('ignores manifest icons served from another origin', () => {
    writeCompleteBuild();
    fs.writeFileSync(
      path.join(dir, 'manifest.json'),
      JSON.stringify({ icons: [{ src: 'favicon.png' }, { src: 'https://example.com/i.png' }] }),
    );
    const r = runCheck(dir);
    expect(r.stderr).toBe('');
    expect(r.status).toBe(0);
  });

  it('exits 1 for an empty file', () => {
    writeCompleteBuild();
    fs.writeFileSync(path.join(dir, 'robots.txt'), '');
    const r = runCheck(dir);
    expect(r.status).toBe(1);
    expect(r.stderr).toContain('- robots.txt');
  });

  it('exits 1 when index.html links a root-relative file the build lacks', () => {
    writeCompleteBuild();
    fs.rmSync(path.join(dir, 'assets', 'index-abc.js'));
    const r = runCheck(dir);
    expect(r.status).toBe(1);
    expect(r.stderr).toContain('- assets/index-abc.js');
    expect(r.stderr).not.toContain('example.com');
  });

  it('exits 1 when a manifest icon is missing', () => {
    writeCompleteBuild();
    fs.writeFileSync(path.join(dir, 'manifest.json'), JSON.stringify({ icons: [{ src: 'icon-512.png' }] }));
    const r = runCheck(dir);
    expect(r.status).toBe(1);
    expect(r.stderr).toContain('- icon-512.png');
  });

  it('exits 1 when there is no index.html', () => {
    writeCompleteBuild();
    fs.rmSync(path.join(dir, 'index.html'));
    const r = runCheck(dir);
    expect(r.status).toBe(1);
    expect(r.stderr).toContain('- index.html');
  });
});
