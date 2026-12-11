// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Shared typed-count confirmation for group approvals > 10 cars (spec D9d).
// When count > 10, renders a "Type N to confirm" input. The caller gates its
// confirm button using `isCountConfirmed(count, typed)`.

import React from "react";
import { FormField } from "@cloudscape-design/components";

export interface TypedCountConfirmProps {
  count: number;
  typed: string;
  onChange: (v: string) => void;
}

/**
 * Renders a text input "Type N to confirm" when count > 10.
 * Returns null when count ≤ 10 — no gate, no field.
 * Uses a native <input> so tests can fireEvent.change on it directly.
 */
export function TypedCountConfirm({
  count,
  typed,
  onChange,
}: TypedCountConfirmProps): React.ReactElement | null {
  if (count <= 10) return null;
  return (
    <FormField label={`Type ${count} to confirm`} controlId="typed-count-input" data-testid="typed-count-field">
      <input
        id="typed-count-input"
        data-testid="typed-count-input"
        type="text"
        inputMode="numeric"
        value={typed}
        onChange={(e) => onChange(e.target.value)}
        style={{ width: "100%", padding: "6px 8px", fontSize: "14px", boxSizing: "border-box" }}
      />
    </FormField>
  );
}

/**
 * Whether the confirm button may be clicked for this count.
 * count ≤ 10: always allowed (no field shown).
 * count > 10: requires the typed value (trimmed) to equal the count string.
 */
export function isCountConfirmed(count: number, typed: string): boolean {
  if (count <= 10) return true;
  return typed.trim() === String(count);
}
