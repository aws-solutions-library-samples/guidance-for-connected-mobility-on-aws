// SDV OTA v1a review g7a c4 W1: the User Management edit form and badge use the user's CMS role, not groups[0].
// main_api refuses non-CMS groups (issues/2026-12-13-main-api-user-routes-grant-any-group), so pre-filling
// `connected-services` or `ota-admin` would make every Save fail with GROUP_NOT_ASSIGNABLE.
import { describe, expect, it } from 'vitest';
import { blankUserForm, cmsRoleOf, editUpdateBody } from '../UserManagement';

describe('cmsRoleOf', () => {
  it('skips other portals\' groups in any order', () => {
    expect(cmsRoleOf(['connected-services', 'platform-admin'])).toBe('platform-admin');
    expect(cmsRoleOf(['ota-admin', 'connected-services', 'fleet-operator'])).toBe('fleet-operator');
  });
  it('prefers the higher CMS role when a user holds several', () => {
    expect(cmsRoleOf(['fleet-viewer', 'platform-admin'])).toBe('platform-admin');
  });
  it('returns null when the user holds no CMS role', () => {
    expect(cmsRoleOf(['connected-services', 'sw-release-manager'])).toBeNull();
    expect(cmsRoleOf([])).toBeNull();
  });
});

describe('UserManagement uses cmsRoleOf for the edit form and badge', () => {
  it('never reads groups[0]', async () => {
    const { readFileSync } = await import('node:fs');
    const { resolve } = await import('node:path');
    const src = readFileSync(resolve(__dirname, '../UserManagement.tsx'), 'utf8');
    expect(src).not.toMatch(/groups\[0\]/);
    expect(src).toContain("group: cmsRoleOf(u.groups) ?? ''");
    expect(src).not.toContain("|| 'fleet-viewer', fleetIds: u.fleetIds");
    expect(src).toContain("{cmsRoleOf(u.groups) || 'none'}");
  });
});

describe('editUpdateBody (review g7a c5 W1)', () => {
  it('a fleets-only edit of a guest sends no group', () => {
    const original = cmsRoleOf(['fleet-guest']);
    expect(original).toBe('fleet-guest');
    expect(editUpdateBody(original, 'fleet-guest', 'fleet-1')).toEqual({ action: 'update', fleetIds: 'fleet-1' });
  });
  it('a user with no CMS role keeps it unless the operator picks one', () => {
    const original = cmsRoleOf(['connected-services', 'ota-admin']);
    expect(original).toBeNull();
    expect(editUpdateBody(original, '', '')).toEqual({ action: 'update', fleetIds: '' });
    expect(editUpdateBody(original, 'fleet-operator', 'f')).toEqual({ action: 'update', fleetIds: 'f', group: 'fleet-operator' });
  });
  it('a changed role is sent', () => {
    expect(editUpdateBody('fleet-viewer', 'fleet-operator', '')).toEqual({ action: 'update', fleetIds: '', group: 'fleet-operator' });
  });
});

describe('Create opens with a blank form (review g7a c6 W1)', () => {
  it('the blank form has an assignable role and no fleets', () => {
    expect(blankUserForm()).toEqual({ email: '', group: 'fleet-operator', fleetIds: '', vehicleIds: '', tempPassword: '' });
  });
  it('the Create User button resets the form before opening', async () => {
    const { readFileSync } = await import('node:fs');
    const { resolve } = await import('node:path');
    const src = readFileSync(resolve(__dirname, '../UserManagement.tsx'), 'utf8');
    expect(src).toContain('onClick={() => { setForm(blankUserForm()); setShowCreate(true); }}');
    expect(src.split('setShowCreate(true)').length - 1).toBe(1);   // the only way Create opens
  });
});
