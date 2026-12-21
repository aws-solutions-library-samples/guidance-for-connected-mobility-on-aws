// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { getApiEndpoint } from '../../../../utils/api-config';
import {
  fleetHeaderStatusIndicator,
  fleetPickerVehicleStatusIndicator,
} from '../../../../utils/statusRender';
import { useAuth } from '../../../../auth/useAuth';
import {
  TableEmptyState,
  TableNoMatchState,
} from "@/components/commons/common-components";
import {
  baseTableAriaLabels,
  createTableSortLabelFn,
  getHeaderCounterText,
  getTextFilterCounterText,
} from "@/i18n-strings";
import {
  Box,
  Button,
  Container,
  Header,
  KeyValuePairs,
  SpaceBetween,
  Spinner,
  StatusIndicator,
  Table,
  Pagination,
  TextFilter,
  CollectionPreferences,
  Link,
  Modal,
  Select,
  FormField,
  Alert,
} from "@cloudscape-design/components";
import {
  addVehiclesToFleet,
  loadAssociateCandidates,
  pageReload,
  removeVehiclesFromFleet,
  type AddResult,
  type AssociateCandidate,
  type CandidatesState,
} from "../associateVehicles";
import { CSSProperties, ReactNode, useEffect, useState, useContext, useRef, useMemo } from "react";
import { getDataProcessingApiEndpoint } from "../../../../config/api";
import { authFetch } from "../../../../utils/authFetch";
import { Badge } from "@cloudscape-design/components";
import {
  getAssignedProductIdsForFleet,
  unassignDataProductFromFleet,
  getDataProductById,
} from "../../../data-products/mockData";
import { useDataProductFleets } from "../../../data-products/useDataProductFleets";

// Simple cache to prevent duplicate API calls
const apiCache = new Map<string, { data: any; timestamp: number; loading: boolean }>();
const CACHE_DURATION = 30000; // 30 seconds

const getCacheKey = (endpoint: string, params?: any) => {
  return `${endpoint}${params ? JSON.stringify(params) : ''}`;
};

const isCacheValid = (cacheEntry: any) => {
  return cacheEntry && (Date.now() - cacheEntry.timestamp) < CACHE_DURATION;
};

const clearFleetCache = (fleetId: string) => {
  apiCache.delete(getCacheKey('fleet', fleetId));
  apiCache.delete(getCacheKey('campaigns', fleetId));
  apiCache.delete(getCacheKey('vehicles', fleetId));
  console.log('🗑️ Cleared cache for fleet:', fleetId);
};
import { ApiContext } from "@/api/provider";
import { FleetItem, CampaignItem, CampaignStatus, VehicleItem, VehicleStatus, calculateVehicleStatus, getVehicleStatusIndicator } from "@/types/fleet-types";
import { getRuntimeConfig } from "../../../../config/api";
import { useCollection } from "@cloudscape-design/collection-hooks";
import { useNavigate } from "react-router-dom";
import { UI_ROUTES } from "@/utils/constants";
import { FleetManagementContext } from "../FleetManagementContext";
import { useUserRole } from "@/auth/useUserRole";
import { canMutateEnrollment } from "@/components/vehicles/vehicle-detail/vehicleWriteGate";
import { formatMiles, toNumber } from '../../../../utils/units';

