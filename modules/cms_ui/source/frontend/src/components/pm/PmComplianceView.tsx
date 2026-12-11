// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * PM Compliance page (AVX spec 2026-10-05 fi-fleet-health-stage-d, D6/D17).
 *
 *   - PmComplianceRollup: the KPI band, first so it overlaps the page header
 *   - PmScheduleList: each vehicle's status per task, with "Mark done"
 *   - PmPlanList / PmScheduleForm: the fleet's plans, created and edited here
 *
 * Everything follows the top-nav fleet picker. With "All fleets" the status reads every
 * fleet in scope and the plans panel asks for one fleet.
 */

import React, { useState } from "react";
import { Alert, SpaceBetween } from "@cloudscape-design/components";
import { PmComplianceRollup } from "./PmComplianceRollup";
import { PmScheduleList } from "./PmScheduleList";
import { PmScheduleForm } from "./PmScheduleForm";
import { PmPlanList } from "./PmPlanList";
import type { PmPlanRow } from "./types";
import { useFleetFilter } from "../fleet-filter/FleetFilter";
import { ALL_FLEETS_ID } from "../fleet-picker/useFleetSelection";
import { useUserRole } from "../../auth/useUserRole";
import { canDecideQueue } from "../fleet-intelligence/action-queue/labels";

const PmComplianceView: React.FC = () => {
  // The picker resolves a scoped caller to one of their own fleets, and to '' when
  // they hold none (issues/2026-10-01-cms-ig-capture-defects/).
  const { selectedFleetId } = useFleetFilter();
  const noFleets = selectedFleetId === "";
  const fleetId = selectedFleetId && selectedFleetId !== ALL_FLEETS_ID ? selectedFleetId : "";
  // Plan writes are fleet-operator or platform-admin (pm_plans._may_write), the same
  // roles that decide queue items.
  const canWrite = canDecideQueue(useUserRole());
  const [editing, setEditing] = useState<PmPlanRow | "new" | null>(null);
  const [reloadKey, setReloadKey] = useState(0);
  const [saved, setSaved] = useState<string | null>(null);

  if (noFleets) {
    return (
      <Alert type="info" header="No fleet assigned">
        Your account isn't assigned to a fleet, so there are no maintenance plans to show.
      </Alert>
    );
  }

  return (
    <SpaceBetween size="l">
      <PmComplianceRollup key={`rollup:${fleetId}`} fleetId={fleetId} />
      <PmScheduleList key={`list:${fleetId}`} fleetId={fleetId} canRecord={canWrite} />
      {saved && (
        <Alert type="success" dismissible onDismiss={() => setSaved(null)} data-testid="pm-plan-saved">{saved}</Alert>
      )}
      {editing !== null && fleetId && (
        <PmScheduleForm
          fleetId={fleetId}
          plan={editing === "new" ? undefined : editing}
          onSave={() => {
            setEditing(null);
            setReloadKey((k) => k + 1);
            setSaved("Plan saved. Each vehicle's status changes once the service data next refreshes.");
          }}
          onCancel={() => setEditing(null)}
        />
      )}
      <PmPlanList
        key={`plans:${fleetId}`}
        fleetId={fleetId}
        canEdit={canWrite}
        reloadKey={reloadKey}
        onCreate={() => setEditing("new")}
        onEdit={(p) => setEditing(p)}
      />
    </SpaceBetween>
  );
};

export default PmComplianceView;
