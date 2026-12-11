// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// App.tsx's global `[class*="awsui_container"]` rule (width 100%, white background) is meant for cards,
// the app-layout content box and modals. Its substring also matched Cloudscape's popover and tooltip
// frames, so a greyed-out menu item's tooltip drew a viewport-wide white strip over the rest of the menu
// (issues/2026-10-22-popover-white-strip-over-menu). These tests read the rule from App.tsx and the class
// names from the installed Cloudscape, so an upgrade that renames a class keeps them honest.

import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';

const ROOT = resolve(__dirname, '../..');
const app = readFileSync(resolve(ROOT, 'src/App.tsx'), 'utf8');

function cloudscapeClass(module: string, key: string): string {
  const src = readFileSync(
    resolve(ROOT, 'node_modules/@cloudscape-design/components', module, 'styles.selectors.js'),
    'utf8',
  );
  const m = src.match(new RegExp(`"${key}": "([^"]+)"`));
  if (!m) throw new Error(`no "${key}" class in ${module}`);
  return m[1];
}

// The rule whose first declaration is `width: 100%;` and whose selector starts with the substring match.
const ruleMatch = app.match(/^\s*(\[class\*="awsui_container"\][^{\n]*)\{\s*\n\s*width: 100%;/m);
const selector = ruleMatch?.[1].trim() ?? '';

function el(tag: string, cls: string, parent: Element = document.body): HTMLElement {
  const e = document.createElement(tag);
  e.className = cls;
  parent.appendChild(e);
  return e;
}

afterEach(() => {
  document.body.innerHTML = '';
});

describe('App.tsx global container rule', () => {
  test('the rule is found', () => {
    expect(selector).not.toBe('');
  });

  // The frame is excluded by its class prefix. If a Cloudscape upgrade changes the popover's class hash,
  // this fails: update the prefix in App.tsx to the one named here.
  test("the frame's class prefix in App.tsx matches the installed Cloudscape popover", () => {
    const frameClass = cloudscapeClass('popover', 'container');
    const prefix = frameClass.split('_').slice(0, 3).join('_') + '_';
    expect(selector).toContain(`:not([class*="${prefix}"])`);
  });

  test("it does not match Cloudscape's popover frame, arrow or body", () => {
    const frame = el('div', `${cloudscapeClass('popover', 'container')} ${cloudscapeClass('popover', 'refresh')}`);
    const arrow = el('div', `${cloudscapeClass('popover', 'container-arrow')} ${cloudscapeClass('popover', 'container-arrow-position-left-top')}`, frame);
    const body = el('div', `${cloudscapeClass('popover', 'container-body')} ${cloudscapeClass('popover', 'container-body-size-small')}`, frame);
    expect(frame.matches(selector)).toBe(false);
    expect(arrow.matches(selector)).toBe(false);
    expect(body.matches(selector)).toBe(false);
  });

  test('it still matches the app-layout content box, modal containers and status indicators', () => {
    const layout = el('div', cloudscapeClass('app-layout/visual-refresh', 'container'));
    const modal = el('div', cloudscapeClass('modal', 'container'));
    const status = el('span', cloudscapeClass('status-indicator', 'container'));
    expect(layout.matches(selector)).toBe(true);
    expect(modal.matches(selector)).toBe(true);
    expect(status.matches(selector)).toBe(true);
  });

  // The exclusions sit inside :where(), which adds no specificity, so `span[class*="awsui_container"]`
  // (one element + one attribute) still overrides this rule for status indicators. Outside :where() the
  // selector must be exactly the single attribute match.
  test('the exclusions add no specificity', () => {
    let rest = selector;
    const start = rest.indexOf(':where(');
    expect(start).toBeGreaterThan(-1);
    let depth = 0;
    let end = start + ':where('.length - 1;
    for (; end < rest.length; end++) {
      if (rest[end] === '(') depth++;
      if (rest[end] === ')' && --depth === 0) break;
    }
    rest = rest.slice(0, start) + rest.slice(end + 1);
    expect(rest).toBe('[class*="awsui_container"]');
  });
});
