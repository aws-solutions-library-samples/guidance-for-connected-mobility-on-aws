import React, { useState, useEffect, useMemo } from 'react';
import { Table, Box, Header, Container, StatusIndicator, Badge, Tabs, Select, SpaceBetween, Link } from '@cloudscape-design/components';
import { useNavigate, useSearchParams } from 'react-router-dom';
import { getRuntimeConfig } from '../../config/api';
import { listModelManifests, type ModelManifestEntry } from '../../api/vehicleModelRegistry';

interface Event {
  event_id: string;
  category: string;
  severity: number;
  description: string;
  trigger_signal: string;
  threshold_operator: string;
  threshold_value: number;
  dtc_code?: string;
  /** Combustion-only rule: electric models can't emit it (Flink EventCatalogEvaluator isNoEngine). */
  requires_engine?: boolean;
}

const severityMap: Record<number, { type: 'info' | 'warning' | 'error'; label: string }> = {
  1: { type: 'info', label: 'Low' },
  2: { type: 'warning', label: 'Medium' },
  3: { type: 'error', label: 'High' },
  4: { type: 'error', label: 'Critical' },
};

type CatalogModel = ModelManifestEntry;

/**
 * Spec 2026-12-07-retire-cms-fleet-model D5: "Available in" is derived, not stored. Every ACTIVE model from
 * /model-manifests, except EV models for a rule with requires_engine (the same rule EventCatalogEvaluator applies
 * per car), so a model added through the API appears without a reseed.
 */
export function modelsForEvent(event: Pick<Event, 'requires_engine'>, models: CatalogModel[]): CatalogModel[] {
  return models.filter(m => m.status === 'ACTIVE' && !(event.requires_engine === true && m.powertrain === 'EV'));
}

const modelLabel = (m: CatalogModel) => m.displayName || m.modelManifestName;

/** Integer versions rank above lexical ones (backend `_model_version_key`). */
function versionKey(version: string | undefined): [number, number, string] {
  const v = String(version ?? '');
  return /^\s*[+-]?\d+\s*$/.test(v) ? [1, parseInt(v, 10), ''] : [0, 0, v];
}

function versionGreater(a: string | undefined, b: string | undefined): boolean {
  const ka = versionKey(a);
  const kb = versionKey(b);
  if (ka[0] !== kb[0]) return ka[0] > kb[0];
  if (ka[1] !== kb[1]) return ka[1] > kb[1];
  return ka[2] > kb[2];
}

/**
 * /model-manifests returns every version row. Keep the highest ACTIVE version per modelManifestName (the backend's
 * select_active_models rule); its powertrain and displayName are the ones that count. First-seen name order is kept.
 */
export function highestActivePerModel(rows: CatalogModel[]): CatalogModel[] {
  const best = new Map<string, CatalogModel>();
  for (const m of rows) {
    if (m.status !== 'ACTIVE' || !m.modelManifestName?.trim()) continue;
    const cur = best.get(m.modelManifestName);
    if (cur === undefined || versionGreater(m.modelManifestVersion, cur.modelManifestVersion)) {
      best.set(m.modelManifestName, m);
    }
  }
  return [...best.values()];
}

