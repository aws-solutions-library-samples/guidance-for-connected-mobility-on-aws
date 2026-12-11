#!/usr/bin/env node
// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// postbuild check: fail the build when build/ lacks a static file the site serves.
//
// `make ui-quick-deploy` syncs build/ to the site bucket with --delete, so a file missing
// from build/ is deleted from the live site. Until 2026-10-04 favicon.png, manifest.json and
// robots.txt were gitignored and existed only in the shared checkout, so a build anywhere
// else silently dropped them (issues/2026-10-04-cms-ui-public-assets-gitignored/).
//
// Checks, against build/ (or the directory given as the first argument):
//   - every file in REQUIRED_PUBLIC_ASSETS exists and is non-empty;
//   - every root-relative href/src in index.html resolves to a file;
//   - manifest.json is valid JSON and every same-origin icon src resolves to a file.
// Exit 0 when all are present, 1 otherwise (listing what is missing).

import fs from 'node:fs';
import path from 'node:path';

const REQUIRED_PUBLIC_ASSETS = ['favicon.png', 'manifest.json', 'robots.txt'];

function isNonEmptyFile(p) {
  try {
    const st = fs.statSync(p);
    return st.isFile() && st.size > 0;
  } catch {
    return false;
  }
}

// Root-relative references only ("/x", not "//host/x" or "https://..."); query and
// fragment dropped.
function rootRelative(ref) {
  if (typeof ref !== 'string' || !ref.startsWith('/') || ref.startsWith('//')) return null;
  return ref.split(/[?#]/)[0].replace(/^\/+/, '');
}

function indexHtmlRefs(buildDir) {
  const indexPath = path.join(buildDir, 'index.html');
  if (!fs.existsSync(indexPath)) return [];
  const html = fs.readFileSync(indexPath, 'utf8');
  const refs = [];
  for (const m of html.matchAll(/\b(?:href|src)\s*=\s*["']([^"']+)["']/gi)) {
    const rel = rootRelative(m[1]);
    if (rel) refs.push(rel);
  }
  return refs;
}

function manifestIconRefs(buildDir) {
  const manifestPath = path.join(buildDir, 'manifest.json');
  if (!fs.existsSync(manifestPath)) return [];
  let manifest;
  try {
    manifest = JSON.parse(fs.readFileSync(manifestPath, 'utf8'));
  } catch {
    return ['manifest.json (not valid JSON)'];
  }
  const icons = Array.isArray(manifest.icons) ? manifest.icons : [];
  // Icon src is relative to the manifest, which sits at the site root.
  return icons
    .map((icon) => (typeof icon?.src === 'string' ? icon.src.split(/[?#]/)[0].replace(/^\/+/, '') : null))
    .filter((src) => src && !/^[a-z]+:/i.test(src));
}

/**
 * Return the site-relative paths the build should contain but does not.
 * An empty array means the build is complete.
 */
function findMissingPublicAssets(buildDir) {
  const missing = new Set();
  if (!fs.existsSync(path.join(buildDir, 'index.html'))) missing.add('index.html');
  for (const rel of REQUIRED_PUBLIC_ASSETS) {
    if (!isNonEmptyFile(path.join(buildDir, rel))) missing.add(rel);
  }
  for (const rel of [...indexHtmlRefs(buildDir), ...manifestIconRefs(buildDir)]) {
    if (rel.endsWith('(not valid JSON)')) {
      missing.add(rel);
      continue;
    }
    // A ref that resolves outside the build (e.g. "/../x") is not served from it.
    const abs = path.resolve(buildDir, rel);
    if (!abs.startsWith(buildDir + path.sep)) {
      missing.add(`${rel} (outside the build)`);
    } else if (!isNonEmptyFile(abs)) {
      missing.add(rel);
    }
  }
  return [...missing].sort();
}

function main() {
  const buildDir = path.resolve(process.argv[2] ?? path.join(process.cwd(), 'build'));
  const missing = findMissingPublicAssets(buildDir);
  if (missing.length > 0) {
    process.stderr.write(
      `\n❌ ${buildDir} is missing files the site serves:\n` +
        missing.map((m) => `   - ${m}`).join('\n') +
        '\n   A deploy of this build would delete them from the live site.\n' +
        '   Static files belong in public/ and must be tracked by git (see .gitignore).\n\n'
    );
    process.exit(1);
  }
  console.log(`✅ build contains every static file the site serves (${REQUIRED_PUBLIC_ASSETS.join(', ')})`);
}

// Runs unconditionally: nothing imports this file, and a main-module guard can
// silently skip the check (e.g. when argv[1] is a symlinked path).
main();
