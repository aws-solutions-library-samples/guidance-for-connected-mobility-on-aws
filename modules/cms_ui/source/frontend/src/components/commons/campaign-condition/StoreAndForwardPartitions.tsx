// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * StoreAndForwardPartitions — UI section for the store-and-forward feature
 * (spec 2026-12-02 §D11, T7.2a-2).
 */

import React from 'react';
import Alert from '@cloudscape-design/components/alert';
import Box from '@cloudscape-design/components/box';
import Button from '@cloudscape-design/components/button';
import ExpandableSection from '@cloudscape-design/components/expandable-section';
import FormField from '@cloudscape-design/components/form-field';
import Input from '@cloudscape-design/components/input';
import SegmentedControl from '@cloudscape-design/components/segmented-control';
import Select from '@cloudscape-design/components/select';
import SpaceBetween from '@cloudscape-design/components/space-between';
import Table from '@cloudscape-design/components/table';
import Toggle from '@cloudscape-design/components/toggle';

import ConditionBuilder from './ConditionBuilder';
import { ConditionExpressionEditor } from './ConditionExpressionEditor';
import type { AgentFeatures } from './eventCaptureFields';
import { newPartition, uploadExpressionOf, type PartitionDraft, type SnfValue } from './snfFields';
import {
  applyUploadOnRequestPreset,
  hasUploadOnRequestPreset,
  removeUploadOnRequestPreset,
} from './uploadOnRequestPreset';

// ---------------------------------------------------------------------------
// Props
// ---------------------------------------------------------------------------

export interface SignalOption {
  value: string;
  label: string;
}

export interface StoreAndForwardPartitionsProps {
  value: SnfValue;
  onChange: (v: SnfValue) => void;
  /** Signals that are being collected (for the per-signal partition assignment table) */
  signals: SignalOption[];
  /** All available signals (for upload condition builder pickers) */
  allSignals: SignalOption[];
  features: AgentFeatures | null;
  /**
   * True when the agent-features fetch completed with an error or non-OK response.
   * When features is null and this is true, show "Couldn't read this deployment's
   * agent features" instead of the loading placeholder.
   */
  featuresLoadFailed?: boolean;
  campaignName: string;
  /** When set, sent as restrictToDecoderManifest in validate bodies (omitted for "All models"). */
  restrictToDecoderManifest?: string;
  /**
   * Integer IDs of the signals currently being collected. Passed to upload-condition
   * editors so their live /validate calls send integers (not objects) for signalsToCollect,
   * matching what the server expects (validate_campaign_content).
   */
  signalsToCollect?: number[];
  /**
   * Optional event reference for event-based campaigns. Passed to upload-condition editors
   * so the live /validate bodies include eventRef for safety campaigns.
   */
  eventRef?: string;
  /**
   * When true, the master Toggle is disabled regardless of feature flags.
   * Pass editSubmitting from the edit form to prevent toggle flips while a save is
   * in flight (the native fieldset disables inputs but not Cloudscape Toggle labels).
   */
  disabled?: boolean;
}

// ---------------------------------------------------------------------------
// Size and TTL unit options
// ---------------------------------------------------------------------------

const SIZE_UNIT_OPTIONS = [
  { value: 'MB', label: 'MB' },
  { value: 'GB', label: 'GB' },
];

const TTL_UNIT_OPTIONS = [
  { value: 'HOURS', label: 'Hours' },
  { value: 'DAYS', label: 'Days' },
  { value: 'WEEKS', label: 'Weeks' },
];

// ---------------------------------------------------------------------------
// StoreAndForwardPartitions
// ---------------------------------------------------------------------------

