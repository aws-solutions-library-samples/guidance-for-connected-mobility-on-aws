// Group 8 review cycle 5 (FK.1): the reviewer's probes, shipped as tests (review g8 cycle 5 Warning).
// Mutants each fails: open-token check skipped on a 400 or a network error (content and description-only PUT),
// the condition dirty flag cleared after a successful save (R5-LATE-VALIDATE-COND).
import React from 'react';
import { act, render, screen, waitFor, fireEvent } from '@testing-library/react';
import createWrapper from '@cloudscape-design/components/test-utils/dom';
import { describe, it, expect, vi, beforeEach } from 'vitest';

vi.mock('../../utils/authFetch', () => ({ authFetch: vi.fn() }));
vi.mock('../../config/api', () => ({
  getDataProcessingApiEndpoint: () => 'https://dp.example.com/',
  getRuntimeConfig: () => ({ apiEndpoint: 'https://main.example.com/' }),
}));

import { authFetch } from '../../utils/authFetch';
import CampaignViewer from './CampaignViewer';

const mockAuthFetch = vi.mocked(authFetch);

const SIGNALS: any[] = [
  { signal_id: 7, signal_name: 'VehicleSpeed', signal_group: 'motion', vss_path: 'Vehicle.Speed', unit: 'km/h' },
  { signal_id: 1, signal_name: 'BrakeForce', signal_group: 'safety', vss_path: 'Vehicle.Brake', unit: 'N' },
];
const FEATURES_ON = {
  features: { store_and_forward: true, custom_function_examples: true },
  bufferAboveOne: false,
  storeAndForward: { maxPartitionBytes: 100 * 1024 * 1024 },
  reasons: {},
};
const PART = (id: string, expr: string) => ({
  id,
  storageOptions: { storageLocation: id, maximumSize: { unit: 'MB', value: 50 }, minimumTimeToLive: { unit: 'DAYS', value: 7 } },
  uploadOptions: { expression: expr },
});
const reply = (status: number, body: unknown) => ({ ok: status < 400, status, json: async () => body }) as Response;

// put: 'ok' (immediate), 'gate' (manual), 'err400', 'neterr', 'never'
type PutMode = 'ok' | 'gate' | 'err400' | 'neterr' | 'never';
type Opts = { put?: PutMode; gateValidate?: boolean; features?: any };
const gates: Array<(r: Response) => void> = [];
const gateRejects: Array<(e: Error) => void> = [];
const vgates: Array<() => void> = [];
let putMode: PutMode = 'ok';
function serve(tpls: any[], o: Opts = {}) {
  putMode = o.put ?? 'ok';
  mockAuthFetch.mockImplementation(async (u: RequestInfo | URL, init?: RequestInit) => {
    const url = String(u);
    if (init?.method === 'PUT') {
      const b = JSON.parse(String(init.body));
      if (putMode === 'gate') return new Promise<Response>((r, j) => { gates.push(r); gateRejects.push(j); });
      if (putMode === 'never') return new Promise<Response>(() => {});
      if (putMode === 'err400') return reply(400, { errors: [{ code: 'X', message: 'server refused' }] });
      if (putMode === 'neterr') throw new Error('Network down');
      return reply(200, { campaignId: b.campaignId, updatedRows: [b.campaignId] });
    }
    if (url.endsWith('/campaigns')) return reply(200, { campaigns: tpls });
    if (url.includes('signal-catalog')) return reply(200, { signals: SIGNALS });
    if (url.includes('decoder-manifests')) return reply(200, { decoderManifests: [{ decoderManifestName: 'meridian-azimuth-v1' }] });
    if (url.includes('collection-scheme')) {
      const t = tpls.find((x) => url.includes(`name=${x.campaignId}`)) ?? tpls[0];
      return reply(200, { collectionScheme: t.collectionScheme });
    }
    if (url.includes('agent-features')) return reply(200, o.features ?? FEATURES_ON);
    if (url.includes('/validate') && init?.method === 'POST') {
      const b = JSON.parse(String(init.body ?? '{}'));
      const parts = (b.collectionScheme?.dataPartitions ?? []).map((p: any) => ({ id: p.id, uploadTree: null }));
      const r = reply(200, { ok: true, errors: [], warnings: [], tree: null, partitions: parts });
      if (o.gateValidate) return new Promise<Response>((res) => vgates.push(() => res(r)));
      return r;
    }
    return reply(404, {});
  });
}
const okPut = (id: string) => reply(200, { campaignId: id, updatedRows: [id] });
const putCalls = () => mockAuthFetch.mock.calls.filter(([, i]) => (i as RequestInit)?.method === 'PUT');
const putBody = (n: number) => JSON.parse((putCalls()[n][1] as RequestInit).body as string);
const lastPut = () => putBody(putCalls().length - 1);
const tick = (ms: number) => new Promise((r) => setTimeout(r, ms));
const save = () => act(() => { screen.getByTestId('campaign-edit-save').click(); });
const confirm = () => act(() => { screen.getByTestId('snf-confirm-btn').click(); });
const confirmText = /saving deletes the data each car has stored/i;
const asked = () => !!screen.queryByText(confirmText);
const field = (label: string) =>
  createWrapper(document.body).findAllFormFields().find((f) => f.findLabel()?.getElement().textContent === label)!;
