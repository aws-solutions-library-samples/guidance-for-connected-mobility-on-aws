// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// With the side navigation closed, Cloudscape's visual-refresh AppLayout gives the content no left gap
// (layout.js: hasContentGapLeft = navigationOpen || navigationHide). The only left offset is the grid
// column holding the "Open side navigation" toggle (nav.<show-navigation>, 60 px), which Cloudscape
// already keeps sticky below the header. App.tsx used to set that toggle to `position: fixed`, which
// took it out of the grid: below ~1330 px the content started at x=0 and the toggle covered the
// breadcrumb ("Hom") and the page title (issues/2026-10-30-cms-narrow-layout).
//
// jsdom has no layout, so these tests check the CSS itself: no CMS global rule that matches the toggle
// or its column may change their positioning or size, and nothing between the column and the
// viewport may become a scroll container (that breaks its position: sticky). Class names come from
// the installed Cloudscape, so an upgrade that renames them fails the "found" checks rather than
// passing on nothing.

import { readdirSync, readFileSync } from 'node:fs';
import { resolve } from 'node:path';

const ROOT = resolve(__dirname, '../..');
const read = (p: string) => readFileSync(resolve(ROOT, p), 'utf8');

function cloudscapeClass(module: string, key: string): string {
  const src = read(`node_modules/@cloudscape-design/components/${module}/styles.selectors.js`);
  const m = src.match(new RegExp(`"${key}": "([^"]+)"`));
  if (!m) throw new Error(`no "${key}" class in ${module}`);
  return m[1];
}

type Rule = { source: string; selector: string; body: string };

// Brace-matching parse of plain rules, descending into @media blocks. Comments are removed first.
function parseRules(css: string, source: string): Rule[] {
  const text = css.replace(/\/\*[\s\S]*?\*\//g, '');
  const rules: Rule[] = [];
  let i = 0;
  while (i < text.length) {
    const open = text.indexOf('{', i);
    if (open < 0) break;
    const prelude = text.slice(i, open).trim();
    let depth = 1;
    let j = open + 1;
    while (j < text.length && depth > 0) {
      if (text[j] === '{') depth++;
      else if (text[j] === '}') depth--;
      j++;
    }
    const inner = text.slice(open + 1, j - 1);
    if (prelude.startsWith('@media') || prelude.startsWith('@supports')) {
      rules.push(...parseRules(inner, source));
    } else if (!prelude.startsWith('@')) {
      rules.push({ source, selector: prelude.replace(/^[;}\s]+/, ''), body: inner });
    }
    i = j;
  }
  return rules;
}

// App.tsx's global <style> template literal; `\\` in the source is one backslash in the rendered CSS.
const appTsx = read('src/App.tsx');
const styleBlocks = [...appTsx.matchAll(/<style>\s*\{`([\s\S]*?)`\}\s*<\/style>/g)].map((m) =>
  m[1].replace(/\\\\/g, '\\'),
);

// Every plain stylesheet under src/ (route-level ones are global once their route loads).
// CSS modules are scoped, so they are left out.
const GLOBAL_CSS = (readdirSync(resolve(ROOT, 'src'), { recursive: true }) as string[])
  .filter((p) => p.endsWith('.css') && !p.endsWith('.module.css'))
  .map((p) => `src/${p}`)
  .sort();

const allRules: Rule[] = [
  ...styleBlocks.flatMap((css) => parseRules(css, 'App.tsx <style>')),
  ...GLOBAL_CSS.flatMap((p) => parseRules(read(p), p)),
];