const EventCatalogViewer: React.FC = () => {
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const [events, setEvents] = useState<Event[]>([]);
  const [loading, setLoading] = useState(true);
  const [activeTab, setActiveTab] = useState('all');
  const [modelFilter, setModelFilter] = useState<string>(searchParams.get('model') ?? '');
  const [models, setModels] = useState<CatalogModel[]>([]);

  useEffect(() => {
    const api = getRuntimeConfig().apiEndpoint;
    fetch(`${api}api/v1/event-catalog`)
      .then(res => res.json())
      .then(data => { setEvents(data.events || []); setLoading(false); })
      .catch(() => setLoading(false));
    listModelManifests()
      .then(data => setModels(highestActivePerModel(data.modelManifests as CatalogModel[])))
      .catch(() => setModels([]));
  }, []);

  const inModel = (e: Event) => modelsForEvent(e, models).some(m => m.modelManifestName === modelFilter);

  const modelFilterOptions = useMemo(() => [
    { value: '', label: 'All models' },
    ...models.map(m => ({ value: m.modelManifestName, label: modelLabel(m) })),
  ], [models]);
  const filterModelLabel = modelFilterOptions.find(o => o.value === modelFilter)?.label ?? modelFilter;

  // Sync URL → state
  useEffect(() => { setModelFilter(searchParams.get('model') ?? ''); }, [searchParams]);

  const filtered = useMemo(() => {
    let rows = events;
    if (activeTab !== 'all') rows = rows.filter(e => e.category === activeTab);
    if (modelFilter) rows = rows.filter(e => modelsForEvent(e, models).some(m => m.modelManifestName === modelFilter));
    return rows;
  }, [events, activeTab, modelFilter, models]);

  const filterDescription = modelFilter
    ? `Filtered to events available in vehicle model ${filterModelLabel}.`
    : `${events.length} events across all vehicle models. Click an event row to see which models can emit it.`;

  const columns = [
    { id: 'event_id', header: 'Event ID', cell: (item: Event) => <code>{item.event_id}</code> },
    {
      id: 'category', header: 'Category',
      cell: (item: Event) => <Badge color={item.category === 'safety' ? 'red' : 'blue'}>{item.category}</Badge>,
    },
    {
      id: 'severity', header: 'Severity',
      cell: (item: Event) => {
        const s = severityMap[item.severity] || severityMap[1];
        return <StatusIndicator type={s.type}>{s.label}</StatusIndicator>;
      },
    },
    { id: 'description', header: 'Description', cell: (item: Event) => item.description },
    {
      id: 'trigger', header: 'Trigger',
      cell: (item: Event) => <code>{item.trigger_signal} {item.threshold_operator} {item.threshold_value}</code>,
    },
    { id: 'dtc', header: 'DTC Code', cell: (item: Event) => item.dtc_code || '-' },
    {
      id: 'availableIn', header: 'Available in',
      cell: (item: Event) => {
        const available = modelsForEvent(item, models);
        if (available.length === 0) {
          return <Box variant="small" color="text-body-secondary">—</Box>;
        }
        // One line per row (issue 2026-12-18-event-catalog-tall-rows): a wrapping SpaceBetween in this unsized
        // column stacked the badges one per line, so each row was ~7 lines tall. The table scrolls sideways instead.
        return (
          <span data-testid="event-available-in" style={{ whiteSpace: 'nowrap' }}>
            {available.map((m, i) => (
              <React.Fragment key={m.modelManifestName}>
                {i > 0 && ' '}
                <Link
                  onFollow={(e) => { e.preventDefault(); navigate(`/data-processing?tab=event-catalog&model=${encodeURIComponent(m.modelManifestName)}`); }}
                  href="#"
                >
                  <Badge color="blue">{modelLabel(m)}</Badge>
                </Link>
              </React.Fragment>
            ))}
          </span>
        );
      },
    },
  ];

  const headerActions = (
    <SpaceBetween direction="horizontal" size="xs" alignItems="center">
      {modelFilter && (
        <Link
          onFollow={(e) => { e.preventDefault(); navigate('/data-processing?tab=event-catalog'); }}
          href="#"
        >
          Clear model filter
        </Link>
      )}
      <Select
        selectedOption={modelFilterOptions.find(o => o.value === modelFilter) ?? modelFilterOptions[0]}
        onChange={({ detail }) => {
          const v = detail.selectedOption.value || '';
          setModelFilter(v);
          if (v) navigate(`/data-processing?tab=event-catalog&model=${encodeURIComponent(v)}`);
          else   navigate('/data-processing?tab=event-catalog');
        }}
        options={modelFilterOptions}
      />
    </SpaceBetween>
  );

  return (
    <Container header={
      <Header
        variant="h2"
        counter={`(${filtered.length})`}
        description={filterDescription}
        actions={headerActions}
      >
        Event Catalog
      </Header>
    }>
      <Tabs
        activeTabId={activeTab}
        onChange={({ detail }) => setActiveTab(detail.activeTabId)}
        tabs={[
          { id: 'all',         label: `All (${(modelFilter ? events.filter(inModel) : events).length})`, content: null },
          { id: 'safety',      label: `Safety (${(modelFilter ? events.filter(e => e.category === 'safety' && inModel(e)) : events.filter(e => e.category === 'safety')).length})`, content: null },
          { id: 'maintenance', label: `Maintenance (${(modelFilter ? events.filter(e => e.category === 'maintenance' && inModel(e)) : events.filter(e => e.category === 'maintenance')).length})`, content: null },
        ].map(tab => ({
          ...tab,
          content: (
            <Table
              loading={loading}
              columnDefinitions={columns}
              items={filtered}
              empty={<Box textAlign="center" color="inherit"><b>No events found</b></Box>}
              variant="borderless"
            />
          ),
        }))}
      />
    </Container>
  );
};

export default EventCatalogViewer;