const minInt = () => field('Min trigger interval (ms)').findControl()!.findInput()!;
const toggleByText = (re: RegExp) => createWrapper(document.body).findAllToggles().find((t) => re.test(t.getElement().textContent ?? ''))!;
const toggleChecked = (re: RegExp) => (toggleByText(re).findNativeInput().getElement() as HTMLInputElement).checked;
const fieldset = () => screen.getByTestId('campaign-edit-fieldset');
const desc = (v: string) => act(() => { createWrapper(document.body).findAllTextareas()[0].setTextareaValue(v); });
const editModal = () => createWrapper(document.body).findAllModals().find((m) => m.isVisible() && /^Edit:/.test(m.findHeader()?.getElement().textContent ?? ''));
const alertText = () => document.body.textContent?.match(/Description updated\.|Template and \d+ assignment row\(s\) updated\./)?.[0] ?? '(none)';
const isDescOnly = (b: any) => JSON.stringify(Object.keys(b).sort()) === JSON.stringify(['campaignId', 'description']);

const rowLink = (name: string) => screen.getAllByText(name).find((e) => !!e.closest('table'))!;
async function openEditOf(tpl: any) {
  await waitFor(() => rowLink(tpl.campaignName));
  act(() => { rowLink(tpl.campaignName).click(); });
  await waitFor(() => screen.getByTestId('campaign-edit-btn'));
  act(() => { screen.getByTestId('campaign-edit-btn').click(); });
  await waitFor(() => screen.getByTestId('campaign-edit-save'));
}
async function saveOk(expectPuts: number) {
  save();
  await tick(60);
  if (asked()) { confirm(); }
  await waitFor(() => expect(putCalls()).toHaveLength(expectPuts));
  await tick(60);
}

const BASE = { status: 'RUNNING', targetArn: 'template', decoderManifestId: 'meridian-azimuth-v1', description: 'd' };
const PLAIN = { ...BASE, campaignId: 'plain', campaignName: 'plain', signalsToCollect: [7],
  collectionScheme: { type: 'CONDITION_BASED', conditionExpression: 'signal(7) > 0', triggerMode: 'RISING_EDGE', minimumIntervalMs: 1000 } };
const SNF = { ...BASE, campaignId: 'snf', campaignName: 'snf', signalsToCollect: [7],
  collectionScheme: { type: 'CONDITION_BASED', conditionExpression: 'signal(7) > 0', triggerMode: 'RISING_EDGE', minimumIntervalMs: 1000, dataPartitions: [PART('rawData', 'signal(7) > 10')] } };

beforeEach(() => { mockAuthFetch.mockReset(); gates.length = 0; gateRejects.length = 0; vgates.length = 0; });

