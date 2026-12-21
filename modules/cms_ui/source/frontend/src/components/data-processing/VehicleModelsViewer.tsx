// Vehicle Models — FleetWise Model Manifest viewer in Data Processing.
// Each card represents a vehicle model: a curated subset of the signal catalog
// that names which signals a given platform emits, paired with a decoder
// manifest version that decodes them.
//
// Backed by the cms-prod-model-manifest DynamoDB table via the
// /api/v1/model-manifests endpoint on cms-prod-data-processing-api.

import React, { useEffect, useState } from 'react';
import {
  Badge,
  Box,
  Cards,
  Header,
  Link,
  SpaceBetween,
  StatusIndicator,
  Spinner,
  Toggle,
} from '@cloudscape-design/components';
import { useNavigate } from 'react-router-dom';
import { getDataProcessingApiEndpoint } from '../../config/api';
import { authFetch } from '../../utils/authFetch';

interface ECUEntry {
  ecu: string;
  displayName: string;
  baselineVersion: string;
  signalCount: number;
}

interface ModelManifest {
  modelManifestName: string;
  modelManifestVersion: string;
  displayName?: string;
  modelLine?: string;
  platform?: string;
  status?: 'ACTIVE' | 'DRAFT' | 'DEPRECATED' | 'RETIRED' | string;
  productionPhase?: 'production' | 'validation' | string;
  description?: string;
  decoderManifestRef?: string;
  signalCatalogArn?: string;
  ecuConfigId?: string;
  ecus?: ECUEntry[];
  signalCount?: number;
  vehicleCount?: number;
  fleetIds?: string[];
  createTimestamp?: string;
  updateTimestamp?: string;
}

const API = () => getDataProcessingApiEndpoint().replace(/\/$/, '');

// No model is a default (spec 2026-12-07-retire-cms-fleet-model D2): ACTIVE first, then by display name
// (falling back to the manifest name).
export function sortModels<T extends Pick<ModelManifest, 'status' | 'displayName' | 'modelManifestName'>>(models: T[]): T[] {
  const label = (m: T) => m.displayName || m.modelManifestName || '';
  return models.slice().sort((a, b) => {
    const aActive = a.status === 'ACTIVE';
    const bActive = b.status === 'ACTIVE';
    if (aActive !== bActive) return aActive ? -1 : 1;
    return label(a).localeCompare(label(b));
  });
}

/** A RETIRED model no longer describes any vehicle (e.g. CMS-FLEET-MODEL, spec 2026-12-07-retire-cms-fleet-model). */
export function isRetired(m: Pick<ModelManifest, 'status'>): boolean {
  return (m.status ?? '').toUpperCase() === 'RETIRED';
}

