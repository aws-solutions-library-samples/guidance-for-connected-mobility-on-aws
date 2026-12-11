// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React, { useState } from "react";
import "./App.css";
import "./components/Header.css";
import { Route, Routes, useNavigate, useLocation, useParams } from "react-router-dom";
import { VehicleProvider, useVehicle } from './contexts/VehicleContext';
import { VehicleAwareContentHeader, VehicleAwareBreadcrumbs, renderHeaderButtons } from './components/common/VehicleAwareHeader';
import { fallbackPageTitle } from './utils/routeTitles';
import {
  Alert,
  AppLayout,
  ContentLayout,
  TopNavigation,
  Spinner,
  BreadcrumbGroup,
  ButtonDropdownProps,
  SideNavigation,
  SpaceBetween,
  Header,
  Button,
  Box,
} from "@cloudscape-design/components";
import DashboardView from "./components/dashboard/DashboardView";
// FleetCommandCenter removed 2026-09-06 per spec `2026-09-05-cms-vfo-teardown` —
// the fleet-view surface is now served by `services/fleet_intelligence/`
// (Tier 1 deterministic renderer). The root route (RootRedirect) sends each user
// to the first item of their own nav: the Fleet Intelligence overview
// (UI_ROUTES.FI_OVERVIEW) for most, Vehicles or Fleets for the narrowed
// dispatcher, engineer and read-only connect-agent navs (utils/landingRoute.ts).
// Lifecycle keeps `/fleet-intelligence/lifecycle` (see the Routes below).
import { PageHeader } from "./components/common/PageHeader";
import { HelpPanelProvider, useChatAgent } from "./components/commons";
import { ChatAgent } from "./components/commons/ChatAgent";
import { CCPPanel, EscalationContextPanel, ConnectProvider, type ActiveConnectContact } from "./components/connect";
import {
  APP_TRADEMARK_NAME,
  IG_ROOT,
  IG_URLS,
  FEEDBACK_ISSUES_URL,
  UI_ROUTES,
  USER_GROUPS,
} from "./utils/constants";
import { isNoOverlapRoute } from "./utils/noOverlapRoute";
import { useCreateReducer } from "./hooks/useCreateReducer";
import { initialState, insertRuntimeConfig } from "./contexts/home.state";
import { HomeContextProvider } from "./contexts/home.context";
import { useEffect, useContext } from "react";
import { getRuntimeConfig, isDemoMode } from "./config/api";
import { useAuth } from "./auth/useAuth";
import { useUserRole } from "./auth/useUserRole";
import ProtectedRoute from "./auth/ProtectedRoute";
import { DealerPersonaBanner } from "./auth/DealerPersonaBanner";
import AgentWorkspace from "./components/connect/AgentWorkspace";
import ServiceDashboard from "./components/alerts/maintenance/ServiceDashboard";
import { SafetyAlertsPage } from "./components/safety-alerts";

import FleetManagementView from "./components/fleets/fleet-management/FleetManagementView";
import { FleetDetailsPage } from "./components/fleets/fleet-management/components/FleetDetailsPage";
import VehicleManagementView from "./components/vehicles/vehicle-management/VehicleManagementView";
import { UserContext } from "./components/commons/UserContext";
import FleetVehiclesMapView from "./components/fleets/vehicle-map/FleetVehicleMapView";
import FleetSimulationView from "./components/simulation/FleetSimulationView";
import { CreateFleetPage } from "./components/fleets/create-fleet/CreateFleetPage";
import { EditFleetPage } from "./components/fleets/edit-fleet/EditFleetPage";
import { EditVehiclePage } from "./components/vehicles/edit-vehicle/EditVehiclePage";
import VehicleDetailView from "./components/vehicles/vehicle-detail/VehicleDetailView";
import TripDetailView from "./components/vehicles/trip-detail/TripDetailView";
import { I18nProvider } from "@cloudscape-design/components/i18n";
import enMessages from "@cloudscape-design/components/i18n/messages/all.en.json";
import { CreateVehiclePage } from "./components/vehicles/create-vehicle/CreateVehiclePage";
import SettingsView from "./components/settings/SettingsView";
import ProfilePage from "./components/settings/ProfilePage";
// Device Management Components
import DeviceStatusOverview from "./components/iot/DeviceStatusOverview";
import DeviceClientList from "./components/iot/DeviceClientList";
import DeviceRetainMessageList from "./components/iot/DeviceRetainMessageList";
import DeviceRuleList from "./components/iot/DeviceRuleList";
import DeviceLogTrace from "./components/iot/DeviceLogTrace";
import UserManagement from "./components/admin/UserManagement";
import SubscriptionManagement from "./components/admin/SubscriptionManagement";
// DeviceTopicList, DeviceSubscriptionList, DeviceAlarmList, DeviceUserList,
// DevicePolicyList no longer imported — routes removed in spec
// 2026-10-26-fi-screens-fix-batch Group 6 (iot_api_function not behind
// API Gateway; screens would show errors after phase1).
// Data Collection Components
import SignalCatalogView from "./components/data-collection/SignalCatalogView";
import VehicleModelsView from "./components/data-collection/VehicleModelsView";
// Data Products — subscriber view (spec forthcoming; currently a UI stub with mock data)
import SubscriptionsListPage from "./components/data-products/SubscriptionsListPage";
import SubscriptionDetailPage from "./components/data-products/SubscriptionDetailPage";
import CatalogListPage from "./components/data-products/CatalogListPage";
import CatalogDetailPage from "./components/data-products/CatalogDetailPage";
// Analytics Components
import DriverBehaviorView from "./components/analytics/DriverBehaviorView";
import GeofenceEventsView from "./components/analytics/GeofenceEventsView";
// New Navigation Components
import DriversView from "./components/drivers/DriversView";
import DriverDetailView from "./components/drivers/DriverDetailView";
import ChargingView from "./components/charging/ChargingView";
import SystemMonitoringView from "./components/system-monitoring/SystemMonitoringView";
import AnalyticsView from "./components/analytics/AnalyticsView";
import DataProcessingView from "./components/data-processing/DataProcessingView";
import { FleetCostDashboard, VehicleCostTab, ActionQueue } from "./components/tco";
import { FleetRebalancingDashboard, RebalanceActionQueue } from "./components/rebalancing";
import { WarrantyPage } from "./components/recall-warranty";
// Common Components
import NotFound from "./components/common/NotFound";
// Fleet Intelligence — PM Compliance (T4.2 / T5.4)
import { PmComplianceView } from "./components/pm";
import { LifecycleView } from "./components/fleet-intelligence/LifecycleView";
import { FleetIntelligenceOverview } from "./components/fleet-intelligence/overview/FleetIntelligenceOverview";
import AgentActivityPage from "./components/fleet-intelligence/activity/AgentActivityPage";
import { ACTIVITY_ROUTE } from "./components/fleet-intelligence/overview/overviewTypes";
import { RootRedirect } from "./components/common/RootRedirect";
import { showsFleetIntelligence, usesDispatcherNav, usesEngineerNav } from "./utils/landingRoute";
import { navActiveHref } from "./utils/navActiveHref";
// Ambient fleet filter provider (spec 2026-09-02-cms-fleet-intelligence-v1
// § D5 / T5.4). The picker itself moved out of the SideNavigation into the
// TopNavigation utilities strip 2026-09-14 — see `useFleetPickerUtility`.
import { FleetFilterProvider } from "./components/fleet-filter/FleetFilter";
import { useFleetPickerUtility } from "./components/fleet-picker/useFleetPickerUtility";


import DeviceFarmViewer from './components/device-farm/DeviceFarmViewer';

// Demo persona switcher is now integrated into the account dropdown (Fix Group E,
// spec 2026-08-05-cms-demo-identity-model). Persona items live in profileActions;
// persona overlay removed.
import { buildProfileItems } from './components/profile/buildProfileItems';

// Wrapper to extract fleetId from URL params and pass to FleetDetailsPage
function FleetDetailsWrapper() {
  const { fleetId } = useParams();
  return <FleetDetailsPage fleetId={fleetId} />;
}

// VehicleAwareContentHeader and VehicleAwareBreadcrumbs are imported from
// src/components/common/VehicleAwareHeader.tsx so they can be rendered and tested
// independently. See the import at the top of this file.

// Reads vehicleVin from VehicleContext (must render inside VehicleProvider).
const ChatAgentWithVin: React.FC<{ onClose: () => void; initialPrompt?: string; personaId?: string }> = ({
  onClose,
  initialPrompt,
  personaId,
}) => {
  const { vehicleVin } = useVehicle();
  return (
    <ChatAgent onClose={onClose} vin={vehicleVin ?? undefined} initialPrompt={initialPrompt} personaId={personaId} />
  );
};