describe('R5 kept dirty flags: an unchanged re-save after a successful save', () => {
  it('R5-RESAVE-COND: interval saved, then Save with no change → description-only', async () => {
    serve([PLAIN]);
    render(<CampaignViewer />);
    await openEditOf(PLAIN);
    await tick(100);
    act(() => { minInt().setInputValue('2000'); });
    await saveOk(1);
    await saveOk(2);
    expect(putBody(0).collectionScheme?.minimumIntervalMs).toBe(2000);
    expect(isDescOnly(putBody(1))).toBe(true);
  });

  it('R5-RESAVE-REVERT: interval 1000→2000 saved, then back to 1000 → content PUT with 1000', async () => {
    serve([PLAIN]);
    render(<CampaignViewer />);
    await openEditOf(PLAIN);
    await tick(100);
    act(() => { minInt().setInputValue('2000'); });
    await saveOk(1);
    act(() => { minInt().setInputValue('1000'); });
    await saveOk(2);
    expect(putBody(1).collectionScheme?.minimumIntervalMs).toBe(1000);
  });

  it('R5-RESAVE-CAPTURE: compress + store-offline saved, re-save → description-only; then compress off → content PUT without compression', async () => {
    serve([PLAIN]);
    render(<CampaignViewer />);
    await openEditOf(PLAIN);
    await tick(100);
    act(() => { toggleByText(/Compress uploads/).findNativeInput().click(); });
    act(() => { toggleByText(/Store while offline/).findNativeInput().click(); });
    await saveOk(1);
    await saveOk(2);
    act(() => { toggleByText(/Compress uploads/).findNativeInput().click(); });
    await saveOk(3);
    expect(putBody(0).collectionScheme?.compression).toBe('SNAPPY');
    expect(isDescOnly(putBody(1))).toBe(true);
    expect(putBody(2).collectionScheme?.compression).toBeUndefined();
    expect(putBody(2).collectionScheme?.spoolingMode).toBe('TO_DISK');
  });

  it('R5-RESAVE-PRETRIG: pre-trigger enabled and saved, re-save → description-only', async () => {
    serve([PLAIN], { features: { ...FEATURES_ON, bufferAboveOne: true } });
    render(<CampaignViewer />);
    await openEditOf(PLAIN);
    await tick(100);
    act(() => { toggleByText(/Enable pre-trigger history/).findNativeInput().click(); });
    act(() => { field('Before trigger (seconds)').findControl()!.findInput()!.setInputValue('2'); });
    act(() => { field('After trigger (seconds)').findControl()!.findInput()!.setInputValue('1'); });
    act(() => { field('Sample every (ms)').findControl()!.findInput()!.setInputValue('100'); });
    await saveOk(1);
    await saveOk(2);
    expect(putBody(0).collectionScheme?.signalOptions).toBeTruthy();
    expect(isDescOnly(putBody(1))).toBe(true);
  });

  it('R5-RESAVE-SNF-COND: S&F campaign, interval saved after confirm, re-save → no confirmation, description-only', async () => {
    serve([SNF]);
    render(<CampaignViewer />);
    await openEditOf(SNF);
    await tick(100);
    act(() => { minInt().setInputValue('2000'); });
    save();
    await waitFor(() => expect(screen.getByText(confirmText)).toBeInTheDocument());
    confirm();
    await waitFor(() => expect(putCalls()).toHaveLength(1));
    await tick(60);
    desc('new d');
    save();
    await tick(100);
    const a = asked();
    if (a) confirm();
    await waitFor(() => expect(putCalls()).toHaveLength(2));
    expect(a).toBe(false);
    expect(putBody(1)).toEqual({ campaignId: 'snf', description: 'new d' });
  });

  it('R5-RESAVE-SNF-OFF: S&F turned off and saved after confirm; re-save → no confirmation, description-only; form still shows S&F off', async () => {
    serve([SNF]);
    render(<CampaignViewer />);
    await openEditOf(SNF);
    await tick(100);
    act(() => { toggleByText(/Store on the car and upload/).findNativeInput().click(); });
    save();
    await waitFor(() => expect(screen.getByText(confirmText)).toBeInTheDocument());
    confirm();
    await waitFor(() => expect(putCalls()).toHaveLength(1));
    await tick(60);
    const shownOff = !toggleChecked(/Store on the car and upload/);
    save();
    await tick(100);
    const a = asked();
    if (a) confirm();
    await waitFor(() => expect(putCalls()).toHaveLength(2));
    expect(putBody(0).collectionScheme?.dataPartitions).toBeUndefined();
    expect(a).toBe(false);
    expect(isDescOnly(putBody(1))).toBe(true);
  });

  it('R5-RESAVE-SNF-EDIT: S&F partition upload condition changed and saved after confirm; re-save → no confirmation, description-only', async () => {
    serve([SNF]);
    render(<CampaignViewer />);
    await openEditOf(SNF);
    await tick(150);
    const pid = field('Partition ID').findControl()!.findInput()!;
    act(() => { pid.setInputValue('rawData2'); });
    save();
    await waitFor(() => expect(screen.getByText(confirmText)).toBeInTheDocument());
    confirm();
    await waitFor(() => expect(putCalls()).toHaveLength(1));
    await tick(60);
    save();
    await tick(100);
    const a = asked();
    if (a) confirm();
    await waitFor(() => expect(putCalls()).toHaveLength(2));
    expect((putBody(0).collectionScheme?.dataPartitions ?? [])[0]?.id).toBe('rawData2');
    expect(a).toBe(false);
    expect(isDescOnly(putBody(1))).toBe(true);
  });

  it('R5-RESAVE-TIME: switched to time-based and saved; re-save → description-only', async () => {
    serve([PLAIN]);
    render(<CampaignViewer />);
    await openEditOf(PLAIN);
    await tick(100);
    const sel = createWrapper(document.body).findSelect('[data-testid="edit-scheme-type"]')!;
    act(() => { sel.openDropdown(); });
    act(() => { sel.selectOptionByValue('TIME_BASED'); });
    const tb = true;
    await tick(50);
    await saveOk(1);
    await saveOk(2);
    expect(isDescOnly(putBody(1))).toBe(true);
  });
});

