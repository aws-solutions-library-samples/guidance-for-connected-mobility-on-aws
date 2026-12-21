// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * EstimatePanel.test.tsx — spec 2026-12-02 §D5, §D6, T9.2.
 *
 * MUSTs:
 *   1. Shows upload size, billed messages/upload, MB/driving-hour, MB/month,
 *      FWE memory, campaign refusals/warnings, per-car refusals/warnings (with VIN),
 *      and the compression disclaimer.
 *   2. Refusals render even when warnings also exist; a refusal is an error alert,
 *      a warning is a warning alert.
 *   3. Loading and request-failure states; no crash on missing estimate or empty cars.
 *
 * Named mutants (each has a test below that catches it):
 *   M1: refusals hidden when warnings exist
 *   M2: per-car refusals dropped
 *   M3: compression note removed
 *   M4: refusal rendered as warning (type check)
 *   M5: car refusals hidden when car has warnings
 *   M6: upload size from samples (wrong field)
 *   M7: top-level refusals rendered again (blank alerts)
 */

import React from 'react';
import { act, render, screen, waitFor, within } from '@testing-library/react';
import { describe, it, expect, vi } from 'vitest';
import path from 'path';
import fs from 'fs';

import EstimatePanel from '../EstimatePanel';

// ---------------------------------------------------------------------------
// Contract fixture (read-only; shape produced by estimate_campaign endpoint)
// ---------------------------------------------------------------------------

const CONTRACT_FIXTURE = JSON.parse(
  fs.readFileSync(
    path.resolve(__dirname, 'fixtures/estimate_response_contract.json'),
    'utf8',
  ),
);

// ---------------------------------------------------------------------------
// Fixtures
// ---------------------------------------------------------------------------

const BASE_BODY = { campaignName: 'test-campaign', collectionScheme: { type: 'TIME_BASED', periodMs: 10000 }, signalsToCollect: [1] };

/** TIME_BASED fixture with concrete metric values to catch swapped-field mutants. */
const TIME_BASED_METRICS_RESPONSE = {
  campaign: {
    estimate: {
      samples_per_upload: 100,       // different from bytes_per_upload
      bytes_per_upload: 2048,        // => fmtBytes: "2.0 KB"
      billed_messages_per_upload: 42, // => fmtNumber: "42"
      mb_per_driving_hour: 0.12,     // => fmtMb: "0.12 MB"
      mb_per_month: 3.60,            // => fmtMb: "3.60 MB"
    },
    refusals: [],
    warnings: [],
    aggregate: { fwe_sample_memory_bytes: 4800 }, // => fmtBytes: "4.7 KB"
  },
  cars: [],
  refusals: [],
};

const FULL_RESPONSE = {
  lakeEnabled: true,
  sampleBufferCap: null,
  campaign: {
    estimate: {
      samples_per_upload: 10,
      bytes_per_upload: 2048,
      billed_messages_per_upload: 10,
      mb_per_driving_hour: 0.12,
      mb_per_month: 3.6,
    },
    refusals: [{ code: 'BUFFER_TOO_LARGE', reason: 'Buffer exceeds cap' }],
    warnings: [{ code: 'RATE_HIGH', reason: 'Upload rate is high' }],
    aggregate: { fwe_sample_memory_bytes: 4096 },
  },
  cars: [
    {
      vin: 'VIN001',
      refusals: [{ code: 'CAR_REFUSAL', reason: 'Car-specific refusal' }],
      warnings: [{ code: 'CAR_WARN', reason: 'Car-specific warning' }],
      aggregate: { fwe_sample_memory_bytes: 2048 },
    },
  ],
  refusals: [],
};

const ok = (body: unknown): Response =>
  ({ ok: true, status: 200, json: async () => body }) as Response;

const fail500 = (): Response =>
  ({ ok: false, status: 500, json: async () => ({}) }) as Response;

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

