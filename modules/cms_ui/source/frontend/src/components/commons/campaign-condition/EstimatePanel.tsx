// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * EstimatePanel — POST /campaigns/estimate result display (spec 2026-12-02 §D5, §D6, T9.2).
 *
 * Shows upload size, billed messages per upload, MB/driving-hour, MB/month,
 * FWE memory, and all refusals/warnings from the estimate endpoint.
 * Event campaigns show "depends on how often the condition fires" for rate-based
 * fields that the API returns as null.
 * Always ends with the compression disclaimer note.
 *
 * Injectable `fetcher` for tests; production uses `authFetch`.
 */

import React, { useEffect, useRef, useState } from 'react';
import Alert from '@cloudscape-design/components/alert';
import Box from '@cloudscape-design/components/box';
import ColumnLayout from '@cloudscape-design/components/column-layout';
import SpaceBetween from '@cloudscape-design/components/space-between';
import Spinner from '@cloudscape-design/components/spinner';

import { getDataProcessingApiEndpoint } from '../../../config/api';
import { authFetch } from '../../../utils/authFetch';

// ---------------------------------------------------------------------------
// Types for the /campaigns/estimate response
// ---------------------------------------------------------------------------

export interface EstimateItem {
  samples_per_upload?: number | null;
  bytes_per_upload?: number | null;
  billed_messages_per_upload?: number | null;
  mb_per_driving_hour?: number | null;
  mb_per_month?: number | null;
  [key: string]: unknown;
}

export interface RefusalWarningItem {
  code: string;
  reason: string;
}

export interface AggregateItem {
  fwe_sample_memory_bytes?: number | null;
  [key: string]: unknown;
}

export interface CampaignEstimate {
  estimate?: EstimateItem | null;
  refusals?: RefusalWarningItem[];
  warnings?: RefusalWarningItem[];
  aggregate?: AggregateItem | null;
}

export interface CarEstimate {
  vin: string;
  refusals?: RefusalWarningItem[];
  warnings?: RefusalWarningItem[];
  aggregate?: AggregateItem | null;
}

export interface EstimateResponse {
  lakeEnabled?: boolean;
  sampleBufferCap?: number | null;
  campaign?: CampaignEstimate | null;
  cars?: CarEstimate[];
  /** Top-level refusals are DISTINCT CODE STRINGS, not {code,reason} objects. Not rendered. */
  refusals?: string[];
}

// ---------------------------------------------------------------------------
// Props
// ---------------------------------------------------------------------------

