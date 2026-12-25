import React, { useState, useEffect, useMemo } from 'react';
import {
  Table, Box, Header, Button, SpaceBetween, StatusIndicator, Badge, Modal,
  KeyValuePairs, Select, FormField, Multiselect, Alert, ButtonDropdown
} from '@cloudscape-design/components';
import { getDataProcessingApiEndpoint, getRuntimeConfig } from '../../../config/api';
import { authFetch } from '../../../utils/authFetch';
import CreateCampaignWizard from '../../commons/CreateCampaignWizard';
import { campaignSyncLabel } from '../../data-processing/campaignSyncStatus';
import { schemeSummary, optionsText, partitionsText } from '../../commons/campaign-condition/campaignOptionsText';
import { scheduleLabel, scheduleStateText, scheduleStatusType } from '../../commons/campaign-schedule';

interface Campaign {
  campaignId: string;
  campaignName: string;
  targetArn: string;
  status: string;
  /** Spec 2026-12-23-campaign-schedule: epoch seconds, and SCHEDULED / RUNNING / EXPIRED / INVALID from the API. */
  startTime?: number;
  expiryTime?: number;
  scheduleState?: string;
  sourceFleetId?: string;
  sourceFleetCampaignId?: string;
  decoderManifestId?: string;
  restrictToDecoderManifest?: string | null;
  collectionScheme?: {
    type: string;
    conditionExpression?: string;
    periodMs?: number;
    minimumIntervalMs?: number;
    triggerMode?: string;
  };
  signalsToCollect?: number[];
  eventRef?: string;
  // D7 sync-status fields (epoch ms)
  syncStatus?: string;
  syncId?: string;
  syncIdSince?: number;
  carSyncSince?: number;
  carSyncId?: string;
  syncReason?: string;
  lastCheckinAt?: number;
  undecodableSignals?: number[];
  /** True for rows built from fleetWideCampaigns (all-target, read-only). */
  isFleetWide?: boolean;
}

/** Per-car status entry from D6 vehicle-campaign-status table, returned in carStatus map */
interface CarStatusEntry {
  syncStatus?: string;
  syncId?: string;
  syncIdSince?: number;
  syncReason?: string;
  carSyncId?: string;
  carSyncSince?: number;
  lastCheckinAt?: number;
  undecodableSignals?: number[];
  decoderManifestSyncId?: string;
  modelManifestName?: string;
  restrictToDecoderManifest?: string | null;
}

interface Props {
  vehicleId?: string;
  onCountChange?: (count: number) => void;
  /**
   * platform-admin, or fleet-operator on this vehicle's fleet. When false the
   * table is read-only: no Create, Assign, Suspend/Resume/Remove and no row
   * selection (spec 2026-09-30-cms-vehicle-detail-ia D4: read-only personas see
   * no write affordance anywhere on the vehicle page).
   */
  canWrite: boolean;
}

// FleetWise campaign statuses: CREATING → WAITING_FOR_APPROVAL → RUNNING → SUSPENDED
const statusType = (s: string): 'success' | 'warning' | 'info' | 'stopped' | 'loading' => {
  switch (s) {
    case 'RUNNING': return 'success';
    case 'SUSPENDED': return 'stopped';
    case 'WAITING_FOR_APPROVAL': return 'warning';
    case 'CREATING': return 'loading';
    default: return 'info';
  }
};

const schemeLabel = (cs?: Campaign['collectionScheme'], names?: Record<number, string>) => {
  if (!cs) return 'N/A';
  return schemeSummary(cs, names ?? {});
};

/** Derive a "Vehicle models" label from a campaign row's restrict/legacy fields. */
export function vehicleModelsLabel(c: { restrictToDecoderManifest?: string | null; decoderManifestId?: string }): string {
  if (c.restrictToDecoderManifest) {
    return `Only cars using ${c.restrictToDecoderManifest}`;
  }
  // Retire D8: absent = All models; any other legacy value (the retired baseline included) is not sent.
  if (c.decoderManifestId && c.decoderManifestId.trim()) {
    return `Legacy manifest ${c.decoderManifestId} (not sent; set a model restriction)`;
  }
  return 'All models';
}