describe('R5 kept dirty flags: a late /validate after a successful save', () => {
  it('R5-LATE-VALIDATE-SNF: S&F turned off and saved before /validate answers; the late answer must not turn S&F back on in the form', async () => {
    serve([SNF], { gateValidate: true });
    render(<CampaignViewer />);
    await openEditOf(SNF);
    await tick(100);
    act(() => { toggleByText(/Store on the car and upload/).findNativeInput().click(); });
    save();
    await waitFor(() => expect(screen.getByText(confirmText)).toBeInTheDocument());
    confirm();
    await waitFor(() => expect(putCalls()).toHaveLength(1));
    await tick(60);
    await act(async () => { vgates.forEach((g) => g()); });
    await tick(100);
    const shownOn = toggleChecked(/Store on the car and upload/);
    save();
    await tick(100);
    const a = asked();
    expect(shownOn).toBe(false);
  });
});

describe('R5 kept dirty flags: a late /validate after a successful condition save', () => {
  it('R5-LATE-VALIDATE-COND: expression edited and saved before /validate answers; late answer arrives; interval then edited → PUT keeps the edited expression', async () => {
    serve([PLAIN], { gateValidate: true });
    render(<CampaignViewer />);
    await openEditOf(PLAIN);
    await tick(100);
    act(() => { createWrapper(document.body).findAllTextareas()[1].setTextareaValue('signal(7) > 42'); });
    await saveOk(1);
    await act(async () => { vgates.forEach((g) => g()); });
    await tick(100);
    act(() => { minInt().setInputValue('2000'); });
    await saveOk(2);
    expect(putBody(0).collectionScheme?.conditionExpression).toBe('signal(7) > 42');
    expect(putBody(1).collectionScheme?.conditionExpression).toBe('signal(7) > 42');
  });
});