export function FleetDetailsPage({
  fleetId: propFleetId,
  onDeleteInit,
}: any) {
  // Get fleetId from props or URL hash as fallback
  const urlFleetId = window.location.hash.substring(1);
  const fleetId = propFleetId || urlFleetId;
  const { getAuthHeaders } = useAuth();
  const { breadcrumbs } = useContext(FleetManagementContext);
  
  console.log('FleetDetailsPage - propFleetId:', propFleetId);
  console.log('FleetDetailsPage - urlFleetId:', urlFleetId);
  console.log('FleetDetailsPage - final fleetId:', fleetId);

  const [fleet, setFleet] = useState<FleetItem>();
  const [fleetCampaigns, setFleetCampaigns] = useState<CampaignItem[]>([]);
  const [campaignsLoading, setCampaignsLoading] = useState<boolean>(true);
  const [isLoadingFleet, setIsLoadingFleet] = useState<boolean>(false);
  const [vehiclesLoading, setVehiclesLoading] = useState<boolean>(false);

  const api = useContext(ApiContext);

  // Early return if fleetId is not provided
  console.log('FleetDetailsPage - Validation check:', {
    fleetId,
    'fleetId type': typeof fleetId,
    'fleetId length': fleetId?.length,
    'is falsy': !fleetId,
    'is undefined string': fleetId === 'undefined',
    'is empty after trim': fleetId?.trim() === ''
  });

  if (!fleetId || fleetId === 'undefined' || fleetId.trim() === '') {
    console.warn('FleetDetailsPage: No valid fleetId provided. PropFleetId:', propFleetId, 'UrlFleetId:', urlFleetId);
    return (
      <Container>
        <Header variant="h2">Fleet Details</Header>
        <Box>
          <StatusIndicator type="error">
            No fleet selected. Please select a fleet from the fleet management page.
          </StatusIndicator>
        </Box>
      </Container>
    );
  }

  console.log('✅ FleetDetailsPage - Validation passed, proceeding with fleet ID:', fleetId);

  const fetchFleet = async (fleetId: string) => {
    console.log('🔥 UPDATED: fetchFleet called with fleetId:', fleetId);
    
    if (!fleetId || fleetId === 'undefined') {
      console.warn('Cannot fetch fleet: fleetId is undefined');
      return;
    }
    
    const cacheKey = getCacheKey('fleet', fleetId);
    const cached = apiCache.get(cacheKey);
    
    // Return cached data if valid
    if (isCacheValid(cached) && cached.data) {
      console.log('✅ Using cached fleet data:', cached.data);
      setFleet(cached.data);
      return;
    }
    
    // Skip if already loading
    if (cached?.loading) {
      console.log('⏳ Fleet already being loaded, waiting...');
      // Set up a retry mechanism for waiting calls
      setTimeout(() => {
        const updatedCache = apiCache.get(cacheKey);
        if (updatedCache?.data && !updatedCache.loading) {
          console.log('✅ Using fleet data from completed request:', updatedCache.data);
          setFleet(updatedCache.data);
        }
      }, 1000);
      return;
    }
    
    // Mark as loading in cache
    apiCache.set(cacheKey, { data: null, timestamp: Date.now(), loading: true });
    setIsLoadingFleet(true);
    
    try {
      console.log('📡 Making API call to fetch fleet...');
      
      // Use direct API call instead of GetFleetCommand
      const apiEndpoint = getRuntimeConfig().apiEndpoint;
      const response = await fetch(`${apiEndpoint}api/v1/fleets/${fleetId}`);
      const apiResponse = await response.json();
      const fleetData = apiResponse.fleet; // Extract fleet from response
      
      console.log('🔧 Fleet API response:', fleetData);
      
      // Check if fleetData exists
      if (!fleetData) {
        throw new Error(`Fleet data not found for fleetId: ${fleetId}`);
      }
      
      // The API response should already have the correct structure
      const mappedFleetData = {
        // Preserve all raw API fields first (for future extensibility). Explicit fields below override.
        ...fleetData,
        id: fleetData.fleetId || fleetId,
        fleetId: fleetData.fleetId || fleetId,
        name: fleetData.name,
        description: fleetData.description,
        status: fleetData.status,
        vehicleCount: fleetData.vehicleCount || 0,
        connectedVehicles: fleetData.connectedVehicles || 0,
        numTotalVehicles: fleetData.vehicleCount || 0,
        numConnectedVehicles: fleetData.connectedVehicles || 0,
        numActiveVehicles: fleetData.activeVehicles || 0,
        numTotalCampaigns: fleetCampaigns.length,
        numActiveCampaigns: fleetCampaigns.filter((c: any) => c.status === CampaignStatus.RUNNING || c.status === 'RUNNING').length,
        createdTime: fleetData.createdAt || '2024-01-15T10:00:00Z',
        lastModifiedTime: fleetData.updatedAt || new Date().toISOString(),
        // Preserve fleetType as-is (the spread already does this).
        vehicleType: fleetData.fleetType,
        autoCreated: fleetData.autoCreated,
        telemetryFleetId: fleetData.telemetryFleetId,
        tags: fleetData.tags || {},
        configuration: fleetData.configuration || {}
      };
      
      console.log('🔧 Mapped fleet data:', mappedFleetData);
      
      // Cache the result
      apiCache.set(cacheKey, { 
        data: mappedFleetData, 
        timestamp: Date.now(), 
        loading: false 
      });
      
      // Cache fleet name in localStorage for breadcrumbs
      if (mappedFleetData.name) {
        localStorage.setItem(`fleet_name_${fleetId}`, mappedFleetData.name);
      }
      
      setFleet(mappedFleetData);
      console.log('✅ Fleet state updated and cached via GetFleetCommand for fleet', fleetId);
    } catch (error) {
      console.error('❌ Error fetching fleet via GetFleetCommand:', error);
      // Remove loading flag from cache on error
      apiCache.delete(cacheKey);
      setFleet(null);
    } finally {
      setIsLoadingFleet(false);
    }
  };

  useEffect(() => {
    console.log('🔄 Fleet loading useEffect triggered with fleetId:', fleetId);
    console.log('🔄 Current fleet state:', fleet);
    console.log('🔄 Is loading fleet:', isLoadingFleet);
    
    if (fleetId && fleetId !== 'undefined') {
      console.log('✅ FleetId is valid, starting fleet fetch...');
      async function getFleet() {
        console.log('🚀 About to call fetchFleet...');
        await fetchFleet(fleetId);
        console.log('✅ fetchFleet completed');
      }
      getFleet();
    } else {
      console.warn('❌ FleetDetailsPage: fleetId is undefined or invalid:', fleetId);
    }
  }, [fleetId]); // Only depend on fleetId

  // Set breadcrumbs when fleet data is available
  useEffect(() => {
    if (fleet?.name) {
      breadcrumbs.setBreadcrumbItems([
        { text: 'Home', href: '/' },
        { text: 'Fleets', href: '/fleets' },
        { text: 'Fleet Detail', href: `#${fleetId}` }
      ]);
    }
  }, [fleet, fleetId, breadcrumbs]);

  const fetchFleetCampaigns = async (fleetId: string) => {
    // Fleet campaigns are now fetched directly by FleetCampaignsTable component
    setCampaignsLoading(false);
  };

  useEffect(() => {
    if (fleetId && fleetId !== 'undefined') {
      async function getCampaigns() {
        await fetchFleetCampaigns(fleetId);
      }
      getCampaigns();
    } else {
      console.warn('Cannot load campaigns: fleetId is undefined');
      setFleetCampaigns([]);
      setCampaignsLoading(false);
    }
  }, [fleetId]);

  const navigate = useNavigate();
  // main_api lets only platform admins update fleets, so only they get Edit.
  const { isAdmin } = useUserRole();

  return (
    // One outer Container, the page's first block, so it overlaps the header band like the
    // other screens. The fleet-name header sits directly in it; every section below has its
    // own box: the Fleet Overview Container with one card per KPI, the Details Container, the
    // container-variant Campaigns and Vehicles tables, and the Data products Container. Same
    // shape as the CMS vehicle page and the CS vehicle record (user, 2026-10-29 re-check of
    // FG8.3: "there are no kpi containers, no overview container, no campaign container";
    // issue 2026-10-29-fleet-detail-container-recheck).
    <Container>
      <SpaceBetween size="l">
        {/* h2: the shell's page header is the h1 ("Fleet Details"), so the fleet's name shows once. It
            carries the page's only Edit; the shell header's Edit Fleet, Associate Vehicles and Delete
            Fleet had no handlers (issue 2026-10-02-fleet-details-edit-does-nothing). */}
        <Header
          variant="h2"
          description={`Detailed information for ${fleet?.name || 'Fleet'}`}
          actions={
            // No Delete here: the /fleets/management/:fleetId route passes no delete flow, so it did
            // nothing; delete a fleet from the Fleets list.
            isAdmin ? (
              <Button iconName="edit" onClick={() => navigate(`${UI_ROUTES.FLEET_EDIT}#${fleetId}`)}>Edit</Button>
            ) : undefined
          }
        >
          {fleet?.name || 'Fleet Details'}
        </Header>
      
        {/* Fleet Summary: one card per KPI, styled like the vehicle page's KPI cards (OverviewTab). */}
        <Container header={<Header variant="h2">Fleet Overview</Header>}>
          {isLoadingFleet ? (
            <Box textAlign="center" padding="xl">
              <Spinner size="large" />
            </Box>
          ) : fleet ? (
            <div style={KPI_GRID}>
              <Container>
                <SpaceBetween size="xxs">
                  <span style={KPI_LABEL}>Total Vehicles</span>
                  <span style={KPI_VALUE}>{fleet.numTotalVehicles || 0}</span>
                </SpaceBetween>
              </Container>
              <Container>
                <SpaceBetween size="xxs">
                  <span style={KPI_LABEL}>Connected Vehicles</span>
                  <span style={{ ...KPI_VALUE, color: '#037f0c' }}>{fleet.numConnectedVehicles || 0}</span>
                </SpaceBetween>
              </Container>
              <Container>
                <SpaceBetween size="xxs">
                  <span style={KPI_LABEL}>Active Campaigns</span>
                  <span style={KPI_VALUE}>{fleetCampaigns.filter((c: any) => c.status === "RUNNING" || c.status === CampaignStatus.RUNNING).length}</span>
                </SpaceBetween>
              </Container>
              <Container>
                <SpaceBetween size="xxs">
                  <span style={KPI_LABEL}>Fleet Status</span>
                  <span style={{ ...KPI_VALUE, fontSize: '18px' }}>
                    <StatusIndicator type={fleetHeaderStatusIndicator(fleet.status).type}>
                      {fleetHeaderStatusIndicator(fleet.status).label}
                    </StatusIndicator>
                  </span>
                </SpaceBetween>
              </Container>
            </div>
          ) : (
            <Box textAlign="center" padding="xl" color="text-body-secondary">
              <Box variant="strong" color="inherit">No fleet data available</Box>
            </Box>
          )}
        </Container>
      
        {/* Shown while loading and once loaded; no empty box when the fleet didn't load. */}
        {(isLoadingFleet || fleet) && (
          <Container header={<Header variant="h2">Details</Header>}>
            <FleetDetails fleet={fleet ? {
              ...fleet,
              numTotalCampaigns: fleetCampaigns.length,
              numActiveCampaigns: fleetCampaigns.filter((c: any) => c.status === CampaignStatus.RUNNING || c.status === 'RUNNING').length,
            } : fleet} isLoadingFleet={isLoadingFleet} />
          </Container>
        )}
        <FleetCampaignsTable
          fleetId={fleetId}
          fleetCampaigns={fleetCampaigns}
          setFleetCampaigns={setFleetCampaigns}
          campaignsLoading={campaignsLoading}
        />
        {/* Data products assigned to this fleet — completes the three-way
            visibility (catalog detail shows fleets → subscription detail
            shows fleets → fleet detail shows data products). Assignments
            come from the same session overlay used by the data-products
            pages, so what shows here matches what's shown there. */}
        <FleetDataProductsSection fleetId={fleetId ?? ''} />
        <FleetVehiclesTable 
          fleetId={fleetId} 
          vehiclesLoading={vehiclesLoading}
          setVehiclesLoading={setVehiclesLoading}
        />
      </SpaceBetween>
    </Container>
  );
}