/**
 * Check if assign response has a skipped entry for this vehicle.
 * Returns the error string to show, or null.
 */
export function getSkipError(
  vehicleId: string,
  skipped: Array<{ vehicleId: string; reason?: string; code?: string }>,
): string | null {
  const hit = skipped.find(s => s.vehicleId === vehicleId);
  if (!hit) return null;
  return `Skipped: ${hit.reason ?? hit.code ?? 'no reason given'}`;
}

/** Build the per-car sync health label text from carStatus data. */
export function carStatusSyncLabel(cs: CarStatusEntry): { text: string; detail?: string } {
  const status = cs.syncStatus ?? 'UNKNOWN';
  const manifParts: string[] = [];
  if (cs.decoderManifestSyncId) {
    // Retire D3: no fallback manifest; the old `manifestFallback` attribute is historical and not shown.
    manifParts.push(cs.decoderManifestSyncId);
  }
  const manifText = manifParts.length > 0 ? manifParts.join(', ') : undefined;

  const undecodable = (cs.undecodableSignals ?? []).length > 0
    ? `undecodable: ${cs.undecodableSignals!.join(', ')}`
    : undefined;

  if (status === 'NOT_SENT') {
    const reason = cs.syncReason ?? 'unknown reason';
    const detail = [manifText, undecodable].filter(Boolean).join('; ') || undefined;
    return { text: `Not sent: ${reason}`, detail };
  }

  const detail = [manifText, undecodable].filter(Boolean).join('; ') || undefined;
  // Fix Group 4 (spec 2026-12-23-campaign-schedule): the schedule ended and the car dropped the scheme.
  if (status === 'EXPIRED') return { text: 'Expired: not collecting', detail };
  return { text: status, detail };
}

/** StatusIndicator type for the Sync Health cell. EXPIRED (schedule ended) is stopped, not an error. */
export function carStatusIndicatorType(
  syncStatus?: string,
): 'success' | 'stopped' | 'loading' | 'info' {
  if (syncStatus === 'HEALTHY' || syncStatus === 'IN_SYNC') return 'success';
  if (syncStatus === 'NOT_SENT' || syncStatus === 'EXPIRED') return 'stopped';
  if (syncStatus === 'PENDING') return 'loading';
  return 'info';
}

