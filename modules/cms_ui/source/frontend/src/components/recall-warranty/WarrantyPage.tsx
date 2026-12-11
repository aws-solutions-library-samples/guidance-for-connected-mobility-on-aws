// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React, { useState, useEffect } from "react";
import { useSearchParams } from "react-router-dom";
import { Container, SpaceBetween, Spinner, Tabs } from "@cloudscape-design/components";
import { useFleetFilter } from "../fleet-filter/FleetFilter";
import { ALL_FLEETS_ID } from "../fleet-picker/useFleetSelection";
import { fetchRecalls, fetchWarrantyClaims } from "./recallApi";
import { getApiEndpoint } from "../../config/api";
import { authFetch } from "../../utils/authFetch";
import RecallsTab from "./RecallsTab";
import WarrantyTab from "./WarrantyTab";
import RecallActionQueue from "./RecallActionQueue";

const TAB_IDS = ["recalls", "warranty", "recommendations"] as const;
type TabId = (typeof TAB_IDS)[number];
const isTabId = (v: string | null): v is TabId =>
  v !== null && (TAB_IDS as readonly string[]).includes(v);

/** Count pending, non-informational recall queue items per recall.item.campaign_id. */
function countAwaitingByCampaign(queueBody: unknown): Map<string, number> | null {
  const b = queueBody as Record<string, unknown> | null;
  if (!b || !Array.isArray(b.items)) return null;
  // agent_never_ran is a complete read with nothing matching: every campaign's count is 0
  // (issue 2026-10-24-fi-queue-incomplete-carshare, D5).
  const qs = b.queueState;
  if (qs !== "data" && qs !== "empty" && qs !== "agent_never_ran") return null;
  const counts = new Map<string, number>();
  for (const raw of b.items as unknown[]) {
    const item = raw as Record<string, unknown>;
    if (item.queueStatus !== "pending" || item.informational) continue;
    const ev = (item.evidence as unknown[] | undefined)?.find(
      (e) => (e as Record<string, unknown>).kind === "recall.item"
    ) as Record<string, unknown> | undefined;
    const val = ev?.value as Record<string, unknown> | undefined;
    if (typeof val?.campaign_id !== "string") continue;
    counts.set(val.campaign_id, (counts.get(val.campaign_id) ?? 0) + 1);
  }
  return counts;
}

const WarrantyPage: React.FC = () => {
  const [searchParams, setSearchParams] = useSearchParams();
  const requested = searchParams.get("tab");
  const activeTabId: TabId = isTabId(requested) ? requested : "recalls";

  const selectTab = (id: string) => {
    const next = new URLSearchParams(searchParams);
    if (id === "recalls") next.delete("tab"); else next.set("tab", id);
    setSearchParams(next, { replace: true });
  };

  const { selectedFleetId } = useFleetFilter();
  const fleetId = selectedFleetId && selectedFleetId !== ALL_FLEETS_ID ? selectedFleetId : undefined;

  const [recallsData, setRecallsData] = useState<any>(null);
  const [warrantyData, setWarrantyData] = useState<any>(null);
  const [awaitingMap, setAwaitingMap] = useState<Map<string, number> | null | undefined>(undefined);
  // Each data source tracks its own loading state so tabs render independently.
  // The Recalls tab waits for both recalls and /actions (awaitingMap enrichment).
  // The Warranty tab waits only for warranty claims.
  // The Recommendations tab has no page-level data dependency.
  const [recallsLoading, setRecallsLoading] = useState(true);
  const [warrantyLoading, setWarrantyLoading] = useState(true);
  const [actionsLoading, setActionsLoading] = useState(true);

  useEffect(() => {
    // ignore is set to true in the cleanup function so that responses arriving after
    // fleetId has changed (or the component unmounts) are silently dropped and do not
    // overwrite the current fleet's data.
    let ignore = false;

    setRecallsLoading(true);
    setWarrantyLoading(true);
    setActionsLoading(true);

    const base = getApiEndpoint().replace(/\/$/, "");
    // Only what the counts need: pending recall items (issue 2026-10-24-fi-queue-incomplete-carshare,
    // D4). The whole queue is too large for one answer for the biggest fleets.
    const params = new URLSearchParams({ feature: "recall", status: "pending" });
    if (fleetId != null) params.set("fleetId", fleetId);
    const qs = `?${params.toString()}`;

    // Recalls data — independent of warranty claims.
    fetchRecalls(fleetId)
      .then((r) => { if (!ignore) setRecallsData(r); })
      .catch(() => { if (!ignore) setRecallsData(null); })
      .finally(() => { if (!ignore) setRecallsLoading(false); });

    // Warranty claims — independent of recalls and /actions.
    fetchWarrantyClaims(fleetId)
      .then((w) => { if (!ignore) setWarrantyData(w); })
      .catch(() => { if (!ignore) setWarrantyData(null); })
      .finally(() => { if (!ignore) setWarrantyLoading(false); });

    // Queue actions for recall awaiting-decision counts — independent of warranty claims.
    authFetch(`${base}/api/v1/fleet-intelligence/actions${qs}`)
      .then((r) => r.ok ? r.json() : null)
      .catch(() => null)
      .then((q) => { if (!ignore) setAwaitingMap(q != null ? countAwaitingByCampaign(q) : null); })
      .finally(() => { if (!ignore) setActionsLoading(false); });

    return () => { ignore = true; };
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [fleetId]);

  // Recalls tab is ready when its own data and the /actions enrichment have both settled.
  const recallsReady = !recallsLoading && !actionsLoading;
  // Warranty tab is ready when only its own data has settled.
  const warrantyReady = !warrantyLoading;

  // Enrich campaigns with per-campaign awaiting_decision from the queue
  const enrichedRecalls = recallsData?.available === true ? {
    ...recallsData,
    campaigns: (recallsData.campaigns ?? []).map((c: any) => ({
      ...c,
      awaiting_decision: awaitingMap != null ? (awaitingMap.get(c.campaign_id) ?? 0) : null,
    })),
  } : recallsData;

  // The tab strip sits in a Container, as on the Service page: whatever a page renders first
  // overlaps the bottom of the dark page header by design, so bare tab labels there were hard
  // to read (issue 2026-10-13-recalls-coverage-tabs-overlap-page-header). Keep it first.
  return (
    <SpaceBetween size="l">
      <Container data-testid="recalls-coverage-tabs-container">
        <Tabs
          activeTabId={activeTabId}
          onChange={({ detail }) => selectTab(detail.activeTabId)}
          tabs={[
            {
              label: "Recalls", id: "recalls",
              content: recallsReady
                ? <RecallsTab
                    data={enrichedRecalls ?? { available: false, campaigns: [] }}
                    fleetId={fleetId ?? ""} />
                : <Spinner size="large" />,
            },
            {
              label: "Warranty", id: "warranty",
              content: warrantyReady
                ? <WarrantyTab
                    data={warrantyData ?? { available: false, claims: [] }}
                    fleetId={fleetId ?? ""} />
                : <Spinner size="large" />,
            },
            { label: "Recommendations", id: "recommendations", content: <RecallActionQueue /> },
          ]}
        />
      </Container>
    </SpaceBetween>
  );
};

export default WarrantyPage;