const VehicleModelsViewer: React.FC = () => {
  const navigate = useNavigate();
  const [models, setModels] = useState<ModelManifest[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  // RETIRED models are hidden by default; their stored text describes a model no vehicle uses.
  const [showRetired, setShowRetired] = useState(false);

  useEffect(() => {
    let cancelled = false;
    async function load() {
      try {
        const res = await authFetch(`${API()}/model-manifests`);
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json();
        if (cancelled) return;
        setModels(sortModels(data.modelManifests ?? []));
      } catch (e: any) {
        if (!cancelled) setError(e.message ?? 'Error loading vehicle models');
      }
    }
    load();
    return () => { cancelled = true; };
  }, []);

  if (models === null && !error) {
    return <Box padding="l"><Spinner /> Loading vehicle models…</Box>;
  }
  if (error) {
    return (
      <Box padding="l">
        <StatusIndicator type="error">Couldn't load vehicle models: {error}</StatusIndicator>
      </Box>
    );
  }

  const goSignals = (modelName: string, ecu?: string) => {
    const ecuParam = ecu ? `&ecu=${ecu}` : '';
    navigate(`/data-processing?tab=signal-catalog&model=${modelName}${ecuParam}`);
  };

  const goEvents = (modelName: string) => {
    navigate(`/data-processing?tab=event-catalog&model=${modelName}`);
  };

  const all = models ?? [];
  const retiredCount = all.filter(isRetired).length;
  const shown = showRetired ? all : all.filter(m => !isRetired(m));

  return (
    <Cards
      header={
        <Header
          variant="h2"
          counter={`(${shown.length})`}
          description="A vehicle model defines which signals a given vehicle platform emits, paired with a decoder manifest that translates CAN/Ethernet frames into those signals. Vehicles in the fleet reference one of these models. Click an ECU badge to see the signals that ECU produces for this model."
          actions={
            retiredCount > 0 ? (
              <Toggle
                checked={showRetired}
                onChange={({ detail }) => setShowRetired(detail.checked)}
                data-testid="vehicle-models-show-retired"
              >
                Show retired models ({retiredCount})
              </Toggle>
            ) : undefined
          }
        >
          Vehicle Models
        </Header>
      }
      items={shown}
      empty={
        <Box textAlign="center" padding="l" data-testid="vehicle-models-empty">
          {retiredCount > 0 && !showRetired
            ? 'Every vehicle model is retired. Turn on "Show retired models" to see them.'
            : 'No vehicle models.'}
        </Box>
      }
      cardsPerRow={[{ cards: 1 }, { minWidth: 1100, cards: 2 }]}
      cardDefinition={{
        header: (m: ModelManifest) => (
          <SpaceBetween direction="horizontal" size="xs" alignItems="center">
            <span style={{ fontFamily: 'monospace', fontSize: 16, fontWeight: 700 }}>
              {m.modelManifestName}
            </span>
            <Badge color={m.status === 'ACTIVE' ? 'green' : m.status === 'DRAFT' ? 'blue' : 'grey'}>
              {m.status ?? '—'}
            </Badge>
            <Badge color={m.productionPhase === 'production' ? 'red' : 'green'}>
              {m.productionPhase === 'production' ? 'Production' : 'Validation'}
            </Badge>
          </SpaceBetween>
        ),
        sections: [
          {
            id: 'summary',
            content: (m: ModelManifest) => (
              <SpaceBetween size="s">
                <Box>
                  <Box variant="h3">{m.displayName ?? m.modelManifestName}</Box>
                  <Box variant="small" color="text-body-secondary">
                    {m.modelLine ?? '—'} · {m.platform ?? '—'} · v{m.modelManifestVersion} · paired with{' '}
                    <span style={{ fontFamily: 'monospace' }}>{m.decoderManifestRef ?? '—'}</span>
                  </Box>
                </Box>
                <Box variant="p">{m.description ?? '—'}</Box>
              </SpaceBetween>
            ),
          },
          {
            id: 'scope',
            content: (m: ModelManifest) => (
              <div style={{ display: 'grid', gridTemplateColumns: 'repeat(3, 1fr)', gap: '12px' }}>
                <ScopeStat label="Signals in model" value={String(m.signalCount ?? 0)} />
                <ScopeStat label="Domain controllers" value={String(m.ecus?.length ?? 0)} />
                <ScopeStat
                  label="Vehicles"
                  value={String(m.vehicleCount ?? 0)}
                  sub={(m.fleetIds ?? []).length > 0 ? `across ${(m.fleetIds ?? []).length} fleet${(m.fleetIds ?? []).length === 1 ? '' : 's'}` : undefined}
                />
              </div>
            ),
          },
          {
            id: 'ecus',
            header: 'Domain controllers — click to filter signal catalog',
            content: (m: ModelManifest) => (
              <SpaceBetween size="xxs">
                {(m.ecus ?? []).map((entry) => (
                  <div
                    key={entry.ecu}
                    onClick={() => goSignals(m.modelManifestName, entry.ecu)}
                    style={{
                      cursor: 'pointer',
                      padding: '6px 8px',
                      borderRadius: 4,
                      transition: 'background 0.1s',
                    }}
                    onMouseEnter={(e) => { (e.currentTarget as HTMLDivElement).style.background = '#f4f6fa'; }}
                    onMouseLeave={(e) => { (e.currentTarget as HTMLDivElement).style.background = 'transparent'; }}
                  >
                    <SpaceBetween direction="horizontal" size="xs" alignItems="center">
                      <Badge color="blue">{entry.ecu}</Badge>
                      <Box variant="small" fontWeight="bold">{entry.displayName}</Box>
                      {/* Provenance marker: this version is DECLARED on the model record
                          (deployment/scripts/seed_model_manifests.py, or a model edit
                          through the data-processing API), not read from the cars or an
                          OTA record. Labelled so it doesn't read as the firmware running
                          in the fleet. If an OTA read path ever fills this field, change
                          the label with it.
                          issues/2026-09-03-baseline-version-drift-ui-mock-backed/ */}
                      <Box variant="small" color="text-body-secondary">
                        <span
                          data-testid="model-ecu-baseline-version"
                          title="Declared on the model record, not read from the vehicles or an OTA record"
                        >
                          declared baseline v{entry.baselineVersion}
                        </span>
                      </Box>
                      <Box variant="small" color="text-body-secondary">
                        · {entry.signalCount} signals →
                      </Box>
                    </SpaceBetween>
                  </div>
                ))}
              </SpaceBetween>
            ),
          },
          {
            id: 'actions',
            content: (m: ModelManifest) => (
              <SpaceBetween direction="horizontal" size="m" alignItems="center">
                <Link
                  onFollow={(e) => { e.preventDefault(); goSignals(m.modelManifestName); }}
                  href="#"
                >
                  View all {m.signalCount ?? 0} signals →
                </Link>
                <Link
                  onFollow={(e) => { e.preventDefault(); goEvents(m.modelManifestName); }}
                  href="#"
                >
                  View applicable events →
                </Link>
                <Box variant="small" color="text-body-secondary">
                  {m.updateTimestamp ? `Updated ${new Date(m.updateTimestamp).toLocaleDateString()}` : ''}
                </Box>
                {isRetired(m) ? (
                  // The "no vehicle" claim is shown only when the API's count says so.
                  <StatusIndicator type="stopped">
                    {m.vehicleCount === 0 ? 'Retired: not used by any vehicle' : 'Retired'}
                  </StatusIndicator>
                ) : (
                  <StatusIndicator type={m.status === 'ACTIVE' ? 'success' : 'in-progress'}>
                    {m.status === 'ACTIVE' ? 'Deployed to fleet' : 'Engineering / draft'}
                  </StatusIndicator>
                )}
              </SpaceBetween>
            ),
          },
        ],
      }}
    />
  );
};

// Inline KPI stat for the Scope section.
function ScopeStat({ label, value, sub }: { label: string; value: string; sub?: string }) {
  return (
    <div>
      <Box variant="awsui-key-label">{label}</Box>
      <Box fontSize="display-l" fontWeight="bold">{value}</Box>
      {sub && <Box variant="small" color="text-body-secondary">{sub}</Box>}
    </div>
  );
}

export default VehicleModelsViewer;
