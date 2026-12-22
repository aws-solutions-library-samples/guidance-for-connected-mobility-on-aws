// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Pure helpers for rendering collectionScheme options and dataPartitions as
// human-readable text. No React dependency — safe to use in both table cells
// and detail panels.
//
// Spec 2026-12-02-fwe-campaign-expressiveness D4 / D11 / T7.2b.

/**
 * Replace every `signal(N)` token (whitespace-tolerant, matching the server's
 * `_build_display` regex) with `Name (N)`.  Unknown IDs are left as written.
 *
 * @param text   - The expression string to process.
 * @param names  - Map from signal ID → name string.
 */
export function replaceSignalTokens(
  text: string,
  names: Record<number, string>,
): string {
  // The /g flag is required: every occurrence must be replaced, not just the first.
  return text.replace(/\bsignal\s*\(\s*(\d+)\s*\)/g, (_match, id) => {
    const n = Number(id);
    const name = names[n];
    return name ? `${name} (${id})` : _match;
  });
}

/**
 * Concise one-line summary of the collection scheme, with signal names
 * substituted into condition expressions.
 */
export function schemeSummary(
  cs: {
    type?: string;
    periodMs?: number;
    conditionExpression?: string;
  },
  names: Record<number, string>,
): string {
  if (!cs) return '—';
  if (cs.type === 'TIME_BASED') return `Every ${(cs.periodMs ?? 0) / 1000}s`;
  if (cs.type === 'CONDITION_BASED') {
    const expr = cs.conditionExpression || '';
    return expr ? replaceSignalTokens(expr, names) : 'Condition';
  }
  return cs.type || '—';
}

/**
 * Zero or more sentences describing the non-default options on the scheme.
 * Absent options produce no entry (the default is assumed by the operator).
 */
export function optionsText(
  cs: {
    postTriggerCollectionDuration?: number;
    spoolingMode?: string;
    compression?: string;
    signalOptions?: Record<string, {
      maxSampleCount?: number;
      minimumSamplingIntervalMs?: number;
      dataPartitionId?: string;
    }>;
  },
  names: Record<number, string>,
): string[] {
  const lines: string[] = [];

  // D4 treats 0 as the default value ("absent says nothing"), so only emit when > 0.
  if (cs.postTriggerCollectionDuration != null && cs.postTriggerCollectionDuration > 0) {
    const secs = cs.postTriggerCollectionDuration / 1000;
    lines.push(`Keeps collecting for ${secs} s after the trigger`);
  }

  if (cs.spoolingMode === 'TO_DISK') {
    lines.push('Stores data on the car while offline');
  }

  if (cs.compression === 'SNAPPY') {
    lines.push('Compresses uploads (Snappy)');
  }

  if (cs.signalOptions) {
    for (const [rawId, opts] of Object.entries(cs.signalOptions)) {
      const id = Number(rawId);
      const name = names[id] ?? `signal(${rawId})`;
      const parts: string[] = [];
      if (opts.maxSampleCount != null) {
        parts.push(`up to ${opts.maxSampleCount} samples per upload`);
      }
      if (opts.minimumSamplingIntervalMs != null) {
        parts.push(`at most one every ${opts.minimumSamplingIntervalMs} ms`);
      }
      if (opts.dataPartitionId != null) {
        parts.push(`partition ${opts.dataPartitionId}`);
      }
      if (parts.length > 0) {
        lines.push(`${name} (${rawId}): ${parts.join(', ')}`);
      }
    }
  }

  return lines;
}

/**
 * Zero or more lines describing the dataPartitions (store-and-forward).
 * Returns an empty array when there are no partitions.
 * When partitions exist, appends two fixed warning lines after the per-partition lines.
 */
export function partitionsText(
  cs: {
    dataPartitions?: Array<{
      id: string;
      storageOptions?: {
        storageLocation?: string;
        maximumSize?: { value: number; unit: string };
        minimumTimeToLive?: { value: number; unit: string };
      };
      uploadOptions?: { expression?: string };
    }>;
  },
  names: Record<number, string>,
): string[] {
  if (!cs.dataPartitions || cs.dataPartitions.length === 0) return [];

  const lines: string[] = [];
  for (const p of cs.dataPartitions) {
    const so = p.storageOptions;
    const maxSize = so?.maximumSize
      ? `${so.maximumSize.value} ${so.maximumSize.unit}`
      : '?';
    const ttl = so?.minimumTimeToLive
      ? `${so.minimumTimeToLive.value} ${so.minimumTimeToLive.unit.toLowerCase()}`
      : '?';
    const loc = so?.storageLocation ?? '?';
    const uploadExpr = p.uploadOptions?.expression
      ? replaceSignalTokens(p.uploadOptions.expression, names)
      : '?';
    lines.push(
      `Partition ${p.id}: up to ${maxSize} in folder ${loc}, kept at least ${ttl}; uploads when ${uploadExpr}`,
    );
  }

  lines.push(
    'Uploads nothing live: data is stored on the car and sent only when a partition\'s upload condition is true.',
  );
  lines.push(
    'Editing, suspending or removing this campaign deletes data stored on the car that has not been uploaded.',
  );

  return lines;
}