/**
 * Event a descendant dispatches to open the assistant, optionally with a question.
 *
 * A window event rather than a context or prop chain, because the chat modal's
 * open/close state is local to `App` while the callers are deep inside `<Routes>`.
 * The obvious alternative — `useChatAgent()` from `components/commons` — looks like
 * the intended API but is NOT usable here: it depends on `HelpPanelProvider`, which
 * is mounted only inside CreateFleetPage, CreateVehiclePage and NotFound, so calling
 * it from a routed page throws "Missing HelpPanelProvider" and blanks the app. That
 * happened on 2026-08-21; the hook had zero call sites before then, so nothing had
 * ever exercised it.
 */
export const OPEN_ASSISTANT_EVENT = 'cms:open-assistant';

// ---------------------------------------------------------------------------
// buildProfileItems — exported from a dedicated module so tests can import it
// without pulling in App.tsx's heavy dependencies (maplibre-gl, etc.).
// See src/components/profile/buildProfileItems.ts for the implementation.
// ---------------------------------------------------------------------------
// Demo persona switcher was removed 2026-09-02 as part of the Federate-only
// auth-model cleanup. See issues/2026-09-02-cms-persona-dropdown-removed/.

export { buildProfileItems } from './components/profile/buildProfileItems';

// ---------------------------------------------------------------------------
// AppTopNavigation — thin wrapper around Cloudscape TopNavigation that lets
// us splice the fleet-picker menu-dropdown utility (see `useFleetPickerUtility`)
// into the utilities strip. Defined at file scope so the fleet-picker hook is
// called from a component INSIDE the `FleetFilterProvider` tree.
// Added 2026-09-14 as part of the left-nav restructure — see
// `issues/2026-09-14-cms-fleet-filter-duplicate-label/`.
// ---------------------------------------------------------------------------

const AppTopNavigation: React.FC<{
  auth: { user?: { email?: string; username?: string } };
  onSettingsClick: () => void;
  profileActions: ButtonDropdownProps.Items;
  onProfileFollow: (event: CustomEvent<ButtonDropdownProps.ItemClickDetails>) => void;
}> = ({ auth, onSettingsClick, profileActions, onProfileFollow }) => {
  const fleetUtility = useFleetPickerUtility();
  return (
    <TopNavigation
      identity={{
        href: '/',
        title: APP_TRADEMARK_NAME,
      }}
      utilities={[
        // Fleet picker sits leftmost in the utilities strip — the "session
        // context" position (like AWS Console's region switcher).
        fleetUtility,
        {
          type: 'button',
          iconName: 'settings',
          ariaLabel: 'Settings',
          title: 'Settings',
          onClick: onSettingsClick,
        },
        {
          type: 'menu-dropdown',
          text: auth.user?.email || auth.user?.username || 'Demo User',
          iconName: 'user-profile',
          items: profileActions,
          onItemClick: onProfileFollow,
        },
      ]}
    />
  );
};