// KPI card styles: the same as the vehicle page's KPI cards (vehicle-detail/tabs/OverviewTab.tsx).
const KPI_GRID: CSSProperties = { display: 'grid', gridTemplateColumns: 'repeat(4, 1fr)', gap: '12px' };
const KPI_LABEL: CSSProperties = {
  fontSize: '11px', fontWeight: 700, textTransform: 'uppercase', color: '#656871', letterSpacing: '0.5px',
};
const KPI_VALUE: CSSProperties = { fontSize: '24px', fontWeight: 700, display: 'block', lineHeight: 1.2 };

export function FleetDetails({
  fleet,
  isLoadingFleet,
}: {
  fleet: FleetItem | undefined;
  isLoadingFleet?: boolean;
}): ReactNode {

  if (isLoadingFleet) {
    return <Spinner size="large" />;
  }

  if (!fleet) {
    console.warn('❌ FleetDetails: No fleet data, returning empty');
    return null;
  }
  
  console.log('✅ FleetDetails: Rendering fleet details for:', fleet.name);
  console.log('🔍 FleetDetails field values:', {
    'fleet.id': fleet.id,
    'fleet.id type': typeof fleet.id,
    'fleet.id === undefined': fleet.id === undefined,
    'fleet.id === null': fleet.id === null,
    'fleet.name': fleet.name,
    'fleet.numTotalVehicles': fleet.numTotalVehicles,
    'fleet.numConnectedVehicles': fleet.numConnectedVehicles,
    'fleet.numTotalCampaigns': fleet.numTotalCampaigns,
    'fleet.numActiveCampaigns': fleet.numActiveCampaigns,
    'fleet.createdTime': fleet.createdTime,
    'fleet.lastModifiedTime': fleet.lastModifiedTime
  });
  
  return (
    <KeyValuePairs
      columns={4}
      items={[
        {
          type: "group",
          items: [
            {
              label: "Fleet Name",
              value: fleet.name || "Logistics Fleet Atlanta",
            },
            {
              label: "Fleet ID",
              value: fleet.id,
            },
          ],
        },
        {
          type: "group",
          items: [
            {
              label: "Total Vehicles",
              value: fleet.numTotalVehicles,
            },
            {
              label: "Connected Vehicles",
              value: fleet.numConnectedVehicles,
            },
          ],
        },
        {
          type: "group",
          items: [
            {
              label: "Total Campaigns",
              value: fleet.numTotalCampaigns,
            },
            {
              label: "Active Campaigns",
              value: fleet.numActiveCampaigns,
            },
          ],
        },
        {
          type: "group",
          items: [
            {
              label: "Fleet Type",
              value: fleet.vehicleType || "Mixed",
            },
            {
              label: "Region",
              value: (fleet as any).operationalCity || "Multi-region",
            },
          ],
        },
      ]}
    />
  );
}

const CAMPAIGN_COLUMN_DEFINITIONS = [
  {
    id: "name",
    header: "Name",
    cell: (item: FleetItem) => item.name,
    isRowHeader: true,
  },
  {
    id: "status",
    header: "Status",
    cell: (item: CampaignItem) => {
      const getStatusIndicator = (status: CampaignStatus | undefined) => {
        if (status === CampaignStatus.RUNNING) {
          return (
            <StatusIndicator type="success">
              {CampaignStatus.RUNNING}
            </StatusIndicator>
          );
        } else if (status === CampaignStatus.SUSPENDED) {
          return (
            <StatusIndicator type="stopped">
              {CampaignStatus.SUSPENDED}
            </StatusIndicator>
          );
        } else if (status === CampaignStatus.CREATING) {
          return (
            <StatusIndicator type="in-progress">
              {CampaignStatus.CREATING}
            </StatusIndicator>
          );
        } else if (status === CampaignStatus.WAITING_FOR_APPROVAL) {
          return (
            <StatusIndicator type="in-progress">
              {CampaignStatus.WAITING_FOR_APPROVAL}
            </StatusIndicator>
          );
        }
      };

      return getStatusIndicator(item.status);
    },
    minWidth: 200,
  },
];

export const VEHICLE_COLUMN_DEFINITIONS = (navigate: (path: string) => void) => [
  {
    id: "vehicleVin",
    sortingField: "vin",
    header: "VIN",
    cell: (item: VehicleItem) => (
      <Link onFollow={(e) => { e.preventDefault(); navigate(`${UI_ROUTES.VEHICLE_MANAGEMENT}/${item.id || item.vehicleId}`); }}>
        {item.vin || item.name}
      </Link>
    ),
    isRowHeader: true,
  },
  {
    id: "status",
    sortingField: "status",
    header: "Status",
    sortingComparator: (a: VehicleItem, b: VehicleItem) => {
      const statusOrder = { 'maintenance': 1, 'connected': 2, 'active': 3, 'inactive': 4 };
      return (statusOrder[a.status as keyof typeof statusOrder] || 5) - (statusOrder[b.status as keyof typeof statusOrder] || 5);
    },
    cell: (item: VehicleItem) => {
      const statusIndicator = getVehicleStatusIndicator(item);
      return <StatusIndicator type={statusIndicator.type}>{statusIndicator.label}</StatusIndicator>;
    },
  },
  {
    id: "make",
    sortingField: "make",
    header: "Make",
    cell: (item: VehicleItem) => item.attributes?.make,
    isRowHeader: true,
  },
  {
    id: "model",
    sortingField: "model",
    header: "Model",
    cell: (item: VehicleItem) => item.attributes?.model,
    isRowHeader: true,
  },
  {
    id: "year",
    sortingField: "year",
    header: "Year",
    cell: (item: VehicleItem) => item.attributes?.year,
    isRowHeader: true,
  },
  {
    id: "licensePlate",
    sortingField: "licensePlate",
    header: "License Plate",
    cell: (item: VehicleItem) => item.attributes?.licensePlate,
    isRowHeader: true,
  },
  {
    id: "odometer",
    sortingField: "odometer",
    header: "Odometer",
    cell: (item: VehicleItem) => item.odometer ? formatMiles(toNumber(item.odometer)) : '-',
    isRowHeader: true,
  },
];

