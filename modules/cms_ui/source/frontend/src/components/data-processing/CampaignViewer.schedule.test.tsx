// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Spec 2026-12-23-campaign-schedule D5: the templates table's Schedule column.
// Mutant "Schedule column ignores scheduleState (always Running)" fails these tests.

import React from 'react';
import { render, screen, waitFor, cleanup } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

vi.mock('../../utils/authFetch', () => ({ authFetch: vi.fn() }));
vi.mock('../../config/api', () => ({
  getDataProcessingApiEndpoint: () => 'https://dp.example.com/',
  getRuntimeConfig: () => ({ apiEndpoint: 'https://main.example.com/' }),
}));

import { authFetch } from '../../utils/authFetch';
import CampaignViewer from './CampaignViewer';

const mockAuthFetch = vi.mocked(authFetch);
const reply = (status: number, body: unknown) =>
  ({ ok: status < 400, status, json: async () => body }) as Response;

const BASE = {
  status: 'RUNNING', targetArn: 'template', description: 'test',
  collectionScheme: { type: 'TIME_BASED', periodMs: 10000 },
  signalsToCollect: [7],
};
const START = Date.parse('2099-01-15T08:00:00Z') / 1000;
const EXPIRY = Date.parse('2099-02-01T17:30:00Z') / 1000;
const ROWS = [
  { ...BASE, campaignId: 'c-sched', campaignName: 'c-sched', startTime: START, expiryTime: EXPIRY, scheduleState: 'SCHEDULED' },
  { ...BASE, campaignId: 'c-run', campaignName: 'c-run', scheduleState: 'RUNNING' },
  { ...BASE, campaignId: 'c-exp', campaignName: 'c-exp', expiryTime: Date.parse('2020-01-01T00:00:00Z') / 1000, scheduleState: 'EXPIRED' },
];

beforeEach(() => {
  mockAuthFetch.mockReset();
  mockAuthFetch.mockImplementation(async (u: RequestInfo | URL) => {
    const url = String(u);
    if (url.endsWith('/campaigns')) return reply(200, { campaigns: ROWS });
    if (url.includes('signal-catalog')) return reply(200, { signals: [] });
    if (url.includes('decoder-manifests')) return reply(200, { decoderManifests: [] });
    return reply(404, {});
  });
});
afterEach(cleanup);

describe('CampaignViewer Schedule column', () => {
  it('scheduled, running and expired rows show their state', async () => {
    render(<CampaignViewer />);
    await waitFor(() => screen.getByTestId('schedule-c-sched'));
    expect(screen.getByText('Schedule')).toBeInTheDocument();
    expect(screen.getByTestId('schedule-c-sched').textContent).toContain('Scheduled');
    expect(screen.getByTestId('schedule-c-run').textContent).toContain('Running');
    expect(screen.getByTestId('schedule-c-exp').textContent).toContain('Expired');
  });

  it('second line shows the UTC times, or "No schedule"', async () => {
    render(<CampaignViewer />);
    await waitFor(() => screen.getByTestId('schedule-c-sched'));
    const sched = screen.getByTestId('schedule-c-sched').textContent!;
    expect(sched).toContain('Starts 2099-01-15 08:00 UTC');
    expect(sched).toContain('Expires 2099-02-01 17:30 UTC');
    expect(screen.getByTestId('schedule-c-run').textContent).toContain('No schedule');
    expect(screen.getByTestId('schedule-c-exp').textContent).toContain('Expires 2020-01-01 00:00 UTC');
  });
});