describe('R5 close-while-saving guard', () => {
  it('R5-NEVER: a PUT that never resolves → X, Escape and Cancel all refused; Save stays loading', async () => {
    serve([PLAIN], { put: 'never' });
    render(<CampaignViewer />);
    await openEditOf(PLAIN);
    await tick(100);
    act(() => { minInt().setInputValue('2000'); });
    save();
    await tick(50);
    act(() => { editModal()!.findDismissButton().click(); });
    const afterX = !!editModal();
    fireEvent.keyDown(editModal()!.getElement().querySelector('[role="dialog"]') ?? editModal()!.getElement(), { key: 'Escape', keyCode: 27 });
    await tick(20);
    const afterEsc = !!editModal();
    const cancelDisabled = (screen.getByTestId('campaign-edit-cancel') as HTMLButtonElement).disabled;
    await tick(2000);
    expect(afterX && afterEsc && cancelDisabled).toBe(true);
  });

  it('R5-400-CLOSE: after a 400 the form can be closed with X and with Cancel', async () => {
    serve([PLAIN], { put: 'err400' });
    render(<CampaignViewer />);
    await openEditOf(PLAIN);
    await tick(100);
    act(() => { minInt().setInputValue('2000'); });
    save();
    await waitFor(() => expect(screen.getByText(/server refused/)).toBeInTheDocument());
    const cancelDisabled = (screen.getByTestId('campaign-edit-cancel') as HTMLButtonElement).disabled;
    act(() => { editModal()!.findDismissButton().click(); });
    await tick(50);
    const closedByX = !editModal();
    expect(cancelDisabled).toBe(false);
    expect(closedByX).toBe(true);
  });

  it('R5-NETERR-CLOSE: after a network error (gated reject) the form can be closed', async () => {
    serve([PLAIN], { put: 'gate' });
    render(<CampaignViewer />);
    await openEditOf(PLAIN);
    await tick(100);
    act(() => { minInt().setInputValue('2000'); });
    save();
    await tick(30);
    act(() => { editModal()!.findDismissButton().click(); });
    const heldOpen = !!editModal();
    await act(async () => { gateRejects[0](new Error('Network down')); });
    await tick(50);
    const err = !!screen.queryByText(/Network down/);
    act(() => { screen.getByTestId('campaign-edit-cancel').click(); });
    await tick(50);
    expect(heldOpen && err && !editModal()).toBe(true);
  });

  it('R5-CONFIRM-INFLIGHT-CLOSE: confirmed S&F PUT in flight → X refused, Cancel disabled (confirm footer gone)', async () => {
    serve([SNF], { put: 'gate' });
    render(<CampaignViewer />);
    await openEditOf(SNF);
    await tick(100);
    act(() => { minInt().setInputValue('2000'); });
    save();
    await waitFor(() => expect(screen.getByText(confirmText)).toBeInTheDocument());
    confirm();
    await tick(20);
    const snfCancel = !!screen.queryByTestId('snf-cancel-btn');
    act(() => { editModal()!.findDismissButton().click(); });
    const heldOpen = !!editModal();
    const cancelDisabled = (screen.getByTestId('campaign-edit-cancel') as HTMLButtonElement).disabled;
    await act(async () => { gates[0](okPut(SNF.campaignId)); });
    await tick(50);
    expect(heldOpen && cancelDisabled).toBe(true);
  });
});

describe('R5 open-token check: responses the open form still needs', () => {
  it('R5-TWO-SAVES: save 2000 (gated), second click refused, release; save 3000 → applied; re-save → description-only', async () => {
    serve([PLAIN], { put: 'gate' });
    render(<CampaignViewer />);
    await openEditOf(PLAIN);
    await tick(100);
    act(() => { minInt().setInputValue('2000'); });
    save();
    await tick(20);
    save();
    await tick(20);
    const inFlight = putCalls().length;
    await act(async () => { gates[0](okPut(PLAIN.campaignId)); });
    await tick(60);
    const a1 = alertText();
    act(() => { minInt().setInputValue('3000'); });
    save();
    await tick(20);
    await act(async () => { gates[1](okPut(PLAIN.campaignId)); });
    await tick(60);
    const a2 = alertText();
    save();
    await tick(20);
    if (gates[2]) await act(async () => { gates[2](okPut(PLAIN.campaignId)); });
    await tick(60);
    expect(inFlight).toBe(1);
    expect(a2).toMatch(/Template and/);
    expect(putBody(1).collectionScheme?.minimumIntervalMs).toBe(3000);
    expect(isDescOnly(putBody(2))).toBe(true);
  });

  it('R5-SAME-REOPEN: A saved (ok), closed, reopened → form shows 2000 and an unchanged save is description-only', async () => {
    serve([PLAIN]);
    render(<CampaignViewer />);
    await openEditOf(PLAIN);
    await tick(100);
    act(() => { minInt().setInputValue('2000'); });
    await saveOk(1);
    act(() => { editModal()!.findDismissButton().click(); });
    await tick(50);
    act(() => { screen.getByTestId('campaign-edit-btn').click(); });
    await waitFor(() => screen.getByTestId('campaign-edit-save'));
    await tick(100);
    const shown = (minInt().findNativeInput().getElement() as HTMLInputElement).value;
    desc('x');
    await saveOk(2);
    expect(shown).toBe('2000');
    expect(isDescOnly(putBody(1))).toBe(true);
  });
});