const campaignsSelectionLabels = {
  ...baseTableAriaLabels,
  itemSelectionLabel: (_data: any, row: any) => `select ${row.name}`,
  selectionGroupLabel: "Campaigns selection",
};

const vehicleSelectionLabels = {
  ...baseTableAriaLabels,
  itemSelectionLabel: (_data: any, row: any) => `select ${row.name}`,
  selectionGroupLabel: "Vehicles selection",
};

export function FleetCampaignsTable({
  fleetId,
  fleetCampaigns,
  setFleetCampaigns,
  campaignsLoading,
}: {
  fleetId: string;
  fleetCampaigns: CampaignItem[];
  setFleetCampaigns: any;
  campaignsLoading: boolean;
}) {
  const [selectedItems, setSelectedItems] = useState<any>([]);
  const [assignVisible, setAssignVisible] = useState(false);
  const [templates, setTemplates] = useState<any[]>([]);
  const [selectedTemplate, setSelectedTemplate] = useState<any>(null);
  const [actionLoading, setActionLoading] = useState(false);
  const enableStopCampaignButton =
    selectedItems.length > 0 && selectedItems[0].status === "RUNNING";
  const enableStartCampaignButton =
    selectedItems.length > 0 && selectedItems[0].status !== "RUNNING";
  const atLeastOneSelected = selectedItems.length > 0;

  const apiEndpoint = getRuntimeConfig().apiEndpoint.replace(/\/$/, '');

  const loadCampaigns = async () => {
    try {
      const res = await fetch(`${apiEndpoint}/api/v1/fleet-campaigns?fleetId=${fleetId}`);
      if (res.ok) {
        const data = await res.json();
        setFleetCampaigns((data.campaigns || []).map((c: any) => ({
          id: c.campaignId,
          name: c.campaignName,
          status: c.status === 'RUNNING' ? CampaignStatus.RUNNING : c.status === 'SUSPENDED' ? CampaignStatus.SUSPENDED : CampaignStatus.STOPPED,
          targetType: 'FLEET',
          targetId: fleetId,
          createdAt: c.createdAt,
          campaignId: c.campaignId,
        })));
      }
    } catch (e) { console.error('Failed to load fleet campaigns:', e); }
  };

  const loadTemplates = async () => {
    try {
      const dpApi = getDataProcessingApiEndpoint();
      if (!dpApi) return;
      const res = await authFetch(`${dpApi}campaigns`);
      if (res.ok) {
        const data = await res.json();
        setTemplates((data.campaigns || []).filter((c: any) => c.targetArn === 'template'));
      }
    } catch { /* ignore */ }
  };

  useEffect(() => { loadCampaigns(); loadTemplates(); }, [fleetId]); // eslint-disable-line

  const assignCampaign = async () => {
    if (!selectedTemplate) return;
    setActionLoading(true);
    try {
      await fetch(`${apiEndpoint}/api/v1/fleet-campaigns/assign`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ fleetId, campaignName: selectedTemplate.value })
      });
      setAssignVisible(false);
      setSelectedTemplate(null);
      await loadCampaigns();
    } catch (e) { console.error(e); }
    setActionLoading(false);
  };

  const updateStatus = async (status: string) => {
    if (!selectedItems[0]) return;
    setActionLoading(true);
    try {
      await fetch(`${apiEndpoint}/api/v1/fleet-campaigns/status`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ campaignId: selectedItems[0].campaignId || selectedItems[0].id, status })
      });
      setSelectedItems([]);
      await loadCampaigns();
    } catch (e) { console.error(e); }
    setActionLoading(false);
  };

  return (
    <>
      <Table
        // Container variant (the default): this section's own box on the fleet detail page.
        enableKeyboardNavigation={true}
        columnDefinitions={CAMPAIGN_COLUMN_DEFINITIONS}
        loading={campaignsLoading}
        loadingText="Loading campaigns"
        items={fleetCampaigns}
        ariaLabels={campaignsSelectionLabels}
        selectionType="single"
        selectedItems={selectedItems}
        onSelectionChange={(event) => setSelectedItems(event.detail.selectedItems)}
        empty={<Box textAlign="center" color="inherit" padding="l">No campaigns assigned to this fleet</Box>}
        header={
          <Header
            counter={!campaignsLoading && fleetCampaigns ? getHeaderCounterText(fleetCampaigns, selectedItems) : undefined}
            actions={
              <SpaceBetween direction="horizontal" size="xs">
                <Button disabled={!enableStopCampaignButton} loading={actionLoading} onClick={() => updateStatus('SUSPENDED')}>Suspend</Button>
                <Button disabled={!enableStartCampaignButton} loading={actionLoading} onClick={() => updateStatus('RUNNING')}>Resume</Button>
                <Button variant="primary" onClick={() => setAssignVisible(true)}>Assign Campaign</Button>
              </SpaceBetween>
            }
          >
            Fleet Campaigns
          </Header>
        }
      />
      {assignVisible && (
        <Modal visible onDismiss={() => setAssignVisible(false)} size="medium"
          header="Assign Campaign to Fleet"
          footer={<Box float="right"><SpaceBetween direction="horizontal" size="xs">
            <Button onClick={() => setAssignVisible(false)}>Cancel</Button>
            <Button variant="primary" loading={actionLoading} disabled={!selectedTemplate} onClick={assignCampaign}>Assign to All Fleet Vehicles</Button>
          </SpaceBetween></Box>}>
          <SpaceBetween size="m">
            <Box>Select a campaign template to assign to all vehicles in this fleet. Fleet-assigned campaigns cannot be modified at the vehicle level.</Box>
            <FormField label="Campaign Template">
              <Select
                selectedOption={selectedTemplate}
                onChange={({ detail }) => setSelectedTemplate(detail.selectedOption)}
                options={templates.map((t: any) => ({ label: t.campaignName, value: t.campaignName, description: `${t.signalsToCollect?.length || 0} signals` }))}
                placeholder="Select a campaign"
              />
            </FormField>
          </SpaceBetween>
        </Modal>
      )}
    </>
  );
}
//
export function FleetVehiclesTable({ 
  fleetId, 
  vehiclesLoading, 
  setVehiclesLoading 
}: { 
  fleetId: string;
  vehiclesLoading?: boolean;
  setVehiclesLoading?: (loading: boolean) => void;
}) {
  console.log('🚗 FleetVehiclesTable rendered with fleetId:', fleetId);
  const [selectedItems, setSelectedItems] = useState<VehicleItem[]>([]);
  const [fleetVehicles, setFleetVehicles] = useState<VehicleItem[]>([]);
  const [totalVehicleCount, setTotalVehicleCount] = useState<number>(0);
  const [localVehiclesLoading, setLocalVehiclesLoading] = useState<boolean>(true);
  const [debugInfo, setDebugInfo] = useState<string>('Initializing...');
  // T3.2: server-side search state. Typed text is stored in searchText;
  // searchDebounceRef holds the pending debounce timer so rapid keystrokes
  // don't fire a fetch per keystroke.
  const [searchText, setSearchText] = useState<string>("");
  const searchDebounceRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  // Associate Vehicles: see ../associateVehicles.ts (issue 2026-10-03-associate-vehicles-writes-nothing).
  // Same gate as the vehicle page's Move to fleet: platform admins, and fleet operators who hold
  // this fleet. main_api also checks each vehicle's current fleet and this one.
  const canAssociate = canMutateEnrollment(useUserRole(), fleetId);
  const [associateVisible, setAssociateVisible] = useState(false);
  const [candidates, setCandidates] = useState<CandidatesState | null>(null);
  const [selectedToAssociate, setSelectedToAssociate] = useState<AssociateCandidate[]>([]);
  const [associateSubmitting, setAssociateSubmitting] = useState(false);
  const [associateResult, setAssociateResult] = useState<AddResult | null>(null);
  // True once any vehicle was added in this modal session; closing then reloads the page so the
  // fleet's counts and vehicle list (both cached in this module) are re-read.
  const associateChanged = useRef(false);
  const associateLoadSeq = useRef(0);
  const associateSubmittingRef = useRef(false);
  // Disassociate Vehicles: fires POST /api/v1/fleets/{fleetId}/vehicles/disassociate
  // and reports what was removed and what wasn't, in the same shape the Associate
  // flow uses (issue 2026-10-03-associate-vehicles-writes-nothing). Separate state
  // because Disassociate has no modal — the result renders inline above the
  // vehicle table. Null means "no recent action to show".
  const [disassociateResult, setDisassociateResult] = useState<AddResult | null>(null);
  const [disassociateSubmitting, setDisassociateSubmitting] = useState(false);
  const disassociateSubmittingRef = useRef(false);
  const atLeastOneSelected = selectedItems.length > 0;

  // Use prop loading state if provided, otherwise use local state
  const isVehiclesLoading = vehiclesLoading !== undefined ? vehiclesLoading : localVehiclesLoading;
  const setIsVehiclesLoading = setVehiclesLoading || setLocalVehiclesLoading;

  const api = useContext(ApiContext);
  const navigate = useNavigate();
  const { getAuthHeaders } = useAuth();

  const fetchFleetVehicles = async (fleetId: string, search = "") => {
    setDebugInfo(`Fetching vehicles for ${fleetId}...`);
    if (!fleetId || fleetId === 'undefined') {
      console.warn('Cannot fetch fleet vehicles: fleetId is undefined');
      setFleetVehicles([]);
      setDebugInfo('FleetId undefined');
      return;
    }

    // T3.2: Search requests bypass the cache — they are transient and the result
    // set changes with every character typed. Only the unfiltered fleet load is
    // cached; a cache hit for a search term would silently return stale data.
    const cacheKey = search ? null : getCacheKey('vehicles', fleetId);
    if (cacheKey) {
      const cached = apiCache.get(cacheKey);
      if (isCacheValid(cached) && cached.data) {
        setFleetVehicles(cached.data);
        setTotalVehicleCount(cached.total || cached.data.length);
        return;
      }
      if (cached?.loading) {
        setTimeout(() => {
          const updatedCache = apiCache.get(cacheKey!);
          if (updatedCache?.data && !updatedCache.loading) {
            setFleetVehicles(updatedCache.data);
          }
        }, 1000);
        return;
      }
      apiCache.set(cacheKey, { data: null, timestamp: Date.now(), loading: true });
    }
    
    try {
      console.log('🚗 Fetching vehicles for fleet using new API:', fleetId);
      
      // Use the working vehicles API endpoint with fleetId filter
      const apiEndpoint = getRuntimeConfig().apiEndpoint;
      // T3.2: server-side search. The `search` param is sent to the server so
      // the result set describes the matching vehicles across the entire fleet,
      // not just the first 100 cached on the client.  The scope check in the
      // route (issues/2026-10-01-fleet-scope-second-pass) still applies because
      // fleetId is always included.
      const searchParam = search.trim() ? `&search=${encodeURIComponent(search.trim())}` : '';
      const response = await fetch(`${apiEndpoint}api/v1/vehicles?fleetId=${fleetId}&limit=100&page=1${searchParam}`, {
        headers: {
          'Content-Type': 'application/json',
          ...getAuthHeaders()
        }
      });
      
      if (!response.ok) {
        throw new Error(`HTTP error! status: ${response.status}`);
      }
      
      const data = await response.json();
      console.log('🚗 Fleet vehicles API response:', data);
      console.log('🔍 API endpoint called:', `${apiEndpoint}api/v1/vehicles?fleetId=${fleetId}`);
      
      const fleetVehicles = data.vehicles || [];
      const totalCount = data.pagination?.total || data.total || data.totalCount || fleetVehicles.length;
      console.log('🔍 Vehicles count from API for fleet', fleetId, ':', fleetVehicles.length);
      console.log('🔍 Total vehicle count for fleet', fleetId, ':', totalCount);
      console.log('🔍 Pagination info:', data.pagination);
      console.log('🔍 Sample vehicle data:', fleetVehicles[0]);
      console.log('🔍 All vehicle connection statuses:', fleetVehicles.map(v => ({
        vin: v.vin,
        connectionStatus: v.connectionStatus,
        activityStatus: v.activityStatus,
        status: v.status
      })));
      
      // Map the vehicle data to match the expected format
      const vehicles = fleetVehicles.map((vehicle: any) => ({
        name: vehicle.vin || vehicle.vehicleId, // Prefer VIN over vehicleId
        vin: vehicle.vin || vehicle.vehicleId,
        id: vehicle.vehicleId,
        vehicleId: vehicle.vehicleId,
        make: vehicle.make || 'Unknown',
        model: vehicle.model || 'Unknown',
        year: vehicle.year || 'Unknown',
        color: vehicle.color || 'Unknown',
        fuelType: vehicle.fuelType || 'Unknown',
        vehicleType: vehicle.vehicleType || 'Unknown',
        licensePlate: vehicle.licensePlate,
        odometer: vehicle.odometer || 0,
        connectionStatus: vehicle.connectionStatus || 'disconnected',
        activityStatus: vehicle.activityStatus || 'inactive',
        lastConnected: vehicle.lastConnected,
        lastDisconnected: vehicle.lastDisconnected,
        status: calculateVehicleStatus({
          connectionStatus: vehicle.connectionStatus,
          lastConnected: vehicle.lastConnected,
          status: vehicle.status,
          activityStatus: vehicle.activityStatus,
        } as VehicleItem),
        fleetId: vehicle.fleetId,
        createdAt: vehicle.createdAt,
        lastMaintenance: vehicle.lastMaintenance,
        nextMaintenanceDue: vehicle.nextMaintenanceDue,
        insuranceExpiry: vehicle.insuranceExpiry,
        registrationExpiry: vehicle.registrationExpiry,
        driverAssigned: vehicle.driverAssigned,
        attributes: {
          make: vehicle.make || 'Unknown',
          model: vehicle.model || 'Unknown',
          year: vehicle.year || 'Unknown',
          color: vehicle.color || 'Unknown',
          fuelType: vehicle.fuelType || 'Unknown',
          vehicleType: vehicle.vehicleType || 'Unknown',
          licensePlate: vehicle.licensePlate
        }
      }));
      
      console.log('🚗 Final mapped vehicles for fleet', fleetId, ':', vehicles);
      console.log('🚗 Final vehicle count:', vehicles.length);
      
      // T3.2: Only cache the unfiltered fleet result (search=="" case).
      // Search results are transient — they change with every query and should
      // not be served from cache on the next non-search load.
      if (cacheKey) {
        apiCache.set(cacheKey, { 
          data: vehicles, 
          total: totalCount,
          timestamp: Date.now(), 
          loading: false 
        });
      }
      
      setFleetVehicles(vehicles);
      setTotalVehicleCount(totalCount);
      setDebugInfo(`API Success: ${vehicles.length}/${totalCount} vehicles`);
      console.log('✅ Fleet vehicles state updated for fleet', fleetId, 'with', vehicles.length, 'vehicles, total:', totalCount);
      console.log('✅ Vehicles state updated and cached via ListVehiclesInFleetCommand with', vehicles.length, 'vehicles');
    } catch (error) {
      console.error('Error fetching fleet vehicles via ListVehiclesInFleetCommand:', error);
      setDebugInfo(`API Error: ${error}`);
      // Remove loading flag from cache on error
      apiCache.delete(cacheKey ?? getCacheKey('vehicles', fleetId));
      setFleetVehicles([]);
    }
  };

  const onDisassociateVehicles = async () => {
    if (!fleetId || fleetId === 'undefined') {
      console.warn('Cannot disassociate vehicles: fleetId is undefined');
      return;
    }
    if (disassociateSubmittingRef.current) return;
    const toRemove = selectedItems
      .map((v: any) => v.vehicleId || v.id || v.name)
      .filter((id: unknown): id is string => typeof id === 'string' && !!id);
    if (!toRemove.length) return;
    disassociateSubmittingRef.current = true;
    setDisassociateSubmitting(true);
    setDisassociateResult(null);
    // One batch call: the backend reports per-vehicle success / failure.
    // Previously this fired an unauthenticated raw fetch per vehicle to a URL
    // the API Gateway rejected, and never checked the response — "it worked"
    // was indistinguishable from "it did nothing". See issue
    // 2026-10-03-associate-vehicles-writes-nothing / backend route added same
    // issue; sibling pattern is addVehiclesToFleet above.
    let result: AddResult;
    try {
      result = await removeVehiclesFromFleet(fleetId, toRemove);
    } finally {
      disassociateSubmittingRef.current = false;
      setDisassociateSubmitting(false);
    }
    setDisassociateResult(result);
    // Clear only the selection for vehicles that WERE removed; keep failures
    // selected so the operator can see them and decide to retry.
    const removedIds = new Set(result.added);
    setSelectedItems((s: VehicleItem[]) => s.filter((v: any) => {
      const id = v.vehicleId || v.id || v.name;
      return !removedIds.has(id);
    }));
    // If anything was removed, refresh the fleet's vehicle list so the removed
    // vehicles disappear from view. The cache lives for 30s and was populated
    // on mount seconds earlier, so without this cache-clear the "refresh" is
    // guaranteed stale and the removed rows stay visible, contradicting the
    // success banner (general review Cycle 1).
    if (result.added.length) {
      clearFleetCache(fleetId);
      setIsVehiclesLoading(true);
      await fetchFleetVehicles(fleetId);
      setIsVehiclesLoading(false);
    }
  };

  const onAssociateVehicles = async () => {
    associateChanged.current = false;
    setAssociateResult(null);
    setSelectedToAssociate([]);
    setCandidates(null);
    setAssociateVisible(true);
    const seq = ++associateLoadSeq.current;
    const loaded = await loadAssociateCandidates(fleetId);
    // Ignore a load that finished after the modal was closed or opened again.
    if (seq === associateLoadSeq.current) setCandidates(loaded);
  };

  // The modal can't be closed (button, X, Esc or outside click) while adds are running, so their
  // results always land in the modal that sent them.
  const closeAssociate = () => {
    if (associateSubmittingRef.current) return;
    associateLoadSeq.current++;
    setAssociateVisible(false);
    setSelectedToAssociate([]);
    setAssociateResult(null);
    if (associateChanged.current) {
      associateChanged.current = false;
      pageReload.run();
    }
  };

  const submitAssociate = async () => {
    if (!selectedToAssociate.length || associateSubmittingRef.current) return;
    associateSubmittingRef.current = true;
    setAssociateSubmitting(true);
    let result: AddResult;
    try {
      result = await addVehiclesToFleet(fleetId, selectedToAssociate.map((v) => v.vehicleId));
    } finally {
      associateSubmittingRef.current = false;
      setAssociateSubmitting(false);
    }
    if (result.added.length) associateChanged.current = true;
    if (!result.failed.length) {
      closeAssociate();
      return;
    }
    // Keep the modal open on any failure: drop what was added from the list and leave the
    // vehicles that weren't added selected, so the reasons can be read and the rest retried.
    const added = new Set(result.added);
    setCandidates((c) => (c && c.kind === "loaded" ? { ...c, vehicles: c.vehicles.filter((v) => !added.has(v.vehicleId)) } : c));
    setSelectedToAssociate((s) => s.filter((v) => !added.has(v.vehicleId)));
    setAssociateResult(result);
  };

  useEffect(() => {
    console.log('🚗 Vehicle useEffect called with fleetId:', fleetId, 'type:', typeof fleetId);
    if (fleetId && fleetId !== 'undefined') {
      console.log('🚗 Vehicle useEffect triggered for fleet:', fleetId);
      
      // T3.2: clear any pending search and reset the filter when the fleet changes.
      if (searchDebounceRef.current) clearTimeout(searchDebounceRef.current);
      setSearchText("");

      setVehiclesLoading(true);
      
      async function getVehicles() {
        await fetchFleetVehicles(fleetId);
        setIsVehiclesLoading(false);
      }
      getVehicles();
    } else {
      console.warn('Cannot load vehicles: fleetId is undefined');
      setFleetVehicles([]);
      setVehiclesLoading(false);
    }
  }, [fleetId]);

  // T3.2: server-side search. Re-fetch whenever the debounced search text changes.
  // When searchText is cleared (empty), fall back to the unfiltered fleet load.
  useEffect(() => {
    if (!fleetId || fleetId === 'undefined') return;
    // The empty-string case is handled by the fleetId effect above (initial load).
    // We only need to fire here for non-empty or explicit-clear (empty after non-empty).
    if (searchDebounceRef.current) clearTimeout(searchDebounceRef.current);
    searchDebounceRef.current = setTimeout(() => {
      fetchFleetVehicles(fleetId, searchText);
    }, 400);
    return () => {
      if (searchDebounceRef.current) clearTimeout(searchDebounceRef.current);
    };
  }, [searchText]);

  const columnDefinitions = VEHICLE_COLUMN_DEFINITIONS(navigate).map((column) => ({
    ...column,
    ariaLabel: createTableSortLabelFn(column),
  }));

  const {
    items,
    actions,
    filteredItemsCount,
    collectionProps,
    filterProps,
    paginationProps,
    propertyFilterProps,
  } = useCollection(fleetVehicles, {
    // T3.2: filtering is server-side — removing the client-side filtering option
    // so useCollection does not filter the server's result set a second time.
    // The TextFilter's onChange fires a server fetch instead (see searchText state).
    pagination: { pageSize: 25 },
    sorting: { defaultState: { sortingColumn: columnDefinitions[1] } }, // Status column
    selection: {},
  });

  // Build the vehicleId → VIN map once per render so the Disassociate result
  // alert can show VINs for the vehicles that weren't removed. Mirrors the
  // byId map the Associate modal uses — see the modal's `loaded.vehicles`.
  const vinByVehicleId = useMemo(() => {
    const m = new Map<string, string>();
    for (const v of fleetVehicles as any[]) {
      if (v?.vehicleId) m.set(v.vehicleId, v.vin || v.vehicleId);
    }
    return m;
  }, [fleetVehicles]);

  return (
    <>
    {disassociateResult && (() => {
      const totalRequested = disassociateResult.added.length + disassociateResult.failed.length;
      const allOk = disassociateResult.failed.length === 0 && disassociateResult.added.length > 0;
      const header = allOk
        ? `Removed ${disassociateResult.added.length} vehicle${disassociateResult.added.length === 1 ? '' : 's'} from this fleet.`
        : disassociateResult.added.length
          ? `Removed ${disassociateResult.added.length} of ${totalRequested} vehicles.`
          : 'No vehicles were removed.';
      return (
        <Alert
          type={allOk ? 'success' : disassociateResult.added.length ? 'warning' : 'error'}
          header={header}
          dismissible
          onDismiss={() => setDisassociateResult(null)}
          data-testid="disassociate-result"
        >
          {disassociateResult.failed.length > 0 && (
            <SpaceBetween size="xxs">
              <Box>
                {disassociateResult.failed.length === 1
                  ? "This vehicle wasn't removed:"
                  : "These vehicles weren't removed:"}
              </Box>
              {disassociateResult.failed.map((f) => (
                <Box key={f.vehicleId}>
                  {`${vinByVehicleId.get(f.vehicleId) || f.vehicleId}: ${f.reason}`}
                </Box>
              ))}
            </SpaceBetween>
          )}
        </Alert>
      );
    })()}
    <Table
      {...collectionProps}
      // Container variant (the default): this section's own box on the fleet detail page.
      enableKeyboardNavigation={true}
      columnDefinitions={columnDefinitions}
      loading={isVehiclesLoading}
      loadingText="Loading vehicles"
      items={items}
      ariaLabels={vehicleSelectionLabels}
      selectionType="multi"
      selectedItems={selectedItems}
      onSelectionChange={(event) =>
        setSelectedItems(event.detail.selectedItems)
      }
      pagination={<Pagination {...paginationProps} openEnd />}
      preferences={
        <CollectionPreferences
          title="Preferences"
          confirmLabel="Confirm"
          cancelLabel="Cancel"
          preferences={{
            pageSize: paginationProps.pageSize,
            visibleContent: ['vehicleVin', 'make', 'model', 'year', 'status', 'odometer']
          }}
          pageSizePreference={{
            title: 'Page size',
            options: [
              { value: 10, label: '10 vehicles' },
              { value: 25, label: '25 vehicles' },
              { value: 50, label: '50 vehicles' }
            ]
          }}
          visibleContentPreference={{
            title: 'Select visible columns',
            options: [
              { id: 'vehicleVin', label: 'VIN' },
              { id: 'make', label: 'Make' },
              { id: 'model', label: 'Model' },
              { id: 'year', label: 'Year' },
              { id: 'status', label: 'Status' },
              { id: 'licensePlate', label: 'License Plate' },
              { id: 'odometer', label: 'Odometer' }
            ]
          }}
          onConfirm={({ detail }) => {
            actions.setPageSize(detail.pageSize);
          }}
        />
      }
      filter={
        // T3.2: TextFilter is now controlled by `searchText` state.
        // On change it updates searchText, which triggers the debounced server
        // fetch. The count text shows the server's result count, not the
        // client-side filtered count.
        <TextFilter
          filteringText={searchText}
          onChange={({ detail }) => setSearchText(detail.filteringText)}
          filteringAriaLabel="Search fleet vehicles"
          filteringPlaceholder="Find vehicles"
          filteringClearAriaLabel="Clear"
          countText={
            searchText
              ? `${totalVehicleCount} result${totalVehicleCount === 1 ? '' : 's'}`
              : getTextFilterCounterText(filteredItemsCount)
          }
        />
      }
      empty={
        <Box textAlign="center" color="inherit">
          <b>No vehicles</b>
          <Box padding={{ bottom: "s" }} variant="p" color="inherit">
            No vehicles found.
          </Box>
          <Button onClick={() => navigate(UI_ROUTES.VEHICLE_CREATE)}>
            Create vehicle
          </Button>
        </Box>
      }
      header={
        <Header
          counter={
            // T3.2: when searching, the header counts describe the search result
            // set from the server, not the pre-filter fleet total.  1-N of M
            // where M = totalVehicleCount = server's count for this query.
            !vehiclesLoading && totalVehicleCount > 0 && items.length > 0
              ? `(${((paginationProps.currentPageIndex || 1) - 1) * 25 + 1}-${Math.min((paginationProps.currentPageIndex || 1) * 25, totalVehicleCount)} of ${totalVehicleCount}${searchText ? ' result' + (totalVehicleCount === 1 ? '' : 's') : ' total'})`
              : totalVehicleCount > 0 ? `(${totalVehicleCount})` : undefined
          }
          actions={
            <SpaceBetween direction="horizontal" size="xs">
              {canAssociate && (
                <Button
                  disabled={!atLeastOneSelected || disassociateSubmitting}
                  loading={disassociateSubmitting}
                  onClick={onDisassociateVehicles}
                >
                  Disassociate Vehicles
                </Button>
              )}
              {canAssociate && <Button onClick={onAssociateVehicles}>Associate Vehicles</Button>}
              <Button 
                variant="primary"
                onClick={() => navigate(`/vehicles/create?fleetId=${fleetId}`)}
              >
                Add Vehicle
              </Button>
            </SpaceBetween>
          }
        >
          Fleet Vehicles
        </Header>
      }
    />
    {associateVisible && (() => {
      const loaded = candidates && candidates.kind === "loaded" ? candidates : null;
      const byId = new Map((loaded?.vehicles ?? []).map((v) => [v.vehicleId, v]));
      const n = selectedToAssociate.length;
      return (
      <Modal visible onDismiss={closeAssociate} size="max" closeAriaLabel="Close dialog"
        header="Associate Vehicles to Fleet"
        footer={<Box float="right"><SpaceBetween direction="horizontal" size="xs">
          <Button onClick={closeAssociate} disabled={associateSubmitting}>{associateResult ? "Close" : "Cancel"}</Button>
          <Button variant="primary" disabled={!n || associateSubmitting} loading={associateSubmitting} onClick={submitAssociate}>
            {`Add ${n} vehicle${n !== 1 ? "s" : ""} to this fleet`}
          </Button>
        </SpaceBetween></Box>}>
        <SpaceBetween size="m">
          <Box variant="p">A vehicle can be in one fleet. Adding a vehicle that is in another fleet moves it out of that fleet.</Box>
          {associateResult && (
            <Alert type="error" data-testid="associate-result"
              header={associateResult.added.length
                ? `Added ${associateResult.added.length} of ${associateResult.added.length + associateResult.failed.length} vehicles.`
                : "No vehicles were added."}>
              <SpaceBetween size="xxs">
                <Box>{associateResult.failed.length === 1 ? "This vehicle wasn't added:" : "These vehicles weren't added:"}</Box>
                {associateResult.failed.map((f) => (
                  <Box key={f.vehicleId}>{`${byId.get(f.vehicleId)?.vin || f.vehicleId}: ${f.reason}`}</Box>
                ))}
              </SpaceBetween>
            </Alert>
          )}
          {candidates && candidates.kind === "error" && (
            <Alert type="error" data-testid="associate-load-error">{candidates.message}</Alert>
          )}
          {loaded && loaded.total > loaded.loaded && (
            <Alert type="info">{`Only the first ${loaded.loaded} of ${loaded.total} vehicles were loaded.`}</Alert>
          )}
          {!(candidates && candidates.kind === "error") && (
            <Table
              loading={!candidates}
              loadingText="Loading vehicles"
              items={loaded?.vehicles ?? []}
              trackBy="vehicleId"
              selectionType="multi"
              selectedItems={selectedToAssociate}
              onSelectionChange={({ detail }) => setSelectedToAssociate(detail.selectedItems)}
              isItemDisabled={() => associateSubmitting}
              empty={<Box textAlign="center" color="inherit" padding="l">Every vehicle you can see is already in this fleet.</Box>}
              columnDefinitions={[
                { id: 'id', header: 'Vehicle ID', cell: (v: AssociateCandidate) => v.vehicleId },
                { id: 'vin', header: 'VIN', cell: (v: AssociateCandidate) => v.vin || '—' },
                { id: 'make', header: 'Make', cell: (v: AssociateCandidate) => v.make || '—' },
                { id: 'model', header: 'Model', cell: (v: AssociateCandidate) => v.model || '—' },
                { id: 'fleet', header: 'Current fleet', cell: (v: AssociateCandidate) => v.fleetId || 'None' },
                { id: 'status', header: 'Status', cell: (v: AssociateCandidate) => {
                  const s = fleetPickerVehicleStatusIndicator(v.status);
                  return <StatusIndicator type={s.type}>{s.label}</StatusIndicator>;
                } },
              ]}
              header={<Header counter={loaded ? `(${loaded.vehicles.length})` : undefined}>Vehicles not in this fleet</Header>}
            />
          )}
        </SpaceBetween>
      </Modal>
      );
    })()}
    </>
  );
}