// Rules whose selector matches `el`. A selector jsdom cannot parse is reported, not skipped silently.
// `:not(#\9)` is Cloudscape's specificity hack (matches everything) and nwsapi cannot parse it, so it
// is dropped before matching.
function rulesMatching(el: Element): { matched: Rule[]; unparsable: string[] } {
  const matched: Rule[] = [];
  const unparsable: string[] = [];
  for (const r of allRules) {
    for (const raw of r.selector.split(/,(?![^(]*\))/).map((s) => s.trim()).filter(Boolean)) {
      const sel = raw.replace(/:not\(#\\9\s*\)/g, '');
      try {
        if (el.matches(sel)) {
          matched.push(r);
          break;
        }
      } catch {
        unparsable.push(`${r.source}: ${sel}`);
      }
    }
  }
  return { matched, unparsable };
}

const LAYOUT_PROPS =
  /(^|[;\s])(position|top|left|right|bottom|inset[a-z-]*|(min-|max-)?(width|height|inline-size|block-size)|margin[a-z-]*|grid-(column|row|area)[a-z-]*|display|float|transform|translate|flex[a-z-]*|order)\s*:/i;

// Visual-refresh DOM around the toggle: main.layout > div.navigation-container > nav.show-navigation.
function buildToggle() {
  document.body.innerHTML = '';
  const layout = document.createElement('main');
  layout.className = cloudscapeClass('app-layout/visual-refresh', 'layout');
  const container = document.createElement('div');
  container.className = cloudscapeClass('app-layout/visual-refresh', 'navigation-container');
  const toggle = document.createElement('nav');
  toggle.className = cloudscapeClass('app-layout/visual-refresh', 'show-navigation');
  toggle.setAttribute('aria-label', 'Side navigation');
  layout.appendChild(container);
  container.appendChild(toggle);
  document.body.appendChild(layout);
  return { container, toggle };
}

afterEach(() => {
  document.body.innerHTML = '';
});

describe('the "Open side navigation" toggle stays in the AppLayout grid', () => {
  test('the style block and the global stylesheets are parsed', () => {
    expect(styleBlocks.length).toBe(1);
    expect(GLOBAL_CSS).toEqual(
      expect.arrayContaining(['src/App.css', 'src/components/vehicles/vehicle-detail/vehicle-detail-tabs-borderless.css']),
    );
    expect(GLOBAL_CSS.some((p) => p.endsWith('.module.css'))).toBe(false);
    // Positive control: the parser finds the close-button rule that pins it inside the open nav.
    const close = document.createElement('button');
    close.className = cloudscapeClass('app-layout/test-classes', 'navigation-close');
    document.body.appendChild(close);
    const { matched } = rulesMatching(close);
    expect(matched.some((r) => /position:\s*absolute/.test(r.body))).toBe(true);
  });

  test('no global rule changes the toggle nav\'s position or size', () => {
    const { toggle } = buildToggle();
    const { matched, unparsable } = rulesMatching(toggle);
    expect(unparsable).toEqual([]);
    const offending = matched.filter((r) => LAYOUT_PROPS.test(r.body)).map((r) => `${r.source}: ${r.selector}`);
    expect(offending).toEqual([]);
  });

  test("no global rule changes the toggle column's position or size", () => {
    const { container } = buildToggle();
    const { matched, unparsable } = rulesMatching(container);
    expect(unparsable).toEqual([]);
    const offending = matched.filter((r) => LAYOUT_PROPS.test(r.body)).map((r) => `${r.source}: ${r.selector}`);
    expect(offending).toEqual([]);
  });

  // The column is position: sticky, so nothing between it and the viewport may be a scroll container.
  // While html's overflow is `visible`, body's overflow applies to the viewport and body itself is
  // not a scroll container. Any overflow value on html (hidden, clip, auto) stops that, and body
  // becomes a scroll container that never scrolls: sticky elements stick to it and scroll away.
  // That includes while a Cloudscape Modal is open, since the modal sets body `overflow: hidden`.
  const overflowDecls = (el: Element, label: string) =>
    rulesMatching(el).matched.flatMap((r) =>
      [...r.body.matchAll(/(?:^|[;\s])(overflow(?:-x|-y|-inline|-block)?)\s*:\s*([^;]+)/g)].map(
        (m) => `${label} ${m[1]}: ${m[2].trim()} (${r.source}: ${r.selector})`,
      ),
    );

  test('no global rule sets overflow on html, so body never becomes a scroll container', () => {
    // Precondition: the horizontal-scrollbar rule is still there, on body.
    // The real document root and body: a detached createElement('html') never matches `:root`.
    const body = overflowDecls(document.body, 'body');
    expect(body.some((d) => d.startsWith('body overflow-x: hidden'))).toBe(true);
    expect(overflowDecls(document.documentElement, 'html')).toEqual([]);
  });

  test('the app root is not a scroll container either', () => {
    const root = document.createElement('div');
    root.id = 'root';
    document.body.appendChild(root);
    const scrollers = overflowDecls(root, '#root').filter((d) => /:\s*(hidden|auto|scroll|overlay)\b/.test(d));
    expect(scrollers).toEqual([]);
  });
});