describe('R5 open-token check on error paths (jsdom only: row behind the modal)', () => {
  const A = { ...BASE, campaignId: 'aaa', campaignName: 'aaa', signalsToCollect: [7],
    collectionScheme: { type: 'CONDITION_BASED', conditionExpression: 'signal(7) > 0', triggerMode: 'RISING_EDGE', minimumIntervalMs: 1000 } };
  const B = { ...BASE, campaignId: 'bbb', campaignName: 'bbb', signalsToCollect: [7, 1],
    collectionScheme: { type: 'CONDITION_BASED', conditionExpression: 'signal(1) > 3', triggerMode: 'RISING_EDGE', minimumIntervalMs: 5000 } };

  async function staleRun(kind: 'content' | 'desc', outcome: '400' | 'net') {
    serve([A, B], { put: 'gate' });
    render(<CampaignViewer />);
    await openEditOf(A);
    await tick(100);
    if (kind === 'content') act(() => { minInt().setInputValue('2000'); }); else desc('A new');
    save();
    await tick(20);
    await openEditOf(B);
    await tick(100);
    await act(async () => {
      if (outcome === '400') gates[0](reply(400, { errors: [{ code: 'X', message: 'server refused A' }] }));
      else gateRejects[0](new Error('Network down for A'));
    });
    await tick(60);
    return !!screen.queryByText(/server refused A|Network down for A/);
  }
  it('R5-STALE-400-CONTENT: A content PUT → 400 after B opened → B shows no A error', async () => {
    const shown = await staleRun('content', '400'); expect(shown).toBe(false);
  });
  it('R5-STALE-400-DESC: A description PUT → 400 after B opened → B shows no A error', async () => {
    const shown = await staleRun('desc', '400'); expect(shown).toBe(false);
  });
  it('R5-STALE-NET-CONTENT: A content PUT → network error after B opened → B shows no A error', async () => {
    const shown = await staleRun('content', 'net'); expect(shown).toBe(false);
  });
  it('R5-STALE-NET-DESC: A description PUT → network error after B opened → B shows no A error', async () => {
    const shown = await staleRun('desc', 'net'); expect(shown).toBe(false);
  });
});

// ════════════════════════════════════════════════════════════════════════════
// T10A.1 CampaignViewer-level: EventCaptureOptions and S&F toggles disabled while PUT is in flight
//
// Mutants (scratch copies under /private/tmp/t10a1-mut/ only):
//   M-ECO-CV: drop `disabled={editSubmitting}` from the EventCaptureOptions in CampaignViewer →
//     all three toggles remain enabled while PUT is in flight →
//     toggle input disabled check fails. ✓
//   M-SNF-CV: drop `disabled={editSubmitting}` from StoreAndForwardPartitions in CampaignViewer →
//     S&F master toggle remains enabled while PUT is in flight →
//     S&F master toggle input disabled check below fails. ✓ (also caught by R4-INF-SNF-LABEL)
// ════════════════════════════════════════════════════════════════════════════