const VehicleCampaignsTable: React.FC<Props> = ({ vehicleId, onCountChange, canWrite }) => {
  const [campaigns, setCampaigns] = useState<Campaign[]>([]);
  /** Fleet-wide (all-target) rows returned by the vehicle query (D6/C1 fix). */
  const [fleetWideCampaigns, setFleetWideCampaigns] = useState<Campaign[]>([]);
  const [carStatus, setCarStatus] = useState<Record<string, CarStatusEntry>>({});
  const [loading, setLoading] = useState(true);
  const [actionLoading, setActionLoading] = useState(false);
  const [selectedItems, setSelectedItems] = useState<Campaign[]>([]);
  const [detailVisible, setDetailVisible] = useState(false);
  const [detailCampaign, setDetailCampaign] = useState<Campaign | null>(null);
  const [schemeDetail, setSchemeDetail] = useState<any>(null);
  // Signal catalog: id → { signal_name }
  const [signalNames, setSignalNames] = useState<Record<number, string>>({});

  // Assign modal state
  const [assignVisible, setAssignVisible] = useState(false);
  const [createWizardVisible, setCreateWizardVisible] = useState(false);
  const [templates, setTemplates] = useState<Campaign[]>([]);
  const [selectedTemplate, setSelectedTemplate] = useState<any>(null);
  const [assignError, setAssignError] = useState('');

  const apiBase = getDataProcessingApiEndpoint();

  /**
   * D6/review-g6-c2 C1/W1 fix: build a merged display list from `campaigns`
   * (car's own vehicle: rows) plus fleet-wide rows from `fleetWideCampaigns`
   * (the caller-visible RUNNING `all` rows returned by the API).  Fleet-wide
   * rows are tagged `isFleetWide: true` and are read-only (not selectable, no
   * write action targets them).  A bare carStatus key with no matching row is
   * NOT shown (removed campaign status entries live 30 days; showing them
   * re-reports a completed removal as failed — W1).
   */
  const displayRows: Campaign[] = useMemo(() => {
    return [
      ...campaigns,
      ...fleetWideCampaigns,
    ];
  }, [campaigns, fleetWideCampaigns]);

  const load = async () => {
    if (!vehicleId || !apiBase) { setLoading(false); return; }
    setLoading(true);
    try {
      const res = await authFetch(`${apiBase}campaigns?vehicle=${encodeURIComponent(vehicleId)}`);
      const data = await res.json();
      const ownRows = (data.campaigns || []).filter((c: Campaign) => c.targetArn !== 'template');
      setCampaigns(ownRows);
      // Fleet-wide rows: caller-visible RUNNING `all` rows, tagged read-only.
      const fwRows: Campaign[] = (data.fleetWideCampaigns || []).map((c: Campaign) => ({ ...c, isFleetWide: true }));
      setFleetWideCampaigns(fwRows);
      onCountChange?.(ownRows.length + fwRows.length);
      // D6: per-car status from vehicle-campaign-status table (filtered to own rows + fleet-wide rows by API)
      setCarStatus(data.carStatus ?? {});
    } catch (e) {
      console.error('Failed to load campaigns:', e);
    }
    setLoading(false);
  };

  useEffect(() => {
    load();
    // Load signal catalog for name substitution; on failure keep empty map (IDs show as written)
    const mainApiEndpoint = getRuntimeConfig().apiEndpoint;
    authFetch(`${mainApiEndpoint}api/v1/signal-catalog`)
      .then(r => r.json())
      .then((d: any) => {
        const m: Record<number, string> = {};
        (d.signals || []).forEach((s: any) => { if (s.signal_name) m[s.signal_id] = s.signal_name; });
        setSignalNames(m);
      })
      .catch(() => {});
  }, [vehicleId, apiBase]); // eslint-disable-line react-hooks/exhaustive-deps

  const loadTemplates = async () => {
    try {
      const res = await authFetch(`${apiBase}campaigns`);
      const data = await res.json();
      setTemplates((data.campaigns || []).filter((c: Campaign) => c.targetArn === 'template'));
    } catch { /* ignore */ }
  };

  const updateStatus = async (action: 'SUSPEND' | 'RESUME') => {
    if (!selectedItems.length) return;
    setActionLoading(true);
    const newStatus = action === 'SUSPEND' ? 'SUSPENDED' : 'RUNNING';
    try {
      for (const c of selectedItems) {
        if (c.isFleetWide) continue; // fleet-wide rows are read-only
        await authFetch(`${apiBase}campaigns`, {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ campaignId: c.campaignId, status: newStatus })
        });
      }
      setSelectedItems([]);
      await load();
    } catch (e) {
      console.error('Failed to update campaign:', e);
    }
    setActionLoading(false);
  };

  const deleteCampaigns = async () => {
    if (!selectedItems.length) return;
    setActionLoading(true);
    try {
      for (const c of selectedItems) {
        if (c.isFleetWide) continue; // fleet-wide rows are read-only; never DELETE them
        await authFetch(`${apiBase}campaigns?campaignId=${encodeURIComponent(c.campaignId)}`, {
          method: 'DELETE'
        });
      }
      setSelectedItems([]);
      await load();
    } catch (e) {
      console.error('Failed to delete campaign:', e);
    }
    setActionLoading(false);
  };

  const assignCampaign = async () => {
    if (!selectedTemplate || !vehicleId) return;
    setAssignError('');
    setActionLoading(true);
    try {
      const res = await authFetch(`${apiBase}campaigns/assign`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ campaignName: selectedTemplate.value, vehicles: [vehicleId] })
      });
      if (!res.ok) {
        const err = await res.json();
        setAssignError(err.error || 'Assignment failed');
      } else {
        const data = await res.json().catch(() => ({}));
        const refused = data?.rejected ?? [];
        if (refused.length > 0) {
          setAssignError(
            `Assignment refused: ${refused[0].reason ?? 'no reason given'}`
          );
        } else {
          // D5: a pinned campaign skips cars on another manifest; show skip reason for this car.
          const skipped: Array<{ vehicleId: string; reason?: string; code?: string }> = data?.skipped ?? [];
          const skipError = getSkipError(vehicleId, skipped);
          if (skipError) {
            setAssignError(skipError);
          } else {
            setAssignVisible(false);
            setSelectedTemplate(null);
            await load();
          }
        }
      }
    } catch (e) {
      setAssignError('Network error');
    }
    setActionLoading(false);
  };

  const viewDetail = async (c: Campaign) => {
    setDetailCampaign(c);
    setDetailVisible(true);
    setSchemeDetail(null);
    try {
      const res = await authFetch(`${apiBase}campaigns/collection-scheme?name=${encodeURIComponent(c.campaignId)}`);
      const data = await res.json();
      setSchemeDetail(data.collectionScheme || null);
    } catch { /* ignore */ }
  };

  const openAssign = () => {
    loadTemplates();
    setAssignVisible(true);
    setAssignError('');
    setSelectedTemplate(null);
  };

  // Determine available actions based on selection
  const hasRunning = selectedItems.some(c => c.status === 'RUNNING');
  const hasSuspended = selectedItems.some(c => c.status === 'SUSPENDED');
  const totalCount = campaigns.length + fleetWideCampaigns.length;
  const headerCounter = fleetWideCampaigns.length > 0
    ? `(${totalCount}, ${fleetWideCampaigns.length} fleet-wide)`
    : `(${totalCount})`;

  return (
    <>
      <Table
        data-testid="vehicle-campaigns-table"
        loading={loading}
        loadingText="Loading campaigns..."
        wrapLines
        selectionType={canWrite ? 'multi' : undefined}
        isItemDisabled={(c) => !!c.isFleetWide}
        selectedItems={selectedItems}
        onSelectionChange={({ detail }) => setSelectedItems(detail.selectedItems)}
        header={
          <Header counter={headerCounter}
            actions={
              <SpaceBetween direction="horizontal" size="xs">
                {canWrite && (
                <>
                <Button onClick={() => setCreateWizardVisible(true)} variant="primary">Create campaign</Button>
                <Button onClick={openAssign}>Assign existing</Button>
                <ButtonDropdown
                  items={[
                    { id: 'suspend', text: 'Suspend', disabled: !hasRunning || actionLoading || selectedItems.some((c: Campaign) => c.sourceFleetId || c.isFleetWide) },
                    { id: 'resume', text: 'Resume', disabled: !hasSuspended || actionLoading || selectedItems.some((c: Campaign) => c.sourceFleetId || c.isFleetWide) },
                    { id: 'delete', text: 'Remove', disabled: !selectedItems.length || actionLoading || selectedItems.some((c: Campaign) => c.sourceFleetId || c.isFleetWide) },
                  ]}
                  disabled={!selectedItems.length}
                  onItemClick={({ detail }) => {
                    if (detail.id === 'suspend') updateStatus('SUSPEND');
                    else if (detail.id === 'resume') updateStatus('RESUME');
                    else if (detail.id === 'delete') deleteCampaigns();
                  }}
                >
                  Actions
                </ButtonDropdown>
                </>
                )}
                <Button iconName="refresh" ariaLabel="Refresh campaigns" onClick={load} />
              </SpaceBetween>
            }>
            Active Campaigns
          </Header>
        }
        items={displayRows}
        columnDefinitions={[
          {
            id: 'name', header: 'Campaign', width: 220,
            cell: (c) => <Button variant="link" onClick={() => viewDetail(c)}>{c.campaignName}</Button>
          },
          {
            id: 'type', header: 'Type', width: 130,
            cell: (c) => c.collectionScheme?.type === 'CONDITION_BASED' ? 'Condition' : 'Time-based'
          },
          {
            id: 'scheme', header: 'Collection Scheme', width: 250,
            cell: (c) => schemeLabel(c.collectionScheme, signalNames)
          },
          {
            id: 'status', header: 'Status', width: 140,
            cell: (c) => <StatusIndicator type={statusType(c.status)}>{c.status}</StatusIndicator>
          },
          {
            // Spec 2026-12-23-campaign-schedule (review c2 W2): an expired row doesn't count as an active campaign,
            // so the list says so next to the "no active campaign" alert.
            id: 'schedule', header: 'Schedule', width: 200,
            cell: (c) => {
              const sched = scheduleLabel(c);
              return (
                <div data-testid={`vehicle-schedule-${c.campaignId}`}>
                  <StatusIndicator type={scheduleStatusType(sched.state)}>{scheduleStateText(sched.state)}</StatusIndicator>
                  <Box variant="small" color="text-status-inactive">{sched.text}</Box>
                </div>
              );
            }
          },
          {
            id: 'source', header: 'Source', width: 100,
            cell: (c) => {
              if (c.isFleetWide) return <Badge color="green">Fleet-wide</Badge>;
              return c.sourceFleetId
                ? <Badge color="blue">Fleet</Badge>
                : <Badge color="grey">Direct</Badge>;
            }
          },
          {
            // D11: "Vehicle models" column – per campaign, the restrict/legacy label
            id: 'models', header: 'Vehicle models', width: 200,
            cell: (c) => vehicleModelsLabel(c)
          },
          {
            id: 'sync', header: 'Sync Health', width: 150,
            cell: (c) => {
              // D6: prefer carStatus data when available; fall back to row-level fields
              const cs = carStatus[c.campaignId];
              if (cs) {
                const { text, detail } = carStatusSyncLabel(cs);
                const type = carStatusIndicatorType(cs.syncStatus);
                return (
                  <StatusIndicator type={type}>
                    {text}
                    {detail && <> · {detail}</>}
                  </StatusIndicator>
                );
              }
              // Fall back to stage-1 row-level fields
              const label = campaignSyncLabel(
                {
                  syncStatus: c.syncStatus,
                  carSyncSince: c.carSyncSince,
                  carSyncId: c.carSyncId,
                  syncReason: c.syncReason,
                  lastCheckinAt: c.lastCheckinAt,
                },
                {
                  syncId: c.syncId,
                  syncIdSince: c.syncIdSince,
                  signalsToCollect: c.signalsToCollect,
                  undecodableSignals: c.undecodableSignals,
                },
                Date.now(),
              );
              return (
                <StatusIndicator type={label.type}>
                  {label.text}
                  {label.detail && <> · {label.detail}</>}
                </StatusIndicator>
              );
            }
          },
          {
            id: 'signals', header: 'Signals', width: 80,
            cell: (c) => c.signalsToCollect?.length || 0
          },
          {
            id: 'eventRef', header: 'Event Ref', width: 180,
            cell: (c) => c.eventRef || '—'
          }
        ]}
        empty={<Box textAlign="center" padding="l"><b>No campaigns assigned to this vehicle</b></Box>}
      />

      {/* Assign Campaign Modal */}
      <Modal visible={assignVisible} onDismiss={() => setAssignVisible(false)}
        header="Assign Campaign" size="medium"
        footer={
          <Box float="right">
            <SpaceBetween direction="horizontal" size="xs">
              <Button variant="link" onClick={() => setAssignVisible(false)}>Cancel</Button>
              <Button variant="primary" loading={actionLoading}
                disabled={!selectedTemplate} onClick={assignCampaign}>
                Assign
              </Button>
            </SpaceBetween>
          </Box>
        }>
        <SpaceBetween size="m">
          {assignError && <Alert type="error">{assignError}</Alert>}
          <FormField label="Campaign template" description="Select a campaign template to assign to this vehicle">
            <Select
              selectedOption={selectedTemplate}
              onChange={({ detail }) => setSelectedTemplate(detail.selectedOption)}
              options={templates
                .filter(t => !campaigns.some(c => c.campaignName === t.campaignName))
                .map(t => ({
                  label: t.campaignName,
                  value: t.campaignName,
                  description: `${t.collectionScheme?.type === 'CONDITION_BASED' ? 'Condition' : 'Time-based'} — ${schemeLabel(t.collectionScheme, signalNames)}`
                }))}
              placeholder="Choose a campaign template"
              filteringType="auto"
            />
          </FormField>
        </SpaceBetween>
      </Modal>

      {/* Campaign Detail Modal */}
      <Modal visible={detailVisible} onDismiss={() => setDetailVisible(false)}
        header={detailCampaign?.campaignName} size="large">
        {detailCampaign && (
          <SpaceBetween size="l">
            {(() => {
              const cs = detailCampaign.collectionScheme ?? {};
              const optLines = optionsText(cs as any, signalNames);
              const partLines = partitionsText(cs as any, signalNames);
              const baseItems: Array<{ label: string; value: React.ReactNode }> = [
                { label: 'Campaign ID', value: detailCampaign.campaignId },
                { label: 'Status', value: <StatusIndicator type={statusType(detailCampaign.status)}>{detailCampaign.status}</StatusIndicator> },
                { label: 'Decoder Manifest', value: detailCampaign.decoderManifestId || 'N/A' },
                { label: 'Type', value: detailCampaign.collectionScheme?.type || 'N/A' },
                { label: 'Collection Scheme', value: schemeLabel(detailCampaign.collectionScheme, signalNames) },
                { label: 'Event Reference', value: detailCampaign.eventRef || 'N/A' },
                { label: 'Trigger Mode', value: detailCampaign.collectionScheme?.triggerMode || 'N/A' },
                { label: 'Min Interval', value: detailCampaign.collectionScheme?.minimumIntervalMs != null ? `${detailCampaign.collectionScheme.minimumIntervalMs}ms` : 'N/A' },
                { label: 'Signals Count', value: String(detailCampaign.signalsToCollect?.length || 0) },
                {
                  label: 'Options',
                  value: optLines.length > 0
                    ? optLines.map((l, i) => <div key={i}>{l}</div>)
                    : 'Defaults',
                },
              ];
              if (partLines.length > 0) {
                baseItems.push({
                  label: 'Store and forward',
                  value: partLines.map((l, i) => <div key={i}>{l}</div>),
                });
              }
              return <KeyValuePairs columns={3} items={baseItems} />;
            })()}
            {schemeDetail?.signalsToCollect && (
              <Table
                header={<Header variant="h3" counter={`(${schemeDetail.signalsToCollect.length})`}>Signals</Header>}
                items={schemeDetail.signalsToCollect}
                columnDefinitions={[
                  { id: 'id', header: 'Signal ID', cell: (s: any) => s.signalId ?? s },
                  { id: 'name', header: 'Signal Name', cell: (s: any) => s.signalName || s.name || '—' },
                ]}
                empty={<Box textAlign="center">No signals</Box>}
              />
            )}
          </SpaceBetween>
        )}
      </Modal>

      {/* Create Campaign Wizard */}
      {createWizardVisible && (
        <Modal visible={true} onDismiss={() => setCreateWizardVisible(false)}
          header="Create Campaign" size="max">
          <CreateCampaignWizard
            visible={true}
            onDismiss={() => setCreateWizardVisible(false)}
            onCreated={() => { setCreateWizardVisible(false); load(); }}
            lockedVehicle={vehicleId}
          />
        </Modal>
      )}
    </>
  );
};

export default VehicleCampaignsTable;