// ─── Fleet Data Products section ─────────────────────────────────────────
//
// Completes the three-way visibility of the fleet ↔ data-product overlay:
//   - Catalog detail page's 'Assigned fleets' → fleets served by a producer
//   - Subscription detail page's 'Fleets served' → same, subscription-scoped
//   - Fleet detail page (this) → data products serving this fleet
//
// Assignments come from mockData's fleetAssignments overlay, which is
// session-scoped and driven by useDataProductFleets' auto-seed (Meridian/
// OEM1/Larkspur) on load. Unassign here mutates that same overlay, so
// changes propagate to the catalog + subscription pages immediately.
//
// Deliberately kept read-mostly + unassign — the assign UX lives on the
// catalog detail page, where the operator is already thinking about
// producers. Adding an inline assign here would duplicate that surface.

function FleetDataProductsSection({ fleetId }: { fleetId: string }) {
  const [bump, setBump] = useState(0);
  const navigate = useNavigate();

  // Trigger the /api/v1/fleets fetch so autoSeedAssignments runs even when
  // the operator lands directly on a fleet detail page without visiting the
  // catalog or subscription pages first. We don't consume `fleets` here —
  // it's the side effect we're after — but binding to `loading` in the
  // memo below forces a re-read of the overlay once the seed has fired.
  const { fleets, loading } = useDataProductFleets();

  const products = useMemo(() => {
    const ids = getAssignedProductIdsForFleet(fleetId);
    return ids
      .map((id) => getDataProductById(id))
      .filter((p): p is NonNullable<typeof p> => !!p);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [fleetId, bump, loading, fleets.length]);

  if (!fleetId) return null;

  // Its own box on the fleet detail page; the table inside is borderless so it adds no second box.
  return (
    <Container
      header={
        <Header
          variant="h2"
          counter={products.length ? `(${products.length})` : undefined}
          description={
            products.length === 0
              ? 'This fleet has no data product subscriptions. Assign one from the data source catalog to enable off-board vehicle enrollment.'
              : 'External data products this fleet is subscribed to. Manage assignments from the data source catalog.'
          }
          actions={
            <Button
              onClick={() => navigate('/data-products/catalog')}
              iconName="external"
            >
              Data source catalog
            </Button>
          }
        >
          Data products
        </Header>
      }
    >
      {products.length === 0 ? (
        <Box color="text-body-secondary" padding={{ vertical: 's' }}>
          Assign a data product to this fleet from the catalog to start
          receiving external telemetry (e.g. Meridian). Once
          assigned, off-board vehicle enrollment becomes available from the
          Create Vehicle flow.
        </Box>
      ) : (
        <Table
          variant="borderless"
          items={products}
          columnDefinitions={[
            {
              id: 'producer',
              header: 'Producer',
              cell: (p: any) => <Box fontWeight="bold">{p.producer}</Box>,
              minWidth: 140,
            },
            {
              id: 'productName',
              header: 'Data product',
              cell: (p: any) => p.productName,
              minWidth: 240,
            },
            {
              id: 'connection',
              header: 'Connection',
              cell: (p: any) => <Badge color="green">{p.connectionType}</Badge>,
              width: 160,
            },
            {
              id: 'tiers',
              header: 'Available tiers',
              cell: (p: any) =>
                p.supportedTiers && p.supportedTiers.length > 0 ? (
                  <SpaceBetween direction="horizontal" size="xxs">
                    {p.supportedTiers.map((t: string) => (
                      <Badge
                        key={t}
                        color={t === 'Premium' ? 'blue' : t === 'Standard' ? 'green' : 'grey'}
                      >
                        {t}
                      </Badge>
                    ))}
                  </SpaceBetween>
                ) : (
                  <Box color="text-body-secondary">Default</Box>
                ),
            },
            {
              id: 'actions',
              header: '',
              cell: (p: any) => (
                <SpaceBetween direction="horizontal" size="xs">
                  <Button
                    variant="inline-link"
                    onClick={() =>
                      navigate(`/data-products/catalog/${p.productId}`)
                    }
                  >
                    View
                  </Button>
                  <Button
                    variant="inline-link"
                    onClick={() => {
                      unassignDataProductFromFleet(fleetId, p.productId);
                      setBump((n) => n + 1);
                    }}
                    ariaLabel={`Unassign ${p.producer} from this fleet`}
                  >
                    Unassign
                  </Button>
                </SpaceBetween>
              ),
              width: 140,
            },
          ]}
        />
      )}
    </Container>
  );
}