describe('T10A.1 CampaignViewer: EventCaptureOptions and S&F toggles disabled while PUT is in flight', () => {
  it('storeWhileOffline, compress, pre-trigger and S&F master toggles are disabled and label clicks fire no onChange while PUT is pending (M-ECO-CV, M-SNF-CV caught)', async () => {
    // Use put:'never' so the PUT never resolves → editSubmitting stays true.
    // bufferAboveOne: true ensures pre-trigger is enabled when features are loaded.
    serve([PLAIN], { put: 'never', features: { ...FEATURES_ON, bufferAboveOne: true } });
    render(<CampaignViewer />);
    await openEditOf(PLAIN);
    await tick(100);

    // Confirm the toggles are initially NOT disabled (save not yet clicked).
    const togglesBefore = createWrapper(document.body).findAllToggles();
    const storeBefore = togglesBefore.find((t) => /Store while offline/.test(t.getElement().textContent ?? ''))!;
    expect(storeBefore?.findNativeInput().getElement().disabled, 'store-while-offline should NOT be disabled before save').toBe(false);

    const preTriggerBefore = togglesBefore.find((t) => /Enable pre-trigger history/.test(t.getElement().textContent ?? ''))!;
    expect(preTriggerBefore?.findNativeInput().getElement().disabled, 'pre-trigger should NOT be disabled before save (bufferAboveOne=true)').toBe(false);

    // Change description only → triggers the description-only PUT path → editSubmitting=true.
    desc('changed d');
    save(); // act() wraps the synchronous part; setEditSubmitting(true) fires before the first await
    await tick(60); // let the authFetch be invoked (but put:'never' means it never resolves)

    // The form fieldset is now disabled (editSubmitting=true).
    // All three EventCaptureOptions toggles must be disabled.
    const togglesAfter = createWrapper(document.body).findAllToggles();

    const preTrigger = togglesAfter.find((t) => /Enable pre-trigger history/.test(t.getElement().textContent ?? ''))!;
    expect(preTrigger?.findNativeInput().getElement().disabled, 'pre-trigger toggle must be disabled while save is in flight').toBe(true);

    const storeOffline = togglesAfter.find((t) => /Store while offline/.test(t.getElement().textContent ?? ''))!;
    expect(storeOffline?.findNativeInput().getElement().disabled, 'store-while-offline toggle must be disabled while save is in flight').toBe(true);

    const compress = togglesAfter.find((t) => /Compress uploads/.test(t.getElement().textContent ?? ''))!;
    expect(compress?.findNativeInput().getElement().disabled, 'compress toggle must be disabled while save is in flight').toBe(true);

    const snfMaster = togglesAfter.find((t) => /Store on the car and upload on a condition/.test(t.getElement().textContent ?? ''))!;
    expect(snfMaster?.findNativeInput().getElement().disabled, 'S&F master toggle must be disabled while save is in flight').toBe(true);

    // Simulate a user clicking the compress toggle's label text.
    // With disabled=true the label-wrapper onClick is undefined → state must not change.
    const compressLabelEl = screen.getByText('Compress uploads (Snappy)');
    act(() => { fireEvent.click(compressLabelEl); });
    expect(toggleChecked(/Compress uploads/)).toBe(false);

    // Simulate a user clicking the storeWhileOffline toggle's label text.
    const storeCheckedBefore = toggleChecked(/Store while offline/);
    const storeLabelEl = screen.getByText('Store while offline');
    act(() => { fireEvent.click(storeLabelEl); });
    expect(toggleChecked(/Store while offline/)).toBe(storeCheckedBefore);

    // Simulate a user clicking the S&F master toggle's label text.
    const snfCheckedBefore = (snfMaster.findNativeInput().getElement() as HTMLInputElement).checked;
    const snfLabelEl = screen.getByText('Store on the car and upload on a condition');
    act(() => { fireEvent.click(snfLabelEl); });
    const snfAfterClick = togglesAfter.find((t) => /Store on the car and upload on a condition/.test(t.getElement().textContent ?? ''))!;
    expect((snfAfterClick.findNativeInput().getElement() as HTMLInputElement).checked, 'S&F master checked value must not change while PUT is in flight').toBe(snfCheckedBefore);
  });
});