export const StoreAndForwardPartitions: React.FC<StoreAndForwardPartitionsProps> = ({
  value,
  onChange,
  signals,
  allSignals,
  features,
  featuresLoadFailed = false,
  campaignName,
  restrictToDecoderManifest,
  signalsToCollect = [],
  eventRef,
  disabled = false,
}) => {
  const featureOn = features?.features?.store_and_forward === true;
  const uploadOnRequestOn = features?.features?.upload_on_request === true;
  const disabledReason: string | undefined = featureOn
    ? undefined
    : features === null
      ? featuresLoadFailed
        ? "Couldn't read this deployment's agent features"
        : 'Loading agent features…'
      : (features?.reasons?.store_and_forward ?? "Couldn't read this deployment's agent features");

  const handleToggle = (checked: boolean) => {
    onChange({ ...value, enabled: checked });
  };

  const handleAddPartition = () => {
    if (value.partitions.length >= 20) return;
    onChange({
      ...value,
      partitions: [...value.partitions, newPartition(value.partitions.length)],
    });
  };

  const handleRemovePartition = (index: number) => {
    if (value.partitions.length <= 1) return;
    const removed = value.partitions[index];
    // Re-assign any signals pointing at the removed partition to the first remaining partition.
    // The first partition is the default — entries for it are omitted in signalPartition,
    // so just drop entries that pointed at the removed partition.
    const remaining = value.partitions.filter((_, i) => i !== index);
    const updatedSignalPartition: Record<string, string> = {};
    for (const [sigId, pKey] of Object.entries(value.signalPartition)) {
      if (pKey !== removed.key) {
        updatedSignalPartition[sigId] = pKey;
      }
      // pKey === removed.key → drop: signal falls back to the new first partition (default)
    }
    onChange({ ...value, partitions: remaining, signalPartition: updatedSignalPartition });
  };

  const handlePartitionChange = (index: number, updated: PartitionDraft) => {
    // Update the partition at index — no re-keying of signalPartition.
    // signalPartition is keyed by stable PartitionDraft.key (W8), so it is unaffected by id renames.
    const partitions = value.partitions.map((p, i) => (i === index ? updated : p));
    onChange({ ...value, partitions });
  };

  const handleSignalPartitionChange = (sigId: string, partitionKey: string) => {
    const firstKey = value.partitions[0]?.key;
    const updated = { ...value.signalPartition };
    if (partitionKey === firstKey || partitionKey === '') {
      // first partition is the default — omit the key
      delete updated[sigId];
    } else {
      updated[sigId] = partitionKey;
    }
    onChange({ ...value, signalPartition: updated });
  };

  // partitionOptions for the signal assignment table: value = stable key, label = current id
  const partitionOptions = value.partitions.map((p) => ({
    value: p.key,
    label: p.id,
  }));

  const content = (
    <SpaceBetween size="m">
      {/* Master toggle */}
      <Toggle
        checked={value.enabled}
        onChange={({ detail }) => handleToggle(detail.checked)}
        disabled={!featureOn || disabled}
      >
        Store on the car and upload on a condition
      </Toggle>

      {value.enabled && (
        <>
          {/* Warning about data deletion */}
          <Alert type="warning">
            Uploads nothing live: collected data is stored on the car and sent only when a
            partition&apos;s upload condition is true. Editing, suspending or removing this campaign
            deletes data stored on the car that has not been uploaded.
          </Alert>

          {/* Partition list */}
          <SpaceBetween size="s">
            <Box variant="h4">Partitions</Box>
            {value.partitions.map((p, i) => (
              <ExpandableSection
                key={p.key}
                headerText={p.id || `Partition ${i + 1}`}
                defaultExpanded={i === 0}
              >
                <SpaceBetween size="s">
                  {/* Partition id */}
                  <FormField
                    label="Partition ID"
                    constraintText="1–64 characters: letters, digits, underscore, hyphen"
                  >
                    <Input
                      value={p.id}
                      onChange={({ detail }) =>
                        handlePartitionChange(i, { ...p, id: detail.value })
                      }
                      disabled={!featureOn}
                    />
                  </FormField>

                  {/* Storage location (folder) */}
                  <FormField
                    label="Storage folder"
                    constraintText="1–64 characters: letters, digits, underscore, hyphen"
                  >
                    <Input
                      value={p.storageLocation}
                      onChange={({ detail }) =>
                        handlePartitionChange(i, { ...p, storageLocation: detail.value })
                      }
                      disabled={!featureOn}
                    />
                  </FormField>

                  {/* Size */}
                  <FormField label="Maximum size">
                    <SpaceBetween direction="horizontal" size="xs">
                      <Input
                        type="number"
                        value={p.sizeValue}
                        onChange={({ detail }) =>
                          handlePartitionChange(i, { ...p, sizeValue: detail.value })
                        }
                        disabled={!featureOn}
                      />
                      <Select
                        selectedOption={
                          SIZE_UNIT_OPTIONS.find((o) => o.value === p.sizeUnit) ??
                          SIZE_UNIT_OPTIONS[0]
                        }
                        onChange={({ detail }) =>
                          handlePartitionChange(i, {
                            ...p,
                            sizeUnit: detail.selectedOption.value as 'MB' | 'GB',
                          })
                        }
                        options={SIZE_UNIT_OPTIONS}
                        disabled={!featureOn}
                      />
                    </SpaceBetween>
                  </FormField>

                  {/* TTL */}
                  <FormField label="Keep at least">
                    <SpaceBetween direction="horizontal" size="xs">
                      <Input
                        type="number"
                        value={p.ttlValue}
                        onChange={({ detail }) =>
                          handlePartitionChange(i, { ...p, ttlValue: detail.value })
                        }
                        disabled={!featureOn}
                      />
                      <Select
                        selectedOption={
                          TTL_UNIT_OPTIONS.find((o) => o.value === p.ttlUnit) ??
                          TTL_UNIT_OPTIONS[1]
                        }
                        onChange={({ detail }) =>
                          handlePartitionChange(i, {
                            ...p,
                            ttlUnit: detail.selectedOption.value as 'HOURS' | 'DAYS' | 'WEEKS',
                          })
                        }
                        options={TTL_UNIT_OPTIONS}
                        disabled={!featureOn}
                      />
                    </SpaceBetween>
                  </FormField>

                  {/* CMS upload-on-request preset (T7.3) — shown only when upload_on_request feature is on */}
                  {uploadOnRequestOn && (
                    <SpaceBetween size="xxs">
                      <Toggle
                        checked={
                          p.uploadMode === 'expression' &&
                          hasUploadOnRequestPreset(p.uploadExpression)
                        }
                        onChange={({ detail }) => {
                          if (detail.checked) {
                            const base = uploadExpressionOf(p);
                            const newExpr = applyUploadOnRequestPreset(base);
                            handlePartitionChange(i, {
                              ...p,
                              uploadExpression: newExpr,
                              uploadMode: 'expression',
                            });
                          } else {
                            const newExpr = removeUploadOnRequestPreset(p.uploadExpression);
                            handlePartitionChange(i, { ...p, uploadExpression: newExpr });
                          }
                        }}
                        disabled={!featureOn}
                      >
                        When requested from CMS
                      </Toggle>
                      <Box variant="small">
                        The car must report the request signal; CMS sends it with the
                        &ldquo;Request stored data upload&rdquo; remote command.
                      </Box>
                    </SpaceBetween>
                  )}

                  {/* Upload condition */}
                  <FormField label="Upload condition">
                    <SegmentedControl
                      selectedId={p.uploadMode}
                      onChange={({ detail }) =>
                        handlePartitionChange(i, {
                          ...p,
                          uploadMode: detail.selectedId as 'builder' | 'expression',
                        })
                      }
                      options={[
                        { id: 'builder', text: 'Builder', disabled: !featureOn },
                        { id: 'expression', text: 'Expression', disabled: !featureOn },
                      ]}
                    />
                    {p.uploadMode === 'builder' ? (
                      <ConditionBuilder
                        shape={p.uploadBuilder}
                        onChange={(shape) =>
                          handlePartitionChange(i, { ...p, uploadBuilder: shape })
                        }
                        signals={allSignals}
                      />
                    ) : (
                      <ConditionExpressionEditor
                        value={p.uploadExpression}
                        onChange={(expr) =>
                          handlePartitionChange(i, { ...p, uploadExpression: expr })
                        }
                        campaignName={campaignName}
                        restrictToDecoderManifest={restrictToDecoderManifest}
                        signalsToCollect={signalsToCollect}
                        signals={allSignals}
                        schemeType="CONDITION_BASED"
                        eventRef={eventRef}
                      />
                    )}
                  </FormField>

                  {/* Remove button (only when >1 partition) */}
                  {value.partitions.length > 1 && (
                    <Button
                      variant="normal"
                      iconName="remove"
                      onClick={() => handleRemovePartition(i)}
                      disabled={!featureOn}
                    >
                      Remove partition
                    </Button>
                  )}
                </SpaceBetween>
              </ExpandableSection>
            ))}

            {/* Add partition button */}
            {value.partitions.length < 20 && (
              <Button
                variant="normal"
                iconName="add-plus"
                onClick={handleAddPartition}
                disabled={!featureOn}
              >
                Add partition
              </Button>
            )}
          </SpaceBetween>

          {/* Per-signal partition assignment table */}
          {signals.length > 0 && value.partitions.length > 1 && (
            <SpaceBetween size="s">
              <Box variant="h4">Signal partition assignment</Box>
              <Box variant="p">
                Each collected signal is stored in one partition. Unassigned signals go to the
                first partition by default.
              </Box>
              <Table
                items={signals}
                columnDefinitions={[
                  { id: 'signal', header: 'Signal', cell: (s) => s.label },
                  {
                    id: 'partition',
                    header: 'Partition',
                    cell: (s) => {
                      // signalPartition maps signal ID → partition key (W8)
                      const assignedKey = value.signalPartition[s.value] ?? value.partitions[0]?.key ?? '';
                      return (
                        <Select
                          selectedOption={
                            partitionOptions.find((o) => o.value === assignedKey) ??
                            partitionOptions[0]
                          }
                          onChange={({ detail }) =>
                            handleSignalPartitionChange(s.value, detail.selectedOption.value!)
                          }
                          options={partitionOptions}
                          disabled={!featureOn}
                        />
                      );
                    },
                  },
                ]}
              />
            </SpaceBetween>
          )}
        </>
      )}
    </SpaceBetween>
  );

  return (
    <ExpandableSection
      headerText="Store and forward"
      headerDescription={!featureOn ? disabledReason : undefined}
      defaultExpanded={false}
      data-testid="snf-section"
    >
      {content}
    </ExpandableSection>
  );
};

export default StoreAndForwardPartitions;

// Re-export uploadExpressionOf for wizard use
export { uploadExpressionOf };
