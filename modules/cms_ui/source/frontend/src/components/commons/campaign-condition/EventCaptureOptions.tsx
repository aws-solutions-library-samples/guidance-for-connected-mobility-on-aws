// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * EventCaptureOptions — event-capture section for the CreateCampaignWizard
 * (spec 2026-12-02 §D4, T7.2a-1).
 *
 * No API calls. All state is controlled via value/onChange props.
 */

import React from 'react';
import Box from '@cloudscape-design/components/box';
import ExpandableSection from '@cloudscape-design/components/expandable-section';
import FormField from '@cloudscape-design/components/form-field';
import Input from '@cloudscape-design/components/input';
import SpaceBetween from '@cloudscape-design/components/space-between';
import Toggle from '@cloudscape-design/components/toggle';

import {
  defaultEventCapture,
  preTriggerOptions,
  type AgentFeatures,
  type EventCaptureValue,
} from './eventCaptureFields';

export type { AgentFeatures, EventCaptureValue };

export interface EventCaptureOptionsProps {
  value: EventCaptureValue;
  onChange: (v: EventCaptureValue) => void;
  schemeType: string;
  features: AgentFeatures | null;
  /**
   * True when the agent-features fetch completed with an error or non-OK response.
   * When features is null and this is true, show "Couldn't read this deployment's
   * agent features" instead of leaving the reason undefined.
   */
  featuresLoadFailed?: boolean;
  /**
   * When true, every Toggle in this section is disabled regardless of feature flags.
   * Pass editSubmitting from the edit form to prevent toggle flips while a save is
   * in flight (the native fieldset disables inputs but not Cloudscape Toggle labels).
   */
  disabled?: boolean;
}

export const EventCaptureOptions: React.FC<EventCaptureOptionsProps> = ({
  value,
  onChange,
  schemeType,
  features,
  featuresLoadFailed = false,
  disabled = false,
}) => {
  // Pre-trigger toggle is disabled when bufferAboveOne is not explicitly true
  const preTriggerDisabled = features?.bufferAboveOne !== true;
  const preTriggerDisabledReason: string | undefined =
    features === null
      ? featuresLoadFailed
        ? "Couldn't read this deployment's agent features"
        : undefined
      : preTriggerDisabled
        ? (features.reasons?.bufferAboveOne ?? "Couldn't read this deployment's agent features")
        : undefined;

  // Live sample-count preview (shown when helper is enabled with valid fields)
  let sampleCountPreview: number | null = null;
  if (value.preTrigger.enabled) {
    const beforeS = Number(value.preTrigger.beforeSeconds);
    const afterS = Number(value.preTrigger.afterSeconds);
    const sampleMs = Number(value.preTrigger.sampleEveryMs);
    if (beforeS > 0 && afterS > 0 && Number.isInteger(sampleMs) && sampleMs >= 1) {
      sampleCountPreview = preTriggerOptions(beforeS, afterS, sampleMs).perSignal.maxSampleCount;
    }
  }

  const setPreTrigger = (patch: Partial<EventCaptureValue['preTrigger']>) =>
    onChange({ ...value, preTrigger: { ...value.preTrigger, ...patch } });

  return (
    <ExpandableSection headerText="Event capture" defaultExpanded>
      <SpaceBetween size="s">
        {/* Post-trigger duration — CONDITION_BASED only */}
        {schemeType === 'CONDITION_BASED' && (
          <FormField
            label="Post-trigger duration (seconds)"
            constraintText="0–600 seconds"
          >
            <Input
              type="number"
              value={value.postTriggerSeconds}
              onChange={({ detail }) =>
                onChange({ ...value, postTriggerSeconds: detail.value })
              }
              placeholder="0–600"
            />
          </FormField>
        )}

        {/* Pre-trigger history helper */}
        <FormField label="Pre-trigger history">
          <SpaceBetween size="xs">
            <Toggle
              checked={value.preTrigger.enabled}
              disabled={preTriggerDisabled || disabled}
              description={preTriggerDisabledReason}
              onChange={({ detail }) => setPreTrigger({ enabled: detail.checked })}
            >
              Enable pre-trigger history
            </Toggle>

            {value.preTrigger.enabled && (
              <SpaceBetween size="xs">
                <FormField label="Before trigger (seconds)">
                  <Input
                    type="number"
                    value={value.preTrigger.beforeSeconds}
                    onChange={({ detail }) => setPreTrigger({ beforeSeconds: detail.value })}
                  />
                </FormField>
                <FormField label="After trigger (seconds)">
                  <Input
                    type="number"
                    value={value.preTrigger.afterSeconds}
                    onChange={({ detail }) => setPreTrigger({ afterSeconds: detail.value })}
                  />
                </FormField>
                <FormField label="Sample every (ms)">
                  <Input
                    type="number"
                    value={value.preTrigger.sampleEveryMs}
                    onChange={({ detail }) => setPreTrigger({ sampleEveryMs: detail.value })}
                  />
                </FormField>
                {sampleCountPreview !== null && (
                  <Box variant="small">keeps about {sampleCountPreview} samples per signal</Box>
                )}
              </SpaceBetween>
            )}
          </SpaceBetween>
        </FormField>

        {/* Store while offline */}
        <Toggle
          checked={value.storeWhileOffline}
          disabled={disabled}
          onChange={({ detail }) => onChange({ ...value, storeWhileOffline: detail.checked })}
        >
          Store while offline
        </Toggle>

        {/* Compress uploads */}
        <SpaceBetween size="xxs">
          <Toggle
            checked={value.compress}
            disabled={disabled}
            onChange={({ detail }) => onChange({ ...value, compress: detail.checked })}
          >
            Compress uploads (Snappy)
          </Toggle>
          <Box variant="small" color="text-status-inactive">
            CMS defaults to off; FleetWise defaults to Snappy
          </Box>
        </SpaceBetween>
      </SpaceBetween>
    </ExpandableSection>
  );
};

export { defaultEventCapture };
export default EventCaptureOptions;