describe('EstimatePanel', () => {
  it('shows loading spinner while fetching', async () => {
    const fetcher = vi.fn(() => new Promise<Response>(() => {}));
    const { container } = render(<EstimatePanel debounceMs={0} body={BASE_BODY} fetcher={fetcher} />);
    const hasSpinner = container.querySelector('[class*="circle-left"]') !== null;
    expect(hasSpinner).toBe(true);
  });

  it('shows error alert on request failure', async () => {
    const fetcher = vi.fn(async () => fail500());
    await act(async () => {
      render(<EstimatePanel debounceMs={0} body={BASE_BODY} fetcher={fetcher} />);
    });
    await waitFor(() => expect(screen.getByText(/Estimate unavailable/i)).toBeDefined());
  });

  it('shows error alert on network failure', async () => {
    const fetcher = vi.fn(async () => { throw new Error('Network error'); });
    await act(async () => {
      render(<EstimatePanel debounceMs={0} body={BASE_BODY} fetcher={fetcher} />);
    });
    await waitFor(() => expect(screen.getByText(/Estimate unavailable/i)).toBeDefined());
  });

  it('renders nothing when body is null', async () => {
    const fetcher = vi.fn(async () => ok({}));
    const { container } = render(<EstimatePanel debounceMs={0} body={null} fetcher={fetcher} />);
    expect(fetcher).not.toHaveBeenCalled();
    expect(container.firstChild).toBeNull();
  });

  it('no crash when estimate is missing and cars is empty', async () => {
    const fetcher = vi.fn(async () => ok({ campaign: {}, cars: [] }));
    await act(async () => {
      render(<EstimatePanel debounceMs={0} body={BASE_BODY} fetcher={fetcher} />);
    });
    await waitFor(() => {
      expect(screen.getByText(/Compression isn't modelled/)).toBeDefined();
    });
  });

  it('shows all metrics from a full response', async () => {
    const fetcher = vi.fn(async () => ok(FULL_RESPONSE));
    await act(async () => {
      render(<EstimatePanel debounceMs={0} body={BASE_BODY} fetcher={fetcher} />);
    });
    await waitFor(() => {
      expect(screen.getByText('Upload size')).toBeDefined();
      expect(screen.getByText('Billed messages per upload')).toBeDefined();
      expect(screen.getByText('MB per driving hour')).toBeDefined();
      expect(screen.getByText('MB per month')).toBeDefined();
      expect(screen.getByText('FWE sample memory (this campaign)')).toBeDefined();
    });
  });

  it('shows null rates as event message for event campaigns', async () => {
    const fetcher = vi.fn(async () => ok({
      campaign: {
        estimate: {
          bytes_per_upload: null,
          billed_messages_per_upload: null,
          mb_per_driving_hour: null,
          mb_per_month: null,
        },
      },
      cars: [],
    }));
    await act(async () => {
      render(<EstimatePanel debounceMs={0} body={BASE_BODY} fetcher={fetcher} />);
    });
    await waitFor(() => {
      const cells = screen.getAllByText('depends on how often the condition fires');
      expect(cells.length).toBeGreaterThanOrEqual(3);
    });
  });

  it('uses campaign-level aggregate for FWE memory when present', async () => {
    const fetcher = vi.fn(async () => ok({
      campaign: { aggregate: { fwe_sample_memory_bytes: 8192 } },
      cars: [{ vin: 'V1', aggregate: { fwe_sample_memory_bytes: 1024 } }],
    }));
    await act(async () => {
      render(<EstimatePanel debounceMs={0} body={BASE_BODY} fetcher={fetcher} />);
    });
    await waitFor(() => {
      // Label must say "(this campaign)" when campaign.aggregate is used
      expect(screen.getByText('FWE sample memory (this campaign)')).toBeDefined();
      expect(within(screen.getByText('FWE sample memory (this campaign)').parentElement!.parentElement!).getByText('8.0 KB')).toBeDefined();
    });
  });

  it('falls back to largest car aggregate for FWE memory', async () => {
    const fetcher = vi.fn(async () => ok({
      campaign: {},
      cars: [
        { vin: 'V1', aggregate: { fwe_sample_memory_bytes: 2048 } },
        { vin: 'V2', aggregate: { fwe_sample_memory_bytes: 4096 } },
      ],
    }));
    await act(async () => {
      render(<EstimatePanel debounceMs={0} body={BASE_BODY} fetcher={fetcher} />);
    });
    await waitFor(() => {
      // Label must say "(largest car)" when falling back to per-car aggregate
      expect(screen.getByText('FWE sample memory (largest car)')).toBeDefined();
      expect(within(screen.getByText('FWE sample memory (largest car)').parentElement!.parentElement!).getByText('4.0 KB')).toBeDefined();
    });
  });

  // ---- Critical: contract fixture — exactly 2 error alerts, no empty alert (M7) ----

  it('M7 catch: contract fixture gives exactly 2 error alerts, none empty (top-level string[] not rendered)', async () => {
    // The endpoint returns top-level refusals as string[], not {code,reason}[].
    // Before fix: each string was spread into RefusalWarningItem causing blank alerts.
    // After fix: only campaign.refusals[0] + cars[0].refusals[0] = 2 error alerts.
    const fetcher = vi.fn(async () => ok(CONTRACT_FIXTURE));
    await act(async () => {
      render(<EstimatePanel debounceMs={0} body={BASE_BODY} fetcher={fetcher} />);
    });
    await waitFor(() => {
      const errorAlerts = document.querySelectorAll('[class*="type-error"]');
      expect(errorAlerts.length).toBe(2);
      for (const el of Array.from(errorAlerts)) {
        expect(el.textContent?.trim()).not.toBe('');
      }
    });
  });

  // ---- MUST 2: refusals and warnings coexist; type distinction ----

  it('M1 catch: refusals render even when warnings exist', async () => {
    const fetcher = vi.fn(async () => ok({
      campaign: {
        refusals: [{ code: 'R1', reason: 'campaign refusal' }],
        warnings: [{ code: 'W1', reason: 'campaign warning' }],
      },
      cars: [],
    }));
    await act(async () => {
      render(<EstimatePanel debounceMs={0} body={BASE_BODY} fetcher={fetcher} />);
    });
    await waitFor(() => {
      expect(screen.getByText(/campaign refusal/)).toBeDefined();
      expect(screen.getByText(/campaign warning/)).toBeDefined();
    });
  });

  it('M4 catch: a campaign refusal renders as an error alert (not warning)', async () => {
    // Mutant M4: type="warning" on refusal alerts — test catches it via CSS class.
    const fetcher = vi.fn(async () => ok({
      campaign: {
        refusals: [{ code: 'R1', reason: 'this is a refusal' }],
        warnings: [],
      },
      cars: [],
    }));
    await act(async () => {
      render(<EstimatePanel debounceMs={0} body={BASE_BODY} fetcher={fetcher} />);
    });
    await waitFor(() => {
      const el = screen.getByText(/this is a refusal/);
      expect(el.closest('[class*="type-error"]')).not.toBeNull();
      expect(el.closest('[class*="type-warning"]')).toBeNull();
    });
  });

  it('a campaign warning renders as a warning alert (not error)', async () => {
    const fetcher = vi.fn(async () => ok({
      campaign: {
        refusals: [],
        warnings: [{ code: 'W1', reason: 'this is a warning' }],
      },
      cars: [],
    }));
    await act(async () => {
      render(<EstimatePanel debounceMs={0} body={BASE_BODY} fetcher={fetcher} />);
    });
    await waitFor(() => {
      const el = screen.getByText(/this is a warning/);
      expect(el.closest('[class*="type-warning"]')).not.toBeNull();
      expect(el.closest('[class*="type-error"]')).toBeNull();
    });
  });

  it('M5 catch: car with both refusal and warning shows both (car refusals not hidden when warnings exist)', async () => {
    // Mutant M5: per-car refusals hidden when the car has warnings.
    const fetcher = vi.fn(async () => ok({
      campaign: { refusals: [], warnings: [] },
      cars: [{
        vin: 'VIN-X',
        refusals: [{ code: 'CAR_R', reason: 'car refusal msg' }],
        warnings: [{ code: 'CAR_W', reason: 'car warning msg' }],
      }],
    }));
    await act(async () => {
      render(<EstimatePanel debounceMs={0} body={BASE_BODY} fetcher={fetcher} />);
    });
    await waitFor(() => {
      const refEl = screen.getByText(/car refusal msg/);
      expect(refEl.closest('[class*="type-error"]')).not.toBeNull();
      const warnEl = screen.getByText(/car warning msg/);
      expect(warnEl.closest('[class*="type-warning"]')).not.toBeNull();
    });
  });

  // ---- MUST 3: metric values appear next to labels (catches swapped-field mutants) ----

  it('M6 catch: each metric shows correct formatted value (upload size from bytes, not samples)', async () => {
    // Mutant M6: fmtBytes(estimate?.samples_per_upload) instead of bytes_per_upload.
    // With samples=100 => "100 B" instead of bytes=2048 => "2.0 KB".
    // Scoping each assertion within its label's container catches swapped-field mutants too:
    //   MB per driving hour ↔ MB per month swapped / upload size ↔ memory swapped.
    const fetcher = vi.fn(async () => ok(TIME_BASED_METRICS_RESPONSE));
    await act(async () => {
      render(<EstimatePanel debounceMs={0} body={BASE_BODY} fetcher={fetcher} />);
    });
    await waitFor(() => {
      // Upload size: bytes_per_upload=2048 => "2.0 KB" (not samples=100 => "100 B")
      expect(within(screen.getByText('Upload size').parentElement!.parentElement!).getByText('2.0 KB')).toBeDefined();
      // Billed messages per upload: 42
      expect(within(screen.getByText('Billed messages per upload').parentElement!.parentElement!).getByText('42')).toBeDefined();
      // MB per driving hour: 0.12 (mutant swaps with MB per month => 3.60)
      expect(within(screen.getByText('MB per driving hour').parentElement!.parentElement!).getByText('0.12 MB')).toBeDefined();
      // MB per month: 3.60 (mutant swaps with MB per driving hour => 0.12)
      expect(within(screen.getByText('MB per month').parentElement!.parentElement!).getByText('3.60 MB')).toBeDefined();
      // FWE sample memory (this campaign): aggregate.fwe_sample_memory_bytes=4800 => "4.7 KB"
      // mutant "upload size ↔ memory swapped" would put "2.0 KB" here instead
      expect(within(screen.getByText('FWE sample memory (this campaign)').parentElement!.parentElement!).getByText('4.7 KB')).toBeDefined();
    });
  });

  // ---- Suggestion 7: 403 fallback to error string ----

  it('non-ok response without errors falls back to the error string (403 case)', async () => {
    const fetcher = vi.fn(async () => ({
      ok: false, status: 403,
      json: async () => ({ error: 'Forbidden: VIN not in account' }),
    } as Response));
    await act(async () => {
      render(<EstimatePanel debounceMs={0} body={BASE_BODY} fetcher={fetcher} />);
    });
    await waitFor(() => {
      expect(screen.getByText(/Forbidden: VIN not in account/)).toBeDefined();
    });
  });

  // ---- MUST 1: per-car section with VIN ----

  it('M2 catch: per-car refusals shown with VIN', async () => {
    const fetcher = vi.fn(async () => ok({
      campaign: { refusals: [], warnings: [] },
      cars: [
        { vin: 'ABC123', refusals: [{ code: 'CAR_ERR', reason: 'per-car error' }], warnings: [] },
      ],
    }));
    await act(async () => {
      render(<EstimatePanel debounceMs={0} body={BASE_BODY} fetcher={fetcher} />);
    });
    await waitFor(() => {
      expect(screen.getByText(/per-car error/)).toBeDefined();
      expect(screen.getByText(/ABC123/)).toBeDefined();
    });
  });

  it('per-car warnings shown with VIN', async () => {
    const fetcher = vi.fn(async () => ok({
      campaign: { refusals: [], warnings: [] },
      cars: [
        { vin: 'XYZ789', refusals: [], warnings: [{ code: 'CAR_WARN', reason: 'per-car warning text' }] },
      ],
    }));
    await act(async () => {
      render(<EstimatePanel debounceMs={0} body={BASE_BODY} fetcher={fetcher} />);
    });
    await waitFor(() => {
      expect(screen.getByText(/per-car warning text/)).toBeDefined();
      expect(screen.getByText(/XYZ789/)).toBeDefined();
    });
  });

  // ---- MUST 1: compression disclaimer always shown ----

  it('M3 catch: compression disclaimer always shown', async () => {
    const fetcher = vi.fn(async () => ok({ campaign: {}, cars: [] }));
    await act(async () => {
      render(<EstimatePanel debounceMs={0} body={BASE_BODY} fetcher={fetcher} />);
    });
    await waitFor(() => {
      expect(screen.getByText(/Compression isn't modelled: compressed uploads are smaller than shown\./)).toBeDefined();
    });
  });

  it('compression disclaimer shown even when refusals and warnings exist', async () => {
    const fetcher = vi.fn(async () => ok({
      campaign: {
        refusals: [{ code: 'R', reason: 'blocked' }],
        warnings: [{ code: 'W', reason: 'warned' }],
      },
      cars: [
        { vin: 'V1', refusals: [{ code: 'VR', reason: 'car blocked' }], warnings: [] },
      ],
    }));
    await act(async () => {
      render(<EstimatePanel debounceMs={0} body={BASE_BODY} fetcher={fetcher} />);
    });
    await waitFor(() => {
      expect(screen.getByText(/Compression isn't modelled: compressed uploads are smaller than shown\./)).toBeDefined();
    });
  });

  it('calls the estimate endpoint with the body', async () => {
    const fetcher = vi.fn(async () => ok({ campaign: {}, cars: [] }));
    await act(async () => {
      render(<EstimatePanel debounceMs={0} body={BASE_BODY} vins={['VIN-A', 'VIN-B']} fetcher={fetcher} />);
    });
    await waitFor(() => expect(fetcher).toHaveBeenCalled());
    const callArgs = fetcher.mock.calls[0] as unknown as [string, RequestInit];
    const [url, init] = callArgs;
    expect(url).toContain('campaigns/estimate');
    const sent = JSON.parse(init.body as string);
    expect(sent.campaignName).toBe('test-campaign');
    expect(sent.vins).toEqual(['VIN-A', 'VIN-B']);
  });
});

describe('EstimatePanel — architect additions (debounce, refusal messages)', () => {
  it('waits for typing to stop: two quick changes give one request', async () => {
    const fetcher = vi.fn(async () => new Response(JSON.stringify({ campaign: { estimate: {}, refusals: [], warnings: [] }, cars: [] }), { status: 200 }));
    const { rerender } = render(<EstimatePanel debounceMs={80} body={BASE_BODY} fetcher={fetcher} />);
    rerender(<EstimatePanel debounceMs={80} body={{ ...BASE_BODY, signalsToCollect: [1, 2] }} fetcher={fetcher} />);
    await waitFor(() => expect(fetcher).toHaveBeenCalledTimes(1));
    await new Promise((r) => setTimeout(r, 150));
    expect(fetcher).toHaveBeenCalledTimes(1);
    const sent = JSON.parse((fetcher.mock.calls[0] as any)[1].body as string);
    expect(sent.signalsToCollect).toEqual([1, 2]);
  });

  it("a 400 shows the server's validation messages, not only the status", async () => {
    const fetcher = vi.fn(async () => new Response(JSON.stringify({ ok: false, errors: [{ code: 'CONDITION_DEPTH', message: 'condition is nested too deeply' }] }), { status: 400 }));
    render(<EstimatePanel debounceMs={0} body={BASE_BODY} fetcher={fetcher} />);
    await waitFor(() => expect(screen.getByText(/condition is nested too deeply/)).toBeTruthy());
  });
});