export interface EstimatePanelProps {
  /** The /validate body — reused as-is for /estimate (plus optional vins). */
  body: Record<string, unknown> | null;
  /** VINs to scope the estimate to (≤ 50). */
  vins?: string[];
  /**
   * Dependency injection for tests. When provided, used instead of `authFetch`.
   * Must NOT be used in production.
   */
  fetcher?: (url: string, init: RequestInit) => Promise<Response>;
  /** Wait this long after the last change before calling /estimate (edit-form typing). Tests pass 0. */
  debounceMs?: number;
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

const RATE_EVENT_LABEL = 'depends on how often the condition fires';

function fmtBytes(b: number | null | undefined): string {
  if (b == null) return RATE_EVENT_LABEL;
  if (b < 1024) return `${b} B`;
  if (b < 1024 * 1024) return `${(b / 1024).toFixed(1)} KB`;
  return `${(b / (1024 * 1024)).toFixed(2)} MB`;
}

function fmtNumber(n: number | null | undefined): string {
  if (n == null) return RATE_EVENT_LABEL;
  return n.toLocaleString();
}

function fmtMb(mb: number | null | undefined): string {
  if (mb == null) return RATE_EVENT_LABEL;
  return `${mb.toFixed(2)} MB`;
}

/** Pick the best available memory figure, and return the label that describes its source. */
function resolveMemory(
  campaign: CampaignEstimate | null | undefined,
  cars: CarEstimate[] | undefined,
): { bytes: number; label: string } | null {
  // Prefer campaign-level aggregate when present
  if (campaign?.aggregate?.fwe_sample_memory_bytes != null) {
    return { bytes: campaign.aggregate.fwe_sample_memory_bytes, label: '(this campaign)' };
  }
  // Fall back to largest per-car aggregate
  if (cars && cars.length > 0) {
    let max: number | null = null;
    for (const car of cars) {
      const v = car.aggregate?.fwe_sample_memory_bytes;
      if (v != null && (max === null || v > max)) max = v;
    }
    if (max !== null) return { bytes: max, label: '(largest car)' };
  }
  return null;
}

// ---------------------------------------------------------------------------
// Component
// ---------------------------------------------------------------------------

const EstimatePanel: React.FC<EstimatePanelProps> = ({ body, vins, fetcher, debounceMs = 600 }) => {
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [data, setData] = useState<EstimateResponse | null>(null);

  const fetcherRef = useRef(fetcher);
  useEffect(() => { fetcherRef.current = fetcher; }, [fetcher]);

  const bodyJson: string | null = body === null ? null : JSON.stringify({ ...body, ...(vins && vins.length > 0 ? { vins } : {}) });

  useEffect(() => {
    if (bodyJson === null) {
      setData(null);
      setLoading(false);
      setError(null);
      return;
    }

    setLoading(true);
    setError(null);

    let aborted = false;
    const controller = new AbortController();

    const run = async () => {
      const url = `${getDataProcessingApiEndpoint()}campaigns/estimate`;
      const init: RequestInit = {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: bodyJson,
        signal: controller.signal,
      };
      try {
        const fn = fetcherRef.current ?? authFetch;
        const res = await fn(url, init);
        if (aborted) return;
        let parsed: EstimateResponse;
        try {
          parsed = (await res.json()) as EstimateResponse;
        } catch {
          setError('Invalid response from server');
          setLoading(false);
          return;
        }
        if (!res.ok) {
          const errs = Array.isArray((parsed as any)?.errors) ? (parsed as any).errors : [];
          const msgs = errs.map((e: any) => (e && typeof e.message === 'string' ? e.message : '')).filter(Boolean);
          setError(msgs.length > 0 ? msgs.join('; ') : ((parsed as any)?.error ?? `Server error: ${res.status}`));
          setLoading(false);
          return;
        }
        setData(parsed);
        setLoading(false);
      } catch (err: unknown) {
        if (aborted) return;
        if (err instanceof Error && err.name === 'AbortError') return;
        setError(err instanceof Error ? err.message : String(err));
        setLoading(false);
      }
    };
    const timer = setTimeout(() => { void run(); }, debounceMs);

    return () => {
      aborted = true;
      clearTimeout(timer);
      controller.abort();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [bodyJson, debounceMs]);

  if (loading) {
    return <Spinner />;
  }

  if (error) {
    return <Alert type="error">Estimate unavailable: {error}</Alert>;
  }

  if (!data) return null;

  const campaign = data.campaign ?? null;
  const cars = data.cars ?? [];
  const estimate = campaign?.estimate ?? null;
  const campaignRefusals = campaign?.refusals ?? [];
  const campaignWarnings = campaign?.warnings ?? [];

  // top-level data.refusals are distinct code strings — do NOT render them as items;
  // the campaign and per-car {code,reason} lists already carry every reason.
  const allCampaignRefusals = [...campaignRefusals];

  const memoryBytes = resolveMemory(campaign, cars);

  return (
    <SpaceBetween size="m">
      {/* Upload size metrics */}
      <ColumnLayout columns={2} variant="text-grid">
        <SpaceBetween size="xs">
          <Box variant="awsui-key-label">Upload size</Box>
          <Box>{fmtBytes(estimate?.bytes_per_upload)}</Box>
        </SpaceBetween>
        <SpaceBetween size="xs">
          <Box variant="awsui-key-label">Billed messages per upload</Box>
          <Box>{fmtNumber(estimate?.billed_messages_per_upload)}</Box>
        </SpaceBetween>
        <SpaceBetween size="xs">
          <Box variant="awsui-key-label">MB per driving hour</Box>
          <Box>{fmtMb(estimate?.mb_per_driving_hour)}</Box>
        </SpaceBetween>
        <SpaceBetween size="xs">
          <Box variant="awsui-key-label">MB per month</Box>
          <Box>{fmtMb(estimate?.mb_per_month)}</Box>
        </SpaceBetween>
        {memoryBytes !== null && (
          <SpaceBetween size="xs">
            <Box variant="awsui-key-label">FWE sample memory {memoryBytes.label}</Box>
            <Box>{fmtBytes(memoryBytes.bytes)}</Box>
          </SpaceBetween>
        )}
      </ColumnLayout>

      {/* Campaign-level refusals */}
      {allCampaignRefusals.map((r, i) => (
        <Alert key={`camp-ref-${i}`} type="error">
          [{r.code}] {r.reason}
        </Alert>
      ))}

      {/* Campaign-level warnings */}
      {campaignWarnings.map((w, i) => (
        <Alert key={`camp-warn-${i}`} type="warning">
          [{w.code}] {w.reason}
        </Alert>
      ))}

      {/* Per-car refusals and warnings */}
      {cars.map((car) => (
        <SpaceBetween key={car.vin} size="xs">
          {(car.refusals ?? []).map((r, i) => (
            <Alert key={`${car.vin}-ref-${i}`} type="error">
              {car.vin}: [{r.code}] {r.reason}
            </Alert>
          ))}
          {(car.warnings ?? []).map((w, i) => (
            <Alert key={`${car.vin}-warn-${i}`} type="warning">
              {car.vin}: [{w.code}] {w.reason}
            </Alert>
          ))}
        </SpaceBetween>
      ))}

      {/* Compression disclaimer — always shown */}
      <Box variant="small" color="text-status-inactive">
        Compression isn't modelled: compressed uploads are smaller than shown.
      </Box>
    </SpaceBetween>
  );
};

export default EstimatePanel;