function App({ runtimeConfig = getRuntimeConfig() }: Record<string, any>) {
  const initStateWithConfig = insertRuntimeConfig(initialState, runtimeConfig);
  const openChatModal = () => {
    setChatModalOpen(true);
    setTimeout(() => setChatModalAnimating(true), 10);
  };


  const closeChatModal = () => {
    setChatModalAnimating(false);
    setTimeout(() => setChatModalOpen(false), 200);
    setChatSeedPrompt(undefined);
    setChatSeedPersona(undefined);
  };

  const toggleChatModal = () => {
    if (chatModalOpen) {
      closeChatModal();
    } else {
      openChatModal();
    }
  };

  const [navigationOpen, setNavigationOpen] = useState(true);
  const [toolsOpen, setToolsOpen] = useState(false);
  const [toolsContent, setToolsContent] = useState<React.ReactNode>(null);
  const [chatModalOpen, setChatModalOpen] = useState(false);
  // Device Farm iOS viewer state — only shown on vehicle-detail routes for platform-admin.
  const [deviceFarmOpen, setDeviceFarmOpen] = useState(false);
  // Seed question for the assistant, set by OPEN_ASSISTANT_EVENT. Cleared on close
  // so reopening from the header button does not replay the last suggestion.
  const [chatSeedPrompt, setChatSeedPrompt] = useState<string | undefined>(undefined);
  // Optional persona routing hint carried by the same event (e.g. the Fleet
  // Intelligence panel routes fleet-level questions to `fleet_manager`). Cleared
  // on close alongside the prompt so an unrelated reopen does not inherit it.
  const [chatSeedPersona, setChatSeedPersona] = useState<string | undefined>(undefined);
  useEffect(() => {
    const onOpenAssistant = (e: Event) => {
      const detail = (e as CustomEvent<{ prompt?: string; personaId?: string }>).detail;
      setChatSeedPrompt(detail?.prompt);
      setChatSeedPersona(detail?.personaId);
      openChatModal();
    };
    window.addEventListener(OPEN_ASSISTANT_EVENT, onOpenAssistant);
    return () => window.removeEventListener(OPEN_ASSISTANT_EVENT, onOpenAssistant);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  const [chatModalAnimating, setChatModalAnimating] = useState(false);
  
  // Hidden session clearing function (Easter Egg)
  // Double-click on the app title in the top navigation to clear chat session
  const clearChatSession = () => {
    sessionStorage.removeItem('chatSessionId');
    console.log('🧹 Chat session cleared via easter egg');
    
    // Show a subtle visual feedback
    const header = document.querySelector('#h');
    if (header) {
      header.style.transition = 'background-color 0.3s ease';
      header.style.backgroundColor = '#e8f5e8';
      setTimeout(() => {
        header.style.backgroundColor = '';
      }, 500);
    }
  };
  
  // Check if we're in local development mode
  const isLocalDemo = import.meta.env.VITE_LOCAL_DEMO === 'true' || 
                      import.meta.env.VITE_BYPASS_AUTH === 'true' || 
                      isDemoMode();
  
  // Use the new authentication hook
  const auth = useAuth();
  const role = useUserRole();
  const { isAdmin, isConnectAgent, canWrite } = role;
  // One condition for BOTH rendering the app-wide CCPPanel and telling
  // ConnectProvider it exists, so the two cannot drift apart.
  const showCcpPanel = auth.isAuthenticated && isConnectAgent;
  
  const navigate = useNavigate();
  const location = useLocation();

  // Close tools panel on route change
  useEffect(() => {
    setToolsOpen(false);
    setToolsContent(null);
    console.log('Route changed, tools reset');
  }, [location.pathname]);

  const uc = useContext(UserContext);

  useEffect(() => {
    uc.theme.applyInitialTheme();
    uc.demoMode.setIsDemoMode(isDemoMode());
  }, []);

  const initState = sessionStorage.getItem("init-state")
    ? JSON.parse(sessionStorage.getItem("init-state")!)
    : initStateWithConfig;

  // Extract AWS credentials configuration from runtime config
  const awsCredentials = runtimeConfig.awsCredentials && 
                        runtimeConfig.awsCredentials.identityPoolId && 
                        runtimeConfig.awsCredentials.identityPoolId !== 'test' ? {
    identityPoolId: runtimeConfig.awsCredentials.identityPoolId,
    userPoolId: runtimeConfig.awsCredentials.userPoolId,
    region: runtimeConfig.awsCredentials.region || runtimeConfig.awsRegion,
  } : undefined;

  // Update API config with AWS credentials
  const apiConfig = {
    baseUrl: runtimeConfig.apiEndpoint,
    isDemoMode: runtimeConfig.isDemoMode,
    awsCredentials,
  };

  const contextValue = useCreateReducer({
    initialState: initState,
  });

  //must be here to make breadcrumbs work
  useNavigate();

  useEffect(() => {
    // Skip authentication checks in local demo mode
    if (isLocalDemo) return;
    
    // Auto-login if not authenticated and not currently logging in
    if (!auth.isLoading && !auth.isAuthenticated && !auth.error) {
      auth.login();
    }
  }, [auth.isLoading, auth.isAuthenticated, auth.error, auth.login, isLocalDemo]);

  const onSignout = async () => {
    console.log('🚪 App.tsx onSignout called');
    sessionStorage.removeItem("init-state");
    localStorage.removeItem("Preferences");
    console.log('🚪 Calling auth.logout()');
    auth.logout();
  };

  console.log('🏗️ App.tsx is rendering');

  // --------------------------------------------------------------------------
  // Account dropdown items. 2026-09-02: the persona-switch group (Fix Group E,
  // spec 2026-08-05-cms-demo-identity-model) was deleted as the final part of
  // retiring the demo-password auth surface — see
  // issues/2026-09-02-cms-persona-dropdown-removed/. `buildProfileItems` now
  // returns a static items list; no persona group, no `runtimeConfig.demoPasswords`
  // consumption at this call site.
  const profileActions: ButtonDropdownProps.Items = buildProfileItems(
    { igRoot: IG_ROOT, feedbackUrl: FEEDBACK_ISSUES_URL, supportUrl: IG_URLS.SUPPORT },
  );

  const onProfileFollow = (
    event: CustomEvent<ButtonDropdownProps.ItemClickDetails>,
  ) => {
    console.log('🔘 onProfileFollow called with:', event.detail);
    if (event.detail.id === "signout") {
      console.log('🚪 Sign out clicked');
      onSignout();
    }
    if (event.detail.id === "switchTheme") {
      uc.theme.switchThemeMode();
    }
    if (event.detail.id === "profile") {
      navigate(UI_ROUTES.PROFILE);
    }
    if (event.detail.id === "preferences") {
      navigate(UI_ROUTES.SETTINGS);
    }
  };

  // Page config for all routed pages. Moved from the former content-prop IIFE so that
  // AppLayout's breadcrumbs slot can consume it without duplicating the route map.
  // App.pageHeaders.test.ts reads this source text; the function signature must stay.
  const getPageConfig = (pathname: string) => {
    switch (pathname) {
      case '/':
        return {
          title: 'Fleet Command Center',
          description: "Today's fleet briefing and overall fleet health.",
          breadcrumbs: [
            { text: 'Home', href: '/' },
            { text: 'Fleet Command Center'}
          ],
          buttons: [
            { text: 'Map View', iconName: 'view-horizontal', onClick: () => navigate(UI_ROUTES.FLEET_VEHICLES_MAP) },
            ...(canWrite ? [{ text: 'Manage Fleets', iconName: 'settings', variant: 'primary' as const, onClick: () => navigate(UI_ROUTES.FLEET_MANAGEMENT) }] : [])
          ]
        };
      case UI_ROUTES.VEHICLE_MANAGEMENT:
        const isMapView = new URLSearchParams(location.search).get('view') === 'map';
        return {
          title: isMapView ? 'Vehicle Map' : 'Vehicle Management',
          description: isMapView ? 'View all vehicles on the map.' : 'Manage your vehicle fleet, monitor vehicle status, and configure device settings for optimal performance.',
          breadcrumbs: [
            { text: 'Home', href: '/' },
            { text: 'Vehicle Management', href: UI_ROUTES.VEHICLE_MANAGEMENT }
          ],
          buttons: [
            { text: isMapView ? 'Table View' : 'Map View', iconName: 'view-full', onClick: () => navigate(isMapView ? UI_ROUTES.VEHICLE_MANAGEMENT : `${UI_ROUTES.VEHICLE_MANAGEMENT}?view=map`) },
            ...(canWrite && !isMapView ? [{ text: 'Create Vehicle', variant: 'primary' as const, onClick: () => navigate(UI_ROUTES.VEHICLE_CREATE) }] : [])
          ]
        };
      case '/drivers':
        return {
          title: 'Driver Management',
          description: 'Manage drivers, track performance, and monitor safety metrics across your fleet.',
          breadcrumbs: [
            { text: 'Home', href: '/' },
            { text: 'Driver Management', href: '/drivers' }
          ],
          buttons: []
        };
      case '/charging':
        return {
          title: 'Charging Management',
          description: 'Monitor charging stations, track charging sessions, and manage charging infrastructure across your fleet.',
          breadcrumbs: [
            { text: 'Home', href: '/' },
            { text: 'Charging Management', href: '/charging' }
          ],
          buttons: []
        };
      case '/warranty':
      case '/recall-warranty':
        // Warranty ownership: DMS owns the claim lifecycle (rules engine,
        // claim submission, adjudication, financial recovery — see the DMS
        // repo's source/handlers/warranty_claims.py and _lib/warranty_rules.py).
        // The fleet portal keeps a READ-ONLY subset: recall status and whether
        // a vehicle/repair is covered. Title and description are scoped to that
        // deliberately — the previous copy read "Warranty Management /
        // Warranty claim automation, coverage tracking, and financial recovery",
        // which advertised the DMS capability from the fleet portal.
        // Ruling recorded 2026-09-05 in
        // issues/2026-09-05-warranty-ownership-cms-vs-dms/.
        // The Recommendations tab (2026-10-04) is the Fleet Intelligence queue
        // for recall and warranty items; vehicle-health items moved to the
        // Service page in FI Stage D (D17). Later stages add
        // recommendations such as submit_warranty_claim: per FI PRD Open
        // Question 2 (2026-10-02) CMS drafts, the operator approves here, and
        // DMS files. The page itself still never submits a claim.
        return {
          title: 'Recalls & Coverage',
          description: 'Warranty and recall-related claims for your fleet, read-only, and Fleet Intelligence recommendations on recall and warranty items. Claim submission and recovery are handled in the dealer management system.',
          breadcrumbs: [
            { text: 'Home', href: '/' },
            { text: 'Recalls & Coverage', href: '/warranty' }
          ],
          // 'Export Recovery Report' removed 2026-09-05: it named a
          // DMS-owned capability (warranty financial recovery) AND was a
          // dead control — PageHeader renders onClick={button.onClick}
          // and this config supplied none, so it never did anything.
          // 'Refresh' removed 2026-10-02 for the same reason.
          buttons: []
        };
      case UI_ROUTES.FI_OVERVIEW:
        return {
          title: 'Fleet Intelligence',
          description: 'What is waiting on your decision, and how each feature is doing.',
          breadcrumbs: [
            { text: 'Home', href: '/' },
            { text: 'Fleet Intelligence' }
          ],
          buttons: []
        };
      // Fleet Intelligence page headers say only what each page does, and carry
      // no control without a handler (user, 2026-10-02). PageHeader renders
      // onClick={button.onClick}, so a button with no onClick does nothing; the
      // Refresh, Export Report and Configure Auto-Approval buttons these four
      // pages had were all of that kind.
      case '/fleet-intelligence/lifecycle':
        return {
          title: 'Lifecycle',
          description: 'When to sell each vehicle: the month its rising maintenance cost overtakes its falling value.',
          breadcrumbs: [
            { text: 'Home', href: '/' },
            { text: 'Fleet Intelligence', href: UI_ROUTES.FI_OVERVIEW },
            { text: 'Lifecycle' }
          ],
          buttons: []
        };
      case ACTIVITY_ROUTE:
        return {
          title: 'Agent activity',
          description: 'What each Fleet Intelligence agent detected, recommended and did, newest first.',
          breadcrumbs: [
            { text: 'Home', href: '/' },
            { text: 'Fleet Intelligence', href: UI_ROUTES.FI_OVERVIEW },
            { text: 'Agent activity' }
          ],
          buttons: []
        };
      case UI_ROUTES.PM_COMPLIANCE:
        return {
          title: 'PM Compliance',
          // FI Stage D (D6/D17): status from ADP's pm_vehicle_status, plans edited here.
          description: "Preventive maintenance plans for the selected fleet, and each vehicle's status: overdue, due, current, or no service history.",
          breadcrumbs: [
            { text: 'Home', href: '/' },
            { text: 'Fleet Intelligence', href: UI_ROUTES.FI_OVERVIEW },
            { text: 'PM Compliance' }
          ],
          buttons: []
        };
      case '/fleet-costs':
        return {
          title: 'Cost Intelligence',
          description: 'Fleet cost per mile, this month\'s spend and its breakdown, the vehicles that cost the most per mile, and fleet energy usage.',
          breadcrumbs: [
            { text: 'Home', href: '/' },
            { text: 'Costs', href: '/fleet-costs' }
          ],
          buttons: []
        };
      case '/fleet-costs/actions':
        return {
          title: 'Cost Recommendations',
          description: 'Cost-saving recommendations from Fleet Intelligence, and their history.',
          breadcrumbs: [
            { text: 'Home', href: '/' },
            { text: 'Costs', href: '/fleet-costs' },
            { text: 'Recommendations' }
          ],
          buttons: []
        };
      case '/fleet-rebalancing':
        return {
          title: 'Fleet Rebalancing',
          description: 'Fleet utilization by location from the latest daily snapshot: where vehicles sit idle and where more are needed.',
          breadcrumbs: [
            { text: 'Home', href: '/' },
            { text: 'Rebalancing', href: '/fleet-rebalancing' }
          ],
          buttons: []
        };
      case '/fleet-rebalancing/actions':
        return {
          title: 'Rebalance Recommendations',
          description: 'Rebalancing recommendations from Fleet Intelligence, and their history.',
          breadcrumbs: [
            { text: 'Home', href: '/' },
            { text: 'Rebalancing', href: '/fleet-rebalancing' },
            { text: 'Recommendations' }
          ],
          buttons: []
        };
      case UI_ROUTES.AGENT_WORKSPACE:
        return {
          title: 'Agent Workspace',
          description: 'Escalated driver contacts from Amazon Connect, with each contact\'s handover context and vehicle.',
          breadcrumbs: [
            { text: 'Home', href: '/' },
            { text: 'Agent Workspace' }
          ],
          buttons: []
        };
      case UI_ROUTES.FLEET_CREATE:
        return {
          title: 'Create Fleet',
          description: 'Add a fleet and choose how its vehicle data is sourced.',
          breadcrumbs: [
            { text: 'Home', href: '/' },
            { text: 'Fleet Management', href: UI_ROUTES.FLEET_MANAGEMENT },
            { text: 'Create Fleet' }
          ],
          buttons: []
        };
      case UI_ROUTES.FLEET_EDIT:
        return {
          title: 'Edit Fleet',
          description: 'Change an existing fleet\'s details.',
          breadcrumbs: [
            { text: 'Home', href: '/' },
            { text: 'Fleet Management', href: UI_ROUTES.FLEET_MANAGEMENT },
            { text: 'Edit Fleet' }
          ],
          buttons: []
        };
      case '/admin/users':
        return {
          title: 'User Management',
          description: 'Create and manage users, assign roles, and control fleet access for operators and companion app users.',
          breadcrumbs: [
            { text: 'Home', href: '/' },
            { text: 'User Management' }
          ],
          buttons: []
        };
      case '/system-monitoring':
        return {
          title: 'System Monitoring',
          description: 'Monitor IoT device connectivity, system health, and real-time diagnostics across your fleet infrastructure.',
          breadcrumbs: [
            { text: 'Home', href: '/' },
            { text: 'System Monitoring', href: '/system-monitoring' }
          ],
          buttons: []
        };
      case UI_ROUTES.DATA_PROCESSING:
      case '/signal-catalog':
        return {
          title: 'Signal & Event Catalog',
          description: 'Browse the full signal catalog, event definitions, and data transformation configurations for fleet telemetry processing.',
          breadcrumbs: [
            { text: 'Home', href: '/' },
            { text: 'Data Processing', href: UI_ROUTES.DATA_PROCESSING }
          ],
          buttons: []
        };
      case '/analytics':
        return {
          title: 'Analytics & Reports',
          description: 'Fleet performance, driver behavior and operational reports. Not connected to a data source yet.',
          breadcrumbs: [
            { text: 'Home', href: '/' },
            { text: 'Analytics & Reports', href: '/analytics' }
          ],
          buttons: []
        };
      case UI_ROUTES.VEHICLE_CREATE:
        return {
          title: 'Create Vehicle',
          description: 'Add a new vehicle to your fleet with device configuration and IoT certificate generation.',
          breadcrumbs: [
            { text: 'Home', href: '/' },
            { text: 'Vehicle Management', href: UI_ROUTES.VEHICLE_MANAGEMENT },
            { text: 'Create Vehicle' }
          ],
          buttons: [
            { text: 'Cancel', onClick: () => navigate(UI_ROUTES.VEHICLE_MANAGEMENT) },
          ]
        };
      case UI_ROUTES.VEHICLE_EDIT:
        const editVehicleId = new URLSearchParams(window.location.search).get('vehicleId');
        return {
          title: `Edit Vehicle - ${editVehicleId}`,
          description: 'Edit vehicle details and save changes.',
          breadcrumbs: [
            { text: 'Home', href: '/' },
            { text: 'Vehicle Management', href: UI_ROUTES.VEHICLE_MANAGEMENT },
            { text: editVehicleId || 'Edit Vehicle' }
          ],
          buttons: [
            { text: 'Cancel', onClick: () => navigate(UI_ROUTES.VEHICLE_MANAGEMENT) }
          ]
        };
      case UI_ROUTES.FLEET_MANAGEMENT:
        return {
          title: 'Fleet Management',
          description: 'Manage your fleet configurations, create new fleets, and monitor fleet performance.',
          breadcrumbs: [
            { text: 'Home', href: '/' },
            { text: 'Fleet Management', href: UI_ROUTES.FLEET_MANAGEMENT }
          ],
          // Create Fleet only for platform admins, the only role main_api lets create a
          // fleet. The Refresh here had no onClick, so it did nothing
          // (issue 2026-10-03-fleets-list-admin-actions-shown-to-every-role).
          buttons: isAdmin
            ? [{ text: 'Create Fleet', variant: 'primary' as const, onClick: () => navigate(UI_ROUTES.FLEET_CREATE) }]
            : []
        };
      case UI_ROUTES.FLEET_VEHICLES_MAP:
        return {
          title: 'Fleet Map View',
          description: 'Real-time map view of your fleet vehicles with location tracking and status monitoring.',
          breadcrumbs: [
            { text: 'Home', href: '/' },
            { text: 'Fleet Map', href: UI_ROUTES.FLEET_VEHICLES_MAP }
          ],
          buttons: []
        };
      case UI_ROUTES.FLEET_SIMULATION:
        return {
          title: 'Fleet Simulation',
          description: 'Generate realistic fleet telemetry data to test and demonstrate your fleet management system.',
          breadcrumbs: [
            { text: 'Home', href: '/' },
            { text: 'Fleet Simulation', href: UI_ROUTES.FLEET_SIMULATION }
          ],
          buttons: []
        };
      case UI_ROUTES.GEOFENCE_EVENTS:
        return {
          title: 'Geofence Events',
          description: 'Vehicles entering and leaving geofenced areas. Not connected to a data source yet.',
          breadcrumbs: [
            { text: 'Home', href: '/' },
            { text: 'Geofence Events', href: UI_ROUTES.GEOFENCE_EVENTS }
          ],
          buttons: []
        };
      case UI_ROUTES.DRIVER_BEHAVIOR:
        return {
          title: 'Driver Behavior Analytics',
          description: 'Driver behavior patterns and safety metrics across your fleet. Not connected to a data source yet.',
          breadcrumbs: [
            { text: 'Home', href: '/' },
            { text: 'Driver Behavior', href: UI_ROUTES.DRIVER_BEHAVIOR }
          ],
          buttons: []
        };
      case UI_ROUTES.SETTINGS:
        return {
          title: 'Settings',
          description: 'Configure application settings and preferences.',
          breadcrumbs: [
            { text: 'Home', href: '/' },
            { text: 'Settings', href: UI_ROUTES.SETTINGS }
          ],
          buttons: []
        };
      case UI_ROUTES.PROFILE:
        return {
          title: 'Profile',
          description: 'View your account details and preferences.',
          breadcrumbs: [
            { text: 'Home', href: '/' },
            { text: 'Profile', href: UI_ROUTES.PROFILE }
          ],
          buttons: []
        };
      case UI_ROUTES.ALERTS_SAFETY:
        return {
          title: 'Safety Management',
          description: 'Monitor driver behavior, track safety incidents, and manage safety compliance across your fleet.',
          breadcrumbs: [
            { text: 'Home', href: '/' },
            { text: 'Safety Management', href: UI_ROUTES.ALERTS_SAFETY }
          ],
          buttons: []
        };
      case UI_ROUTES.ALERTS_MAINTENANCE:
        return {
          title: 'Service',
          // FI Stage D (D17): the fleet-health page. Name only what its tabs show.
          description: 'Maintenance alerts and service scheduling, open faults by vehicle, health findings, and fleet-health recommendations for your fleet.',
          breadcrumbs: [
            { text: 'Home', href: '/' },
            { text: 'Service', href: UI_ROUTES.ALERTS_MAINTENANCE }
          ],
          buttons: []
        };
      default:
        if (pathname.startsWith('/drivers/')) {
          const driverId = pathname.split('/')[2];
          return {
            title: 'Driver Details',
            description: `View detailed information, trip history, and safety events for driver ${driverId}.`,
            breadcrumbs: [
              { text: 'Home', href: '/' },
              { text: 'Driver Management', href: '/drivers' },
              { text: 'Driver Details', href: pathname }
            ],
            buttons: [
              { text: 'Back to Drivers', iconName: 'arrow-left', onClick: () => navigate('/drivers') }
            ]
          };
        }

        if (pathname.startsWith('/fleets/management/') && pathname !== '/fleets/management') {
          const fleetId = pathname.split('/').pop();

          // Try to get fleet name from localStorage cache or use fleetId as fallback
          const fleetNameKey = `fleet_name_${fleetId}`;
          const cachedFleetName = localStorage.getItem(fleetNameKey);
          const displayName = cachedFleetName || fleetId || 'Fleet Details';

          // No buttons: the page's own header carries Edit. Edit Fleet, Associate Vehicles
          // and Delete Fleet here had no onClick, so they did nothing
          // (issue 2026-10-02-fleet-details-edit-does-nothing).
          // The fleet's name is the page's own heading, so the title doesn't repeat it.
          return {
            title: 'Fleet Details',
            description: 'View detailed information about this fleet including vehicles, campaigns, and performance metrics.',
            breadcrumbs: [
              { text: 'Home', href: '/' },
              { text: 'Fleet Management', href: UI_ROUTES.FLEET_MANAGEMENT },
              { text: displayName }
            ],
            buttons: []
          };
        }

        if (pathname.startsWith('/admin')) {
          return {
            title: 'User Management',
            description: 'Create and manage users, assign roles, and control fleet access for operators and companion app users.',
            breadcrumbs: [
              { text: 'Home', href: '/' },
              { text: 'User Management' }
            ],
            buttons: []
          };
        }

        if (pathname.startsWith('/data-products')) {
          const parts = pathname.split('/').filter(Boolean);
          // /data-products                         → list of subscriptions
          // /data-products/catalog                  → catalog list
          // /data-products/catalog/:productId       → catalog entry detail
          // /data-products/:subscriptionId          → subscription detail
          const isCatalogList = parts[1] === 'catalog' && parts.length === 2;
          const isCatalogDetail = parts[1] === 'catalog' && parts.length > 2;
          const isSubscriptionDetail = parts.length > 1 && parts[1] !== 'catalog';
          const catalogProductId = isCatalogDetail ? parts[2] : undefined;
          const subscriptionId = isSubscriptionDetail ? parts[1] : undefined;

          if (isCatalogDetail) {
            return {
              title: 'Data product detail',
              description: 'Connection, authentication, and tier offering for a registered data product.',
              breadcrumbs: [
                { text: 'Home', href: '/' },
                { text: 'Catalog', href: '/data-products/catalog' },
                { text: catalogProductId! },
              ],
              buttons: []
            };
          }
          if (isCatalogList) {
            return {
              title: 'Catalog',
              description: 'Data products this fleet operator has defined. Subscribe to any Active product from the Subscriptions page.',
              breadcrumbs: [
                { text: 'Home', href: '/' },
                { text: 'Catalog' },
              ],
              buttons: []
            };
          }
          if (isSubscriptionDetail) {
            return {
              title: 'Subscription detail',
              description: 'Data product subscription — feed status, enrolled vehicles, and available signals.',
              breadcrumbs: [
                { text: 'Home', href: '/' },
                { text: 'Subscriptions', href: '/data-products' },
                { text: subscriptionId! },
              ],
              buttons: []
            };
          }
          // /data-products (list)
          return {
            title: 'Subscriptions',
            description: 'Data products this fleet consumes.',
            breadcrumbs: [
              { text: 'Home', href: '/' },
              { text: 'Subscriptions' },
            ],
            buttons: []
          };
        }

        if (pathname.startsWith('/subscriptions')) {
          return {
            title: 'Telemetry Subscriptions',
            description: 'Enroll vehicles in telemetry plans to control which data signals are delivered to your fleet.',
            breadcrumbs: [
              { text: 'Home', href: '/' },
              { text: 'Subscriptions' }
            ],
            buttons: []
          };
        }

        // Paths that ARE registered as <Route> entries but have no dedicated
        // getPageConfig case receive the shell default title, not the 404 title,
        // because the route IS matched by the router.  fallbackPageTitle uses
        // matchPath so only exact registered patterns get the shell title —
        // unknown paths like /devices/typo get "Page not found".
        const title = fallbackPageTitle(pathname);
        if (title === 'Connected Mobility Intelligence') {
          return {
            title: 'Connected Mobility Intelligence',
            description: 'Manage your connected mobility fleet operations.',
            breadcrumbs: [{ text: 'Home', href: '/' }],
            buttons: []
          };
        }

        return {
          title: 'Page not found',
          description: 'The page you requested could not be found.',
          breadcrumbs: [{ text: 'Home', href: '/' }],
          buttons: []
        };
    }
  };

  // ── Route context for VehicleAwareContentHeader / VehicleAwareBreadcrumbs ──
  // Both components are rendered inside VehicleProvider (they are children of
  // ContentLayout / AppLayout), so they can call useVehicle(). These variables
  // extract path params so neither component needs useParams() directly.
  const isVehicleDetail = location.pathname !== '/vehicles/management' &&
    location.pathname.startsWith('/vehicles/management/');
  const vehicleDetailSegments = isVehicleDetail
    ? location.pathname.replace('/vehicles/management/', '').split('/')
    : null;
  const vehicleIdFromPath = vehicleDetailSegments?.[0] ?? null;
  // Trip detail: /vehicles/management/:vehicleId/trips/:tripId
  const isTripDetail = vehicleDetailSegments !== null &&
    vehicleDetailSegments.length > 2 && vehicleDetailSegments[1] === 'trips';
  const tripIdFromPath = isTripDetail ? (vehicleDetailSegments?.[2] ?? null) : null;
  const isDriverDetail = location.pathname.startsWith('/drivers/') &&
    location.pathname.split('/').filter(Boolean).length > 1;
  const driverIdFromPath = isDriverDetail ? (location.pathname.split('/').filter(Boolean)[1] ?? null) : null;
  // isContextRoute: routes where title/breadcrumbs come from VehicleContext,
  // not from getPageConfig.
  const isContextRoute = Boolean(vehicleIdFromPath) || isDriverDetail;
  // Pre-computed page config for non-context routes (avoids calling getPageConfig twice
  // in the render — once for breadcrumbs, once for the header).
  const config = isContextRoute ? null : getPageConfig(location.pathname);
  // Maps the page config's button array to rendered Cloudscape Buttons with
  // onClick wiring — render-tested in VehicleAwareHeader.test.tsx (catches M9).
  const headerActions: React.ReactNode = config !== null ? renderHeaderButtons(config.buttons) : null;

  // Restore the base help button: opens the tools panel with Help & Support content.
  // Previously this was a helpIcon prop on PageHeader (which was on every getPageConfig
  // route). Now passed as onHelpClick to VehicleAwareContentHeader, which renders it
  // as a Header info={<Link variant="info">} on every branch.
  const onHelpClick = () => {
    const helpContent = (
      <div style={{ padding: '16px' }}>
        <h3>Help &amp; Support</h3>
        <p>Welcome to Connected Mobility Intelligence.</p>
        <p>Use this interface to monitor and manage your fleet operations.</p>
      </div>
    );
    setToolsContent(helpContent);
    setToolsOpen(true);
  };

  return (
    <>
      <ConnectProvider panelEnabled={showCcpPanel}>
      <HomeContextProvider
        value={{
          ...contextValue,
        }}
      >
        <VehicleProvider>
        {/* Ambient fleet-filter state (spec § D5 / T5.4). Session-scoped: fleet
            selection is ephemeral context, not a saved user preference. */}
        <FleetFilterProvider>
          {(isLocalDemo || auth.isAuthenticated) ? (
          <I18nProvider locale="en" messages={[enMessages]}>
            <style>
              {`
                /* Global navigation and header styling */
                nav[aria-label="Side navigation"] {
                  padding-top: 20px !important;
                }
                [class*="awsui_navigation-panel"] {
                }
                /* Left-nav scroll behaviour: only show the scroll bar when content
                   actually overflows. Some Cloudscape versions ship 'overflow-y:
                   scroll' on the inner nav scroll region, which paints a permanent
                   scroll bar even when there's nothing to scroll. Force 'auto' on
                   both the outer panel and every inner overflowable region so the
                   scroll bar hides itself when the nav fits. Discovered 2026-09-14
                   — user reported scroll bar visible when the nav easily fits. */
                [class*="awsui_navigation-panel"],
                [class*="awsui_navigation-panel"] [class*="awsui_content"],
                [class*="awsui_navigation-panel"] [class*="awsui_list"] {
                  overflow-y: auto !important;
                }
                /* Pin the built-in "Close side navigation" button to the top-right
                   of the nav panel so it sits inline with the "Fleet Intelligence"
                   header. Cloudscape renamed this class from 'awsui_hide-navigation'
                   to 'awsui_navigation-close' (kept the old selector as a fallback in
                   case the rename is reverted). Discovered 2026-09-14 — the button
                   was rendering in the nav items area below the header divider. */
                [class*="awsui_navigation-close"],
                [class*="awsui_hide-navigation"] {
                  position: absolute !important;
                  top: 22px !important;
                  right: 12px !important;
                  z-index: 1001 !important;
                }
                /* No position override for the "Open side navigation" toggle
                   ([class*="awsui_show-navigation"]). With the nav closed, AppLayout's
                   only left offset for the content is the grid column that holds this
                   toggle, and Cloudscape already keeps it in view (sticky below #h).
                   A fixed-position rule here collapsed that column: below ~1330 px the
                   content started at x=0 under the toggle ("Hom" breadcrumb)
                   (issues/2026-10-30-cms-narrow-layout). */
                .awsui_app-layout [class*="awsui_navigation"] {
                  background-color: transparent;
                }
                #b [class*="awsui_header-wrapper"],
                #b div[class*="header-wrapper"],
                #b [class*="header-wrapper"],
                div[class*=scrolling-background], 
                #b [class*=awsui_scrolling-background] {
                  border: none !important;
                  border-color: #161d26 !important;
                }
                /* Layout and container consolidation */
                [class*="awsui_layout"]:not(#\\9 ) {
                  --awsui-content-gap-left: 0px;
                  --awsui-content-gap-right: 0px;
                }
                /* Cards, the app-layout content box and modal containers. The exclusions keep
                   Cloudscape's popover and tooltip frames out: their classes also contain
                   "awsui_container" (the frame awsui_container_xjuzf_..., its -arrow and -body),
                   and this rule made the fixed-position frame 100% of the viewport wide and white,
                   a strip over whatever lay to its right, e.g. the rest of an Actions menu
                   (issues/2026-10-22-popover-white-strip-over-menu). xjuzf is the popover module's
                   class hash in the installed Cloudscape; src/__tests__/globalContainerRule.test.ts
                   reads it from node_modules and fails if an upgrade changes it. :where() adds no
                   specificity, so the span rule below still wins for status indicators. */
                [class*="awsui_container"]:where(:not([class*="awsui_container-arrow"]):not([class*="awsui_container-body"]):not([class*="awsui_container_xjuzf_"])) {
                  width: 100%;
                  box-sizing: border-box;
                  max-width: 100%;
                  background-color: var(--color-background-container-content-6u8rvp, #ffffff);
                  border-radius: 8px;
                  position: relative;
                  z-index: 2;
                }
                span[class*="awsui_container"] {
                  padding: 0;
                  width: auto;
                  max-width: none;
                  background-color: transparent;
                  border-radius: 0;
                  position: static;
                  z-index: auto;
                }
                [class*="awsui_layout_hyvsj"] {
                  margin-top: 0px;
                }
                .full-width-dashboard * {
                  max-width: none;
                }
              `}
            </style>
            <header id="h">
              {/* Easter Egg: Double-click on app title to clear chat session */}
              <div 
                onDoubleClick={clearChatSession}
                style={{ cursor: 'pointer', position: 'relative' }}
              >
                <AppTopNavigation
                  auth={auth}
                  onSettingsClick={() => navigate(UI_ROUTES.SETTINGS)}
                  profileActions={profileActions}
                  onProfileFollow={onProfileFollow}
                />
              </div>
            </header>
            {/* Spacer for the position:fixed top nav (#h). AppLayout's
                headerSelector prop tells Cloudscape the header's height for
                sticky-content offsets, but does NOT push AppLayout's own flow
                position — so without this spacer, page content slides UP under
                the fixed header. Restored 2026-09-14 after removing it turned
                out to cause exactly that. */}
            <div style={{ height: '56px' }}></div>
            <AppLayout
              contentType={(() => {
                const pathname = location.pathname;
                if (pathname.includes('/devices/') || pathname.includes('/signal-catalog') || pathname.includes('/vehicle-models') || pathname.includes('/campaigns')) return 'table';
                if (pathname.includes('/edit') || pathname.includes('/create') || pathname === '/settings') return 'form';
                if (pathname === '/' || pathname.includes('/dashboard') || pathname.includes('/telemetry') || pathname.includes('/analytics') || pathname.includes('/charging') || pathname.includes('/fleets/management') || pathname === '/vehicles/management' || pathname === '/drivers' || pathname.includes('/alerts') || pathname.includes('/simulation') || pathname.includes('/data-products')) return 'dashboard';
                return 'default';
              })()}
              headerSelector="#h"
              headerVariant="high-contrast"
              breadcrumbs={
                <VehicleAwareBreadcrumbs
                  vehicleIdFromPath={vehicleIdFromPath}
                  tripIdFromPath={tripIdFromPath}
                  driverIdFromPath={driverIdFromPath}
                  staticBreadcrumbs={isContextRoute ? [] : (config?.breadcrumbs as any ?? [])}
                />
              }
              stickyNotifications
              toolsHide={!toolsContent}
              toolsOpen={!!toolsContent && toolsOpen}
              toolsWidth={toolsContent ? 500 : undefined}
              onToolsChange={({ detail }) => {
                if (!detail.open) {
                  setToolsContent(null);
                }
                setToolsOpen(detail.open);
              }}
              tools={toolsContent}
              navigationOpen={navigationOpen}
              onNavigationChange={({ detail }) => setNavigationOpen(detail.open)}
              navigationWidth={280}
              navigation={
                <SideNavigation
                  activeHref={navActiveHref(location.pathname, location.search)}
                  header={{ href: '/', text: 'Fleet Intelligence' }}
                  ariaLabels={{
                    navigationClose: 'Close navigation',
                    navigationToggle: 'Toggle navigation'
                  }}
                  onFollow={(event) => {
                    if (!event.detail.external) {
                      event.preventDefault();
                      navigate(event.detail.href);
                    }
                  }}
                  items={
                    // Pure dispatcher (not also admin/operator/engineer/
                    // connect-agent): show the narrowed 6-item monitoring
                    // nav — Vehicles, Vehicle Map, Fleets, Drivers,
                    // Service, Safety. No Warranty/Costs/Charging/
                    // Rebalancing (those are broader fleet-operator
                    // surfaces), no admin, no engineering, no CCP, no
                    // Settings link (the top-nav gear icon at line ~497
                    // remains accessible for theme/simulator prefs).
                    // Precedes the pure-engineer branch below to preserve
                    // the existing engineer flow when a user is BOTH.
                    // See spec
                    // .kiro/specs/2026-07-17-cms-dispatcher-persona-nav-scope/.
                    // Branch predicates live in utils/landingRoute.ts, which also picks
                    // each branch's landing route (its first nav item).
                    usesDispatcherNav(role)
                      ? [
                          {
                            type: 'section' as const,
                            text: 'Operations',
                            items: [
                              { type: 'link' as const, text: 'Vehicles', href: UI_ROUTES.VEHICLE_MANAGEMENT },
                              { type: 'link' as const, text: 'Vehicle Map', href: `${UI_ROUTES.VEHICLE_MANAGEMENT}?view=map` },
                              { type: 'link' as const, text: 'Fleets', href: UI_ROUTES.FLEET_MANAGEMENT },
                              { type: 'link' as const, text: 'Drivers', href: '/drivers' },
                              { type: 'link' as const, text: 'Service', href: UI_ROUTES.ALERTS_MAINTENANCE },
                              { type: 'link' as const, text: 'Rebalancing', href: '/fleet-rebalancing' },
                            ],
                          },
                          {
                            type: 'section' as const,
                            text: 'Compliance',
                            items: [
                              { type: 'link' as const, text: 'Safety', href: UI_ROUTES.ALERTS_SAFETY },
                            ],
                          },
                        ]
                      :
                    // Pure engineer (not also admin/operator): show a focused
                    // engineering workflow nav. Fleet/vehicle/driver context
                    // is preserved (they still need to inspect the fleet) but
                    // operator surfaces (Service, Safety, Warranty, Costs,
                    // Charging, Rebalancing, Subscriptions) are hidden as
                    // they're not part of the engineering workflow.
                    usesEngineerNav(role)
                      ? [
                          {
                            type: 'section' as const,
                            text: 'Operations',
                            items: [
                              { type: 'link' as const, text: 'Fleets', href: UI_ROUTES.FLEET_MANAGEMENT },
                              { type: 'link' as const, text: 'Vehicles', href: UI_ROUTES.VEHICLE_MANAGEMENT },
                              { type: 'link' as const, text: 'Vehicle Map', href: `${UI_ROUTES.VEHICLE_MANAGEMENT}?view=map` },
                              { type: 'link' as const, text: 'Drivers', href: '/drivers' },
                            ],
                          },
                          { type: 'divider' as const },
                          { type: 'link' as const, text: 'Settings', href: UI_ROUTES.SETTINGS },
                        ]
                      : [
                          // Fleet Intelligence overview, the landing page. Same gate as the
                          // Fleet Intelligence sections below, whose screens its tiles link to.
                          ...(showsFleetIntelligence(role) ? [
                            { type: 'link' as const, text: 'Overview', href: UI_ROUTES.FI_OVERVIEW },
                          ] : []),
                          {
                            type: 'section' as const,
                            text: 'Operations',
                            items: [
                              { type: 'link' as const, text: 'Vehicles', href: UI_ROUTES.VEHICLE_MANAGEMENT },
                              { type: 'link' as const, text: 'Vehicle Map', href: `${UI_ROUTES.VEHICLE_MANAGEMENT}?view=map` },
                              ...(showsFleetIntelligence(role) ? [
                                { type: 'link' as const, text: 'Fleets', href: UI_ROUTES.FLEET_MANAGEMENT },
                                { type: 'link' as const, text: 'Drivers', href: '/drivers' },
                                { type: 'link' as const, text: 'Service', href: UI_ROUTES.ALERTS_MAINTENANCE },
                                { type: 'link' as const, text: 'Rebalancing', href: '/fleet-rebalancing' },
                              ] : []),
                              // Agent Workspace. The route has existed at
                              // UI_ROUTES.AGENT_WORKSPACE all along but NOTHING linked to
                              // it, so the page was reachable only by typing the URL.
                              // Gated on isConnectAgent to match how CCPPanel and
                              // EscalationContextPanel are gated — an operator who cannot
                              // receive a contact has nothing to do on this screen.
                              // A connect-agent always lands in this nav branch: the
                              // dispatcher branch excludes isConnectAgent explicitly and
                              // the engineer branch requires isEngineer.
                              ...(isConnectAgent ? [
                                { type: 'link' as const, text: 'Agent Workspace', href: UI_ROUTES.AGENT_WORKSPACE },
                              ] : []),
                            ],
                          },
                          ...(showsFleetIntelligence(role) ? [
                            {
                              type: 'section' as const,
                              text: 'Data Products',
                              items: [
                                { type: 'link' as const, text: 'Subscriptions', href: '/data-products' },
                              ],
                            },
                            {
                              type: 'section' as const,
                              text: 'Cost',
                              items: [
                                { type: 'link' as const, text: 'CPM', href: '/fleet-costs' },
                                { type: 'link' as const, text: 'Charging', href: '/charging' },
                                // 'Subscriptions' under Cost intentionally hidden — it
                                // routed to SubscriptionManagement (per-vehicle telemetry
                                // tier billing) which is the legacy CMS-as-platform
                                // surface. The 3P-fleet-portal reframe puts CMS on the
                                // subscriber side; the surface is out of scope for the
                                // demo. Route stays URL-accessible for anyone with a
                                // bookmark. The visible 'Subscriptions' entry lives
                                // under Data Products above.
                              ],
                            },
                            {
                              type: 'section' as const,
                              text: 'Compliance',
                              items: [
                                { type: 'link' as const, text: 'Safety', href: UI_ROUTES.ALERTS_SAFETY },
                                { type: 'link' as const, text: 'Recalls & Coverage', href: '/warranty' },
                                { type: 'link' as const, text: 'PM Compliance', href: UI_ROUTES.PM_COMPLIANCE },
                              ],
                            },
                            {
                              type: 'section' as const,
                              text: 'Assets',
                              items: [
                                { type: 'link' as const, text: 'Lifecycle', href: '/fleet-intelligence/lifecycle' },
                              ],
                            },
                          ] : []),
                          // ─── Setup — infrastructure the operator manages once ────
                          //
                          // Catalog lives here rather than under Data Products because
                          // registering a producer is a one-time technical setup, not
                          // the day-to-day interaction. Fleet operators subscribe more
                          // often than they add new producers.
                          ...(showsFleetIntelligence(role) ? [
                            {
                              type: 'section' as const,
                              text: 'Setup',
                              items: [
                                { type: 'link' as const, text: 'Data Source Catalog', href: '/data-products/catalog' },
                              ],
                            },
                          ] : []),
                          ...(isAdmin ? [
                            { type: 'divider' as const },
                            { type: 'link' as const, text: 'User Management', href: '/admin/users' },
                            { type: 'link' as const, text: 'Simulation', href: UI_ROUTES.FLEET_SIMULATION },
                            { type: 'link' as const, text: 'System Monitoring', href: '/system-monitoring' },
                          ] : []),
                          // Final divider before Settings is unconditional —
                          // guaranteed one HR between the last content section
                          // and Settings, no matter which conditional branches
                          // above rendered. Previously we also emitted an admin
                          // → engineer → connect-agent chain of conditional
                          // dividers here that could double up (two HRs in a
                          // row) or trail nothing (a divider with no items
                          // after it, if only the engineer branch fired). All
                          // three of those blocks are gone.
                          { type: 'divider' as const },
                          { type: 'link' as const, text: 'Settings', href: UI_ROUTES.SETTINGS },
                        ]
                  }
                  />
              }
              content={
                <ContentLayout
                  data-testid="page-content-layout"
                  headerVariant="high-contrast"
                  // A screen whose first block is a bare tab strip can't overlap
                  // the band, so those screens start below it instead.
                  disableOverlap={isNoOverlapRoute(location.pathname)}
                  header={
                    <VehicleAwareContentHeader
                      vehicleIdFromPath={vehicleIdFromPath}
                      tripIdFromPath={tripIdFromPath}
                      driverIdFromPath={driverIdFromPath}
                      staticTitle={config?.title ?? null}
                      staticDescription={config?.description ?? null}
                      headerActions={headerActions}
                      onHelpClick={onHelpClick}
                    />
                  }
                >
                  <ProtectedRoute isDemoMode={isLocalDemo}>
                    <DealerPersonaBanner />
                    <Routes>
                    <Route path={UI_ROUTES.ROOT} element={<RootRedirect />} />
                    <Route
                      path={UI_ROUTES.FLEET_MANAGEMENT}
                      element={
                        <FleetManagementView />
                      }
                    />
                    <Route
                      path="/fleets/management/:fleetId"
                      element={<FleetDetailsWrapper />}
                    />
                    <Route
                      path={UI_ROUTES.FLEET_VEHICLES_MAP}
                      element={<FleetVehiclesMapView />}
                    />
                    <Route
                      path={UI_ROUTES.FLEET_SIMULATION}
                      element={<FleetSimulationView />}
                    />
                    <Route
                      path={UI_ROUTES.FLEET_CREATE}
                      element={<CreateFleetPage />}
                    />
                    <Route
                      path={UI_ROUTES.FLEET_EDIT}
                      element={<EditFleetPage />}
                    />
                    <Route
                      path={UI_ROUTES.VEHICLE_MANAGEMENT}
                      element={<VehicleManagementView />}
                    />
                    <Route
                      path="/vehicles/management/:vehicleId"
                      element={<VehicleDetailView />}
                    />
                    <Route
                      path={UI_ROUTES.VEHICLE_CREATE}
                      element={<CreateVehiclePage />}
                    />
                    <Route
                      path={UI_ROUTES.VEHICLE_EDIT}
                      element={<EditVehiclePage />}
                    />
                    <Route
                      path="/vehicles/management/:vehicleId/trips/:tripId"
                      element={<TripDetailView />}
                    />
                    <Route
                      path={UI_ROUTES.ALERTS_SAFETY}
                      element={<SafetyAlertsPage />}
                    />
                    <Route
                      path={UI_ROUTES.ALERTS_MAINTENANCE}
                      element={<ServiceDashboard />}
                    />
                    <Route
                      path={UI_ROUTES.SETTINGS}
                      element={<SettingsView />}
                    />
                    <Route
                      path={UI_ROUTES.PROFILE}
                      element={<ProfilePage />}
                    />
                    
                    {/* New Navigation Routes */}
                    <Route path="/drivers" element={<DriversView />} />
                    <Route path="/drivers/:driverId" element={<DriverDetailView />} />
                    <Route path="/charging" element={<ChargingView />} />
                    <Route path="/warranty" element={<WarrantyPage />} />
                    <Route path="/recall-warranty" element={<WarrantyPage />} />
                    <Route path="/fleet-costs" element={<FleetCostDashboard />} />
                    {/* Fleet Intelligence — overview, the landing page (spec 2026-10-01-fi-overview-dashboard). */}
                    <Route path={UI_ROUTES.FI_OVERVIEW} element={<FleetIntelligenceOverview />} />
                    {/* Fleet Intelligence — Lifecycle (spec 2026-09-14-cms-fleet-lifecycle-view) */}
                    <Route path="/fleet-intelligence/lifecycle" element={<LifecycleView />} />
                    {/* Fleet Intelligence — Agent Activity (spec 2026-10-29-fi-agent-activity-paging D4) */}
                    <Route path={ACTIVITY_ROUTE} element={<AgentActivityPage />} />
                    {/* Fleet Intelligence — PM Compliance (T4.2 / T5.4) */}
                    <Route path={UI_ROUTES.PM_COMPLIANCE} element={<PmComplianceView />} />
                    <Route path="/fleet-costs/actions" element={<ActionQueue />} />
                    <Route path="/vehicles/:vehicleId/costs" element={<VehicleCostTab />} />
                    <Route path="/fleet-rebalancing" element={<FleetRebalancingDashboard />} />
                    <Route path="/fleet-rebalancing/actions" element={<RebalanceActionQueue />} />
                    <Route path={UI_ROUTES.DATA_PROCESSING} element={
                      <ProtectedRoute isDemoMode={isLocalDemo} requiredGroups={['platform-admin', 'product-engineer']}>
                        <DataProcessingView />
                      </ProtectedRoute>
                    } />
                    
                    {/* Agent Workspace */}
                    <Route path={UI_ROUTES.AGENT_WORKSPACE} element={
                      <ProtectedRoute isDemoMode={isLocalDemo} requiredGroups={[USER_GROUPS.AGENT, USER_GROUPS.CONNECT_AGENT, USER_GROUPS.ADMIN]}>
                        <AgentWorkspace />
                      </ProtectedRoute>
                    } />
                    {/* Device Management Routes */}
                    <Route path="/devices/overview" element={<DeviceStatusOverview />} />
                    <Route path="/devices/connections" element={<DeviceClientList />} />
                    <Route path="/devices/retain-messages" element={<DeviceRetainMessageList />} />
                    <Route path="/devices/rules" element={<DeviceRuleList />} />
                    <Route path="/devices/logs" element={<DeviceLogTrace />} />
                    
                    {/* Admin-only Routes */}
                    <Route path="/admin/users" element={
                      <ProtectedRoute isDemoMode={isLocalDemo} requiredGroups={['platform-admin']}>
                        <UserManagement />
                      </ProtectedRoute>
                    } />
                    <Route path="/system-monitoring" element={
                      <ProtectedRoute isDemoMode={isLocalDemo} requiredGroups={['platform-admin']}>
                        <SystemMonitoringView />
                      </ProtectedRoute>
                    } />
                    <Route path="/analytics" element={
                      <ProtectedRoute isDemoMode={isLocalDemo} requiredGroups={['platform-admin']}>
                        <AnalyticsView />
                      </ProtectedRoute>
                    } />
                    <Route path="/subscriptions" element={<SubscriptionManagement />} />
                    
                    {/* Data Collection Routes */}
                    <Route path="/signal-catalog" element={<DataProcessingView />} />
                    <Route path="/vehicle-models" element={<VehicleModelsView />} />

                    {/* Data Products — subscriber view (UI stub w/ mock data) */}
                    <Route path="/data-products" element={<SubscriptionsListPage />} />
                    <Route path="/data-products/catalog" element={<CatalogListPage />} />
                    <Route path="/data-products/catalog/:productId" element={<CatalogDetailPage />} />
                    <Route path="/data-products/:id" element={<SubscriptionDetailPage />} />

                    <Route path="*" element={<NotFound />} />
                    
                    {/* Agent Workspace */}
                    <Route path={UI_ROUTES.AGENT_WORKSPACE} element={
                      <ProtectedRoute isDemoMode={isLocalDemo} requiredGroups={[USER_GROUPS.AGENT, USER_GROUPS.CONNECT_AGENT, USER_GROUPS.ADMIN]}>
                        <AgentWorkspace />
                      </ProtectedRoute>
                    } />
                    {/* Device Management Routes */}
                    <Route
                      path={UI_ROUTES.IOT_STATUS_OVERVIEW}
                      element={<DeviceStatusOverview />}
                    />
                    <Route
                      path={UI_ROUTES.IOT_CLIENT_LIST}
                      element={<DeviceClientList />}
                    />
                    <Route
                      path={UI_ROUTES.IOT_RETAIN_MESSAGE_LIST}
                      element={<DeviceRetainMessageList />}
                    />
                    <Route
                      path={UI_ROUTES.IOT_RULE_LIST}
                      element={<DeviceRuleList />}
                    />
                    <Route
                      path={UI_ROUTES.IOT_LOG_TRACE}
                      element={<DeviceLogTrace />}
                    />
                    
                    {/* Vehicle Analytics Routes */}
                    <Route
                      path={UI_ROUTES.DRIVER_BEHAVIOR}
                      element={<DriverBehaviorView />}
                    />
                    <Route
                      path={UI_ROUTES.GEOFENCE_EVENTS}
                      element={<GeofenceEventsView />}
                    />

                  </Routes>
                </ProtectedRoute>
                </ContentLayout>
              }
            />
          </I18nProvider>
        ) : auth.isLoading ? (
          <>
            <Spinner size="large" />
            <div>Authenticating...</div>
          </>
        ) : auth.error ? (
          <div>
            <Alert
              statusIconAriaLabel="Error"
              type="error"
              header="Authentication Error"
              action={{
                children: 'Retry',
                onClick: () => {
                  auth.clearError();
                  auth.login();
                }
              }}
            >
              {auth.error}
            </Alert>
          </div>
        ) : (
          <div>
            <Alert
              statusIconAriaLabel="Info"
              type="info"
              header="Authentication Required"
              action={{
                children: 'Sign In',
                onClick: auth.login
              }}
            >
              Please sign in to access the Connected Mobility Fleet Management Console.
            </Alert>
          </div>
        )}

        {/* Device Farm iOS Viewer Button — only on vehicle detail, platform-admin only */}
        {isAdmin && location.pathname.startsWith('/vehicles/management/') && location.pathname !== '/vehicles/management' && (() => {
          // Extract vehicleId from path e.g. /vehicles/management/MRDN0000000000001
          const vehicleIdFromPath = location.pathname.replace('/vehicles/management/', '').split('/')[0];
          return (
            <>
              <div style={{
                position: 'fixed',
                bottom: '100px',
                right: '24px',
                zIndex: 1000,
                width: '60px',
                height: '60px',
                borderRadius: '50%',
                boxShadow: '0 4px 12px rgba(0,0,0,0.15)',
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'center',
                backgroundColor: '#037F0C',
              }}>
                <Button
                  variant="primary"
                  iconName="multiscreen"
                  onClick={() => setDeviceFarmOpen(v => !v)}
                  ariaLabel="Toggle iOS App Viewer"
                />
              </div>

              {/* Mount only when open — no pre-warm for now until core flow is verified.
                  Tall panel left of the FAB column so the phone can use most of the
                  viewport height; the viewer scales the screen to fit it. */}
              {deviceFarmOpen && (
                <div style={{
                  position: 'fixed',
                  top: '72px',
                  bottom: '24px',
                  right: '100px',
                  width: 'min(560px, calc(100vw - 124px))',
                  overflowY: 'auto',
                  backgroundColor: 'white',
                  borderRadius: '12px',
                  boxShadow: '0 8px 32px rgba(0,0,0,0.2)',
                  zIndex: 1001,
                  border: '1px solid #e0e0e0',
                  padding: '16px',
                }}>
                  <DeviceFarmViewer
                    vehicleId={vehicleIdFromPath}
                    onClose={() => setDeviceFarmOpen(false)}
                    getAuthHeaders={auth.getAuthHeaders}
                    autoStart={false}
                  />
                </div>
              )}
            </>
          );
        })()}

        {/* Floating Chat Button */}
        <div style={{
          position: 'fixed',
          bottom: '24px',
          right: '24px',
          zIndex: 1000,
          width: '60px',
          height: '60px',
          borderRadius: '50%',
          boxShadow: '0 4px 12px rgba(0,0,0,0.15)',
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'center',
          backgroundColor: '#0073bb'
        }}>
          <Button
            variant="primary"
            iconName="contact"
            onClick={toggleChatModal}
            ariaLabel="Toggle Chat Assistant"
          />
        </div>

        {/* Chat Modal */}
        {chatModalOpen && (
          <div style={{
            position: 'fixed',
            bottom: '100px',
            right: '24px',
            width: '600px',
            height: '650px',
            backgroundColor: 'white',
            borderRadius: '12px',
            boxShadow: '0 8px 32px rgba(0,0,0,0.2)',
            zIndex: 1001,
            border: '1px solid #e0e0e0',
            padding: '16px',
            display: 'flex',
            flexDirection: 'column',
            transform: chatModalAnimating ? 'scale(1) translateY(0)' : 'scale(0.8) translateY(20px)',
            opacity: chatModalAnimating ? 1 : 0,
            transition: 'all 0.2s ease-out',
            transformOrigin: 'bottom right'
          }}>
            <ChatAgentWithVin onClose={closeChatModal} initialPrompt={chatSeedPrompt} personaId={chatSeedPersona} />
          </div>
        )}
        </FleetFilterProvider>
        </VehicleProvider>
      </HomeContextProvider>
      
      {/* Amazon Connect CCP (agent soft-phone widget).
       *   - Gated on isConnectAgent (Cognito group connect-agent or agent) and on
       *     isAuthenticated, via showCcpPanel.
       *   - Mounting it does NOT start Connect. The CCP starts only after the
       *     agent opts in (clicking the offline pill, or opening Agent Workspace),
       *     because initCCP opens the Connect login popup. See ConnectContext.tsx
       *     and issues/2026-09-24-connect-login-popup-on-every-page-load/.
       *   - Navigates the router to the escalated vehicle's detail page when
       *     the agent clicks Accept on a VSA contact. Screen-pop is the
       *     whole point of embedding the CCP here. */}
      {showCcpPanel && (
        <CCPPanel
          onEscalationAccepted={(contact: ActiveConnectContact) => {
            // Agent Workspace already renders the vehicle context for the
            // active contact itself (HandoverContextPanel + VehicleDetailView),
            // so navigating would eject the agent from the very screen they
            // chose to work escalations from, mid-contact. Stay put and let the
            // workspace react to the contact it is already tracking via
            // ConnectCCP's subscribers.
            if (location.pathname === UI_ROUTES.AGENT_WORKSPACE) {
              console.info(
                "[App] Escalation accepted on Agent Workspace — staying put; the workspace renders its own vehicle context",
              );
              return;
            }
            if (contact.vehicleId) {
              console.info(
                `[App] Escalation accepted — navigating to vehicle ${contact.vehicleId}`,
              );
              navigate(`/vehicles/management/${contact.vehicleId}`);
            } else {
              // No vehicleId attribute — probably a non-VSA contact routed
              // through the same queue, or the Lambda didn't set the
              // attribute. Leave the agent where they are.
              console.warn(
                "[App] Escalation accepted but no vehicleId attribute on contact",
                contact,
              );
            }
          }}
        />
      )}

      {/* Escalation context sidebar. Renders to the right of the vehicle
       *   detail content when an active Connect contact exists. Gated on
       *   isConnectAgent — only agents who can actually accept contacts
       *   (i.e., Kevin) need this panel; fleet managers/operators don't.
       *   The panel handles its own visibility (renders null when no active
       *   contact) but without the gate it would mount the context hook
       *   for users who can never populate it. */}
      {auth.isAuthenticated && isConnectAgent && <EscalationContextPanel />}
      </ConnectProvider>
    </>
  );
}

export default App;
