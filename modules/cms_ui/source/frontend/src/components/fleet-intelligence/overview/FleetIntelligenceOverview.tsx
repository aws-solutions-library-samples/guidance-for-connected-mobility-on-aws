// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Fleet Intelligence overview — the portal's landing page.
// PRD: ~/.kiro/portfolio/initiatives/2026-10-01-fi-overview-dashboard/prd.md
// Spec: .kiro/specs/2026-10-01-fi-overview-dashboard/spec.md
//
// A band of four headline KPIs with charts, then seven tiles, top to bottom:
// Action Queue summary, safety recalls, cost, utilization, warranty recovery,
// lifecycle, agent activity. Each tile reads
// one source from OVERVIEW_SOURCES through the tile contract and links to its
// full screen. The page follows the ambient fleet filter.

import React, { useCallback, useMemo, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import { Box, Button, SpaceBetween, StatusIndicator, Table } from "@cloudscape-design/components";
import { useFleetFilter, type FleetListState } from "../../fleet-filter/FleetFilter";
import { ALL_FLEETS_ID } from "../../fleet-picker/useFleetSelection";
import { AgentActivityList } from "../../tco/AgentActivityFeed";
import { canDecideQueue, groupFaultCodesLine, namesHave } from "../action-queue/labels";
import { useUserRole } from "../../../auth/useUserRole";
import { tileMemberIds, withGroup, withVin, type TileApprovalOutcome } from "./tileApprove";
import { TileApproveModal } from "./TileApproveModal";
import { FieldUnavailable, Kpi, KpiRow, OverviewTile, RouteLink, Support } from "./OverviewTile";
import { OverviewKpiBand } from "./OverviewKpiBand";
import {
  BASELINE_UNAVAILABLE,
  costDelta,
  countsFromItems,
  fmtCount,
  fmtCpm,
  fmtUsd,
  fmtUsdCompact,
  NO_COST_DATA,
  targetText,
} from "./overviewFormat";
import { OVERVIEW_SOURCES, type OverviewSources } from "./overviewSources";
import { useTileSource, type OverviewScope } from "./useTileSource";
import { formatWhen, isIsoTimestamp, type TileSource } from "./tileContract";
import {
  FEATURE_ROUTE,
  PRIORITY_ORDER,
  RECALLS_RECOMMENDATIONS_ROUTE,
  SCREEN_ROUTES,
  ACTIVITY_ROUTE,
  type ActionQueueData,
  type ActivityFeedData,
  type CostData,
  type CostOutlier,
  type Feature,
  type FleetUtilizationData,
  type LifecycleTileData,
  type Priority,
  type QueueItem,
  type RecallData,
  type TileGroup,
  type UtilizationData,
  type WarrantyData,
  isByFleet,
} from "./overviewTypes";

const PRIORITY_INDICATOR: Record<Priority, "error" | "warning" | "info" | "stopped"> = {
  Critical: "error",
  High: "warning",
  Medium: "info",
  Low: "stopped",
};

// Formatters are shared with the KPI band (overviewFormat.ts). fmtUsd is re-exported for tests.
export { fmtUsd } from "./overviewFormat";

/** The four Action Queue screens: the tile's header links, and where its cut list continues. */
export const QUEUE_SCREENS: { text: string; href: string; features: Feature[] }[] = [
  { text: "Cost actions", href: FEATURE_ROUTE.cost, features: ["cost"] },
  { text: "Rebalancing actions", href: FEATURE_ROUTE.rebalancing, features: ["rebalancing"] },
  { text: "Recall & warranty actions", href: FEATURE_ROUTE.recall, features: ["recall", "warranty"] },
  { text: "Fleet health actions", href: FEATURE_ROUTE["fleet-health"], features: ["fleet-health"] },
];

const InQueue: React.FC<{ count: number | null; notApplicable?: boolean }> = ({ count, notApplicable }) => (
  <Support>
    In the Action Queue:{" "}
    {notApplicable
      ? "Not applicable for this fleet type"
      : count === null
      ? <FieldUnavailable />
      : <b>{fmtCount(count)}</b>}
  </Support>
);

// ─── Tile bodies ───────────────────────────────────────────────────────────

/** A group row's size as the screen's group card words it: vehicles, or recommendations for move pairs. */
function groupSizeLabel(g: TileGroup): string {
  if (g.type === "move_pair") return `${fmtCount(g.count)} recommendations`;
  const n = g.vehicle_count ?? g.count;
  return `${fmtCount(n)} vehicle${n === 1 ? "" : "s"}`;
}

const ActionQueueBody: React.FC<{ data: ActionQueueData; onApproved: () => void }> = ({ data, onApproved }) => {
  const { fleetList } = useFleetFilter();
  // Same gate as the Action Queue screens: viewers and guests get no checkboxes and no button.
  const canDecide = canDecideQueue(useUserRole());

  const [selectedItems, setSelectedItems] = useState<QueueItem[]>([]);
  const [modalVisible, setModalVisible] = useState(false);
  const [modalRows, setModalRows] = useState<QueueItem[]>([]);
  const [modalKey, setModalKey] = useState(0);
  // Findings approved from this tile so far (a finding id is never re-used).
  const approvedSoFar = useRef<Set<string>>(new Set());

  const items = [...data.items].sort(
    (a, b) => PRIORITY_ORDER.indexOf(a.priority) - PRIORITY_ORDER.indexOf(b.priority),
  );

  // After a re-read, a selected row may be gone (decided elsewhere) or no longer approvable:
  // count, show and approve only rows that are on the tile now, as their current objects.
  const selectedIds = new Set(selectedItems.map((r) => r.id));
  const selectedShown = canDecide ? items.filter((i) => selectedIds.has(i.id) && i.tile_approvable === true) : [];

  /** Resolves a fleet_id to its display name using the picker's list. */
  const getFleetLabel = useCallback((fleet_id: string | null | undefined): string => {
    if (!fleet_id) return "—";
    if (fleetList?.status === "loaded") {
      const found = fleetList.fleets.find((f) => f.id === fleet_id);
      if (found) return found.name;
    }
    return fleet_id;
  }, [fleetList]);

  const handleOpenModal = useCallback(() => {
    // The modal works on the rows selected now (decisions.md 2026-10-30 ~15:35Z item 2).
    setModalRows(selectedShown);
    setModalKey((k) => k + 1);
    setModalVisible(true);
  }, [selectedShown]);

  const handleCancel = useCallback(() => setModalVisible(false), []);
  const handleClose = useCallback(() => setModalVisible(false), []);

  const handleRunComplete = useCallback((runOutcomes: Map<string, TileApprovalOutcome>) => {
    const approvedIds = new Set<string>(
      [...runOutcomes.entries()]
        .filter(([, o]) => o.status === "approved")
        .map(([id]) => id),
    );
    // A 200 that AVX blocked or refused also changed the item (it left the queue), so re-read then too;
    // a request that failed outright changed nothing.
    const answered = [...runOutcomes.values()].some((o) => o.status === "failed" && o.answered === true);
    // A row leaves the selection once every finding it stands for is approved (a group row: all members),
    // counting approvals from every run, so a group finished by a Retry leaves too (review cycle 1).
    approvedSoFar.current = new Set([...approvedSoFar.current, ...approvedIds]);
    if (approvedIds.size > 0) {
      setSelectedItems((prev) => prev.filter((r) => !tileMemberIds(r).every((id) => approvedSoFar.current.has(id))));
    }
    if (approvedIds.size > 0 || answered) onApproved();
  }, [onApproved]);

  // From the route's summary when it sent one (the table then holds only the top items),
  // else counted from the items (issue 2026-10-24-fi-queue-incomplete-carshare, D6/D7).
  const counts = data.counts ?? countsFromItems(items);
  // Recommendations the rows stand for: a group row counts its members (spec 2026-11-02-fi-tile-groups).
  const covered = items.reduce((n, i) => n + (i.group ? i.group.count : 1), 0);
  const hasGroupRows = items.some((i) => i.group);
  // What "Approve selected (n)" approves: each selected row's findings.
  const selectedCount = selectedShown.reduce((n, r) => n + tileMemberIds(r).length, 0);
  const needsYou = counts.needs_you;
  const agents = counts.agents;
  const notRun = data.not_run ?? [];
  if (counts.pending === 0 && notRun.length > 0) {
    // Nothing pending because the agents that would recommend have never run: not "Nothing pending".
    return (
      <div data-testid="aq-not-run">
        <StatusIndicator type="info">{`${namesHave(notRun)} not run yet, so nothing from them is waiting.`}</StatusIndicator>
      </div>
    );
  }
  return (
    <SpaceBetween size="l">
      {notRun.length > 0 && (
        <Support>
          <span data-testid="aq-not-run-note">{`Not run yet: ${notRun.join(", ")}.`}</span>
        </Support>
      )}
      <KpiRow columns={4}>
        <Kpi
          testId="aq-pending"
          label="Pending"
          value={fmtCount(counts.pending)}
          support={<Support>{agents === 0 ? "Nothing pending" : `From ${fmtCount(agents)} ${agents === 1 ? "agent" : "agents"}`}</Support>}
        />
        <Kpi
          testId="aq-needs-you"
          label="Needs you"
          value={fmtCount(needsYou)}
          support={
            needsYou > 0 ? (
              <StatusIndicator type="warning">No rule may approve these</StatusIndicator>
            ) : (
              <StatusIndicator type="success">Nothing needs you</StatusIndicator>
            )
          }
        />
        <Kpi testId="aq-savings" label="Est. savings" value={fmtUsd(counts.savings_usd)} support={<Support>Cost and rebalancing</Support>} />
        <Kpi testId="aq-recovery" label="Est. recovery" value={fmtUsd(counts.recovery_usd)} support={<Support>Warranty claims</Support>} />
      </KpiRow>
      <KpiRow columns={4}>
        {PRIORITY_ORDER.map((p) => {
          const { count, value_usd: value } = counts.by_priority[p];
          return (
            <div key={p} data-testid={`aq-group-${p}`}>
              <StatusIndicator type={PRIORITY_INDICATOR[p]}>
                {p}: {fmtCount(count)}
              </StatusIndicator>
              <Support>{value > 0 ? `${fmtUsd(value)} est. value` : "No dollar value"}</Support>
            </div>
          );
        })}
      </KpiRow>
      {covered < counts.pending && (
        <Support>
          {/* The tile lists only the top items; each Action Queue screen lists its own share,
              page by page (user, 2026-10-29: name the four screens with their counts). */}
          <span data-testid="aq-top-note">
            {hasGroupRows
              ? `Showing the ${fmtCount(covered)} highest-priority of ${fmtCount(counts.pending)} in ${fmtCount(items.length)} ${items.length === 1 ? "row" : "rows"}. By screen: `
              : `Showing the ${fmtCount(items.length)} highest-priority of ${fmtCount(counts.pending)}. By screen: `}
            {QUEUE_SCREENS.map((s, n) => (
              <React.Fragment key={s.text}>
                {n > 0 && ", "}
                <RouteLink href={s.href}>
                  {counts.by_feature
                    ? `${s.text} (${fmtCount(s.features.reduce((t, f) => t + (counts.by_feature?.[f] ?? 0), 0))})`
                    : s.text}
                </RouteLink>
              </React.Fragment>
            ))}
            .
          </span>
        </Support>
      )}
      <Table<QueueItem>
        variant="embedded"
        wrapLines
        items={items}
        trackBy="id"
        selectionType={canDecide ? "multi" : undefined}
        selectedItems={canDecide ? selectedShown : undefined}
        onSelectionChange={canDecide ? ({ detail }) => setSelectedItems(detail.selectedItems) : undefined}
        isItemDisabled={canDecide ? (i) => !(i.tile_approvable ?? false) : undefined}
        ariaLabels={canDecide ? {
          // No selectionGroupLabel: Cloudscape prefixes it to every row's label, which is also the hover title.
          allItemsSelectionLabel: () => "Select every approvable recommendation",
          itemSelectionLabel: (_, i) =>
            (i.tile_approvable ?? false)
              ? (i.group
                  ? [`Select ${groupSizeLabel(i.group)}: ${i.recommendation}`,
                     groupFaultCodesLine(i.group.fault_codes, i.recommendation)].filter(Boolean).join(". ")
                  : `Select ${i.vin ?? i.recommendation}`)
              : "Decide this one on its screen",
        } : undefined}
        header={canDecide ? (
          // A button only, no heading: the tile's own title names the table.
          <div style={{ display: "flex", justifyContent: "flex-end" }}>
            <Button
              data-testid="aq-approve-selected"
              disabled={selectedShown.length === 0}
              onClick={handleOpenModal}
            >
              {`Approve selected (${selectedCount})`}
            </Button>
          </div>
        ) : undefined}
        empty={<Support>No recommendations are waiting.</Support>}
        columnDefinitions={[
          {
            id: "priority",
            header: "Priority",
            width: 105,
            cell: (i) => <StatusIndicator type={PRIORITY_INDICATOR[i.priority]}>{i.priority}</StatusIndicator>,
          },
          {
            id: "vin",
            header: "VIN",
            width: 120,
            cell: (i) => {
              if (!i.group) return i.vin ?? "—";
              // A dealer's attention bookings split by fault code and their titles name none
              // (issue 2026-11-07-fi-booking-groups-mix-severities): say which codes this row is.
              const codes = groupFaultCodesLine(i.group.fault_codes, i.recommendation);
              return (
                <>
                  <span data-testid={`aq-group-size-${i.id}`}>{groupSizeLabel(i.group)}</span>
                  {codes && <Box color="text-body-secondary" fontSize="body-s" data-testid={`aq-group-codes-${i.id}`}>{codes}</Box>}
                </>
              );
            },
          },
          {
            id: "recommendation",
            header: "Recommendation",
            cell: (i) => (
              <RouteLink href={i.group ? withGroup(FEATURE_ROUTE[i.feature], i.group.token) : withVin(FEATURE_ROUTE[i.feature], i.vin)}>
                {i.recommendation}
              </RouteLink>
            ),
          },
          {
            id: "fleet",
            header: "Fleet and agent",
            width: 190,
            cell: (i) => (
              <div>
                <div>{i.group && i.group.fleet_ids.length > 1 ? `${fmtCount(i.group.fleet_ids.length)} fleets` : getFleetLabel(i.fleet_id)}</div>
                <Support>{i.agent}</Support>
              </div>
            ),
          },
          {
            id: "value",
            header: "Est. value",
            width: 130,
            cell: (i) =>
              i.estimated_value_usd === null ? "—" : `${fmtUsd(i.estimated_value_usd)} ${i.value_kind ?? ""}`.trim(),
          },
          {
            id: "confidence",
            header: "Confidence",
            width: 105,
            // confidence is the AVX label (low / medium / high), not a percentage.
            cell: (i) => i.confidence ? i.confidence.charAt(0).toUpperCase() + i.confidence.slice(1) : "—",
          },
          {
            id: "approval",
            header: "Approval",
            width: 175,
            cell: (i) =>
              i.operator_required_reason ? (
                <div>
                  <StatusIndicator type="warning">Needs you</StatusIndicator>
                  <Support>{i.operator_required_reason}</Support>
                </div>
              ) : (
                <Support>A rule can approve</Support>
              ),
          },
        ]}
      />
      <TileApproveModal
        key={modalKey}
        visible={modalVisible}
        rows={modalRows}
        getFleetLabel={getFleetLabel}
        onCancel={handleCancel}
        onClose={handleClose}
        onRunComplete={handleRunComplete}
      />
    </SpaceBetween>
  );
};


const RecallsBody: React.FC<{ data: RecallData }> = ({ data }) => (
  <SpaceBetween size="m">
    <KpiRow columns={5}>
      <Kpi testId="rc-open" label="Open recalls" value={fmtCount(data.open_recalls)} />
      <Kpi
        testId="rc-confirmed"
        label="Confirmed"
        value={fmtCount(data.confirmed)}
        support={<Support>Fault code found in service record</Support>}
      />
      <Kpi
        testId="rc-vin-only"
        label="Population"
        value={fmtCount(data.population)}
        support={<Support>In the recall's VIN range, not confirmed</Support>}
      />
      <Kpi testId="rc-completion" label="Completion" value={`${data.completion_pct}%`} support={<Support>Remedies done</Support>} />
      <Kpi
        testId="rc-grounded"
        label="Grounded"
        value={fmtCount(data.grounded_vehicles)}
        support={<Support>Off the road until remedied</Support>}
      />
    </KpiRow>
    <InQueue count={data.awaiting_decision} />
  </SpaceBetween>
);

// Sort by ratio_cohort descending (the column the overview displays), nulls last.
// ADP flags on ratio_cohort, not deviation from the fleet mean, so the display
// order should match the flagging order (call 24 / W4).
const byRatioCohort = (a: CostOutlier, b: CostOutlier): number => {
  // Treat undefined the same as null (sample data may omit ratio_cohort).
  const ra = a.ratio_cohort ?? null;
  const rb = b.ratio_cohort ?? null;
  if (ra === null && rb === null) return 0;
  if (ra === null) return 1;   // nulls last
  if (rb === null) return -1;  // nulls last
  return rb - ra;              // descending
};

const outlierDetail = (o: CostOutlier) =>
  o.model === null && o.fleet === null
    ? "Model and fleet unavailable"
    : `${o.model ?? "Model unavailable"} · ${o.fleet ?? "Fleet unavailable"}`;

const CostBody: React.FC<{ data: CostData }> = ({ data }) => {
  const delta = costDelta(data);
  const outliers = data.outliers === null ? null : [...data.outliers].sort(byRatioCohort).slice(0, 3);
  return (
    <SpaceBetween size="m">
      <KpiRow columns={2}>
        <Kpi
          testId="cost-cpm"
          label="Cost per mile"
          value={data.cost_per_mile === null ? "—" : fmtCpm(data.cost_per_mile)}
          period={data.period_label}
          support={
            data.cost_per_mile === null ? (
              <Support>{NO_COST_DATA}</Support>
            ) : data.baseline_cost_per_mile === null ? (
              <FieldUnavailable text={BASELINE_UNAVAILABLE} />
            ) : delta ? (
              <StatusIndicator type={delta.above ? "warning" : "success"}>
                {`${delta.text} (${fmtCpm(data.baseline_cost_per_mile)})`}
              </StatusIndicator>
            ) : (
              <Support>No baseline yet</Support>
            )
          }
        />
        <Kpi
          testId="cost-tco"
          label="TCO this month"
          value={data.tco_this_month_usd === null ? <FieldUnavailable /> : fmtUsdCompact(data.tco_this_month_usd)}
          support={data.tco_this_month_usd === null ? undefined : <Support>All cost categories</Support>}
        />
      </KpiRow>
      {outliers === null ? (
        <div data-testid="cost-outliers-unavailable">
          <SpaceBetween size="xxs">
            <b>Top cost outliers</b>
            <FieldUnavailable />
          </SpaceBetween>
        </div>
      ) : (
        <Table
          variant="embedded"
          wrapLines
          header={<b>Top cost outliers</b>}
          items={outliers}
          trackBy="vin"
          empty={<Support>No cost outlier vehicles identified.</Support>}
          columnDefinitions={[
            {
              id: "vehicle",
              header: "Vehicle",
              cell: (o) => (
                <div>
                  <div>{o.vin}</div>
                  <Support>{outlierDetail(o)}</Support>
                </div>
              ),
            },
            { id: "cpm", header: "Cost/mile", width: 105, cell: (o) => fmtCpm(o.cost_per_mile) },
            {
              id: "dev",
              header: "vs fleet-model median",
              width: 120,
              cell: (o) => (o.ratio_cohort == null ? <FieldUnavailable /> : `×${o.ratio_cohort.toFixed(2)}`),
            },
          ]}
        />
      )}
      <InQueue count={data.awaiting_decision} />
      {data.recorded_actions !== undefined && data.recorded_actions !== null && (
        <Support>
          Recorded cost actions:{" "}
          <b>{data.recorded_actions_capped ? `≥${fmtCount(data.recorded_actions)}` : fmtCount(data.recorded_actions)}</b>
        </Support>
      )}
    </SpaceBetween>
  );
};

const UtilizationFigures: React.FC<{ data: FleetUtilizationData; testIdSuffix?: string }> = ({ data, testIdSuffix = "" }) => {
  // G9-D8: label by basis — "Trip utilization (duty hours)" for trips, no target wording.
  const isTrips = data.basis === "trips";
  const utilLabel = isTrips ? "Trip utilization (duty hours)" : "Utilization";
  const utilSupport = isTrips ? null : (
    <StatusIndicator type={data.utilization_pct >= data.target_pct ? "success" : "warning"}>
      {targetText(data.target_pct)}
    </StatusIndicator>
  );
  return (
  <KpiRow columns={3}>
    <Kpi
      testId={`util-pct${testIdSuffix}`}
      label={utilLabel}
      value={`${data.utilization_pct}%`}
      support={utilSupport}
    />
    <Kpi
      testId={`util-locations${testIdSuffix}`}
      label="Locations off balance"
      value={
        data.locations_too_many !== null && data.locations_too_few !== null
          ? fmtCount(data.locations_too_many + data.locations_too_few)
          : "—"
      }
      support={
        data.locations_too_many !== null && data.locations_too_few !== null ? (
          <Support>{`${data.locations_too_many} too many · ${data.locations_too_few} too few`}</Support>
        ) : (
          <Support>Not applicable for this fleet type</Support>
        )
      }
    />
    <Kpi
      testId={`util-gap${testIdSuffix}`}
      label="7-day demand gap"
      value={data.demand_gap_vehicles_7d !== null ? fmtCount(data.demand_gap_vehicles_7d) : "—"}
      support={
        data.basis === "trips"
          ? <Support>Not applicable for this fleet type</Support>
          : <Support>Vehicles short at busy locations</Support>
      }
    />
  </KpiRow>
  );
};

const UtilizationBody: React.FC<{ data: UtilizationData }> = ({ data }) => {
  if (!isByFleet(data)) {
    return (
      <SpaceBetween size="m">
        {data.fleet_name ? (
          <span data-testid="util-fleet-name">
            <Support>{`Fleet: ${data.fleet_name}`}</Support>
          </span>
        ) : null}
        <UtilizationFigures data={data} />
        {/* G9-D8: depot fleets have awaiting_decision: null because it doesn't apply (not a failure). */}
        <InQueue count={data.awaiting_decision} notApplicable={data.basis === "trips"} />
      </SpaceBetween>
    );
  }
  // "All my fleets" with two or more rental fleets: each fleet's figures under its name.
  return (
    <SpaceBetween size="l">
      {data.by_fleet.map((e) => (
        <div key={e.fleet_id} data-testid={`util-fleet-${e.fleet_id}`}>
          <SpaceBetween size="xs">
            <b>{e.fleet_name}</b>
            {e.state === "data" ? (
              <UtilizationFigures data={e.data} testIdSuffix={`-${e.fleet_id}`} />
            ) : (
              <SpaceBetween size="xxs">
                <StatusIndicator type="stopped">Unavailable</StatusIndicator>
                <Support>{e.reason}</Support>
              </SpaceBetween>
            )}
          </SpaceBetween>
        </div>
      ))}
      <InQueue count={data.awaiting_decision} notApplicable={data.has_rental === false} />
    </SpaceBetween>
  );
};

const WarrantyBody: React.FC<{ data: WarrantyData }> = ({ data }) => (
  <SpaceBetween size="m">
    <KpiRow columns={3}>
      <Kpi testId="wty-recoverable" label="Recoverable" value={data.recoverable_usd === null ? <FieldUnavailable /> : fmtUsd(data.recoverable_usd)} support={<Support>Failures still under warranty</Support>} />
      <Kpi testId="wty-ytd" label="Recovered YTD" value={fmtUsd(data.recovered_ytd_usd)} />
      <Kpi
        testId="wty-expiring"
        label="Coverage ending"
        value={fmtCount(data.coverage_expiring_30d_vehicles)}
        support={<Support>Vehicles, within 30 days</Support>}
      />
    </KpiRow>
    <InQueue count={data.awaiting_decision} />
  </SpaceBetween>
);

const LifecycleBody: React.FC<{ data: LifecycleTileData }> = ({ data }) => (
  <KpiRow columns={2}>
    <Kpi testId="lc-now" label="Sell recommended" value={fmtCount(data.sell_now)} support={<Support>Cost crossover within 6 months</Support>} />
    <Kpi testId="lc-soon" label="Sell soon" value={fmtCount(data.sell_soon)} support={<Support>{`In 6 to 12 months, of ${fmtCount(data.total_vehicles)} vehicles`}</Support>} />
  </KpiRow>
);

const ActivityBody: React.FC<{ data: ActivityFeedData; now?: Date }> = ({ data, now }) => {
  const navigate = useNavigate();
  // D3: show "Showing the newest N of M." when there are more events than in this preview.
  const showingNote =
    typeof data.total === "number" && data.total > data.entries.length
      ? `Showing the newest ${fmtCount(data.entries.length)} of ${fmtCount(data.total)}.`
      : null;
  return (
    <SpaceBetween size="s">
      {showingNote && (
        <Box color="text-body-secondary" fontSize="body-s" data-testid="activity-showing-note">
          {showingNote}
        </Box>
      )}
      <AgentActivityList
        onOpen={(href) => navigate(href)}
        entries={data.entries.map((e) => ({
          id: e.id,
          // An entry without a usable timestamp still shows, with no time rather than "Invalid Date".
          time: isIsoTimestamp(e.computed_at) ? formatWhen(e.computed_at, now) : "—",
          agent: e.agent,
          message: e.message,
          tone: e.tone,
          href: FEATURE_ROUTE[e.feature],
        }))}
      />
    </SpaceBetween>
  );
};

// ─── Page ──────────────────────────────────────────────────────────────────

/** Map the ambient fleet filter to the scope every source receives. */
export function scopeFromFleetFilter(selectedFleetId: string): OverviewScope {
  if (selectedFleetId === "") return { kind: "no-fleets" };
  if (selectedFleetId === ALL_FLEETS_ID) return { kind: "fleets" };
  return { kind: "fleets", fleetId: selectedFleetId };
}

const TwoColumns: React.FC<{ children: React.ReactNode }> = ({ children }) => (
  <div style={{ display: "grid", gridTemplateColumns: "repeat(2, minmax(0, 1fr))", gap: "20px" }}>{children}</div>
);

/**
 * The Utilization source, given the fleet picker's list: it needs the fleets' types to ask
 * only about rental and car-share fleets (issues/2026-10-21-fi-util-tile-all-fleets/).
 * While the list loads, the tile waits rather than asking about a fleet it can't yet place;
 * a failed list reaches the source as `fleets: undefined`.
 */
function utilizationWithFleetList(source: TileSource<UtilizationData>, fleetList: FleetListState): TileSource<UtilizationData> {
  if (fleetList.status === "loading") {
    // Settles only when superseded; useTileSource ignores an aborted run.
    return (ctx) => new Promise((_, reject) => ctx.signal.addEventListener("abort", () => reject(new Error("superseded"))));
  }
  const fleets = fleetList.status === "loaded" ? fleetList.fleets : undefined;
  return (ctx) => source({ ...ctx, fleets });
}

export const FleetIntelligenceOverview: React.FC<{
  /** Override for tests. Defaults to the real registry. */
  sources?: OverviewSources;
  now?: Date;
}> = ({ sources = OVERVIEW_SOURCES, now }) => {
  const { selectedFleetId, fleetList } = useFleetFilter();
  const scope = useMemo(() => scopeFromFleetFilter(selectedFleetId), [selectedFleetId]);
  // Keyed on the list's content: a provider re-render with the same list doesn't re-run the tile.
  const fleetListKey = JSON.stringify(fleetList ?? { status: "failed" });
  const utilizationSource = useMemo(
    () => utilizationWithFleetList(sources.utilization, JSON.parse(fleetListKey) as FleetListState),
    [sources.utilization, fleetListKey],
  );

  // Incremented after a tile approve run that approved a row or got a 200 AVX decided; re-reads the action
  // queue tile while keeping current data on screen (useTileSource reloadKey behaviour).
  const [reloadKey, setReloadKey] = useState(0);
  const handleApproved = useCallback(() => setReloadKey((k) => k + 1), []);

  const actionQueue = useTileSource(sources.actionQueue, scope, reloadKey);
  const recalls = useTileSource(sources.recalls, scope);
  const cost = useTileSource(sources.cost, scope);
  const utilization = useTileSource(utilizationSource, scope);
  const warranty = useTileSource(sources.warranty, scope);
  const lifecycle = useTileSource(sources.lifecycle, scope);
  const activity = useTileSource(sources.activity, scope);

  return (
    <SpaceBetween size="l">
      {/* Four headline KPIs with charts (user, 2026-10-01). They read the same tile states as the
          tiles below, so their numbers and "as of" times always match. */}
      <OverviewKpiBand cost={cost} utilization={utilization} recalls={recalls} warranty={warranty} now={now} />

      <OverviewTile
        tileId="actionQueue"
        title="Action Queue"
        description="Recommendations waiting on you or an approval rule"
        links={QUEUE_SCREENS.map(({ text, href }) => ({ text, href }))}
        state={actionQueue}
        now={now}
      >
        {(d) => <ActionQueueBody data={d} onApproved={handleApproved} />}
      </OverviewTile>

      <OverviewTile
        tileId="recalls"
        title="Safety recalls"
        links={[{ text: "Recalls & Coverage", href: `${SCREEN_ROUTES.recallsAndCoverage}?tab=recalls` }]}
        state={recalls}
        now={now}
      >
        {(d) => <RecallsBody data={d} />}
      </OverviewTile>

      <TwoColumns>
        <OverviewTile tileId="cost" title="Cost" links={[{ text: "View costs", href: SCREEN_ROUTES.costs }]} state={cost} now={now}>
          {(d) => <CostBody data={d} />}
        </OverviewTile>
        <OverviewTile
          tileId="utilization"
          title="Utilization"
          links={[
            { text: "View rebalancing", href: SCREEN_ROUTES.rebalancing },
            // The rebalancing screen opens on its supply-demand heatmap tab.
            { text: "View on map", href: SCREEN_ROUTES.rebalancing },
          ]}
          state={utilization}
          now={now}
        >
          {(d) => <UtilizationBody data={d} />}
        </OverviewTile>
      </TwoColumns>

      <TwoColumns>
        <OverviewTile tileId="warranty" title="Warranty recovery" links={[{ text: "Recalls & Coverage", href: RECALLS_RECOMMENDATIONS_ROUTE }]} state={warranty} now={now}>
          {(d) => <WarrantyBody data={d} />}
        </OverviewTile>
        <OverviewTile
          tileId="lifecycle"
          title="Lifecycle"
          links={[{ text: "View lifecycle", href: SCREEN_ROUTES.lifecycle }]}
          state={lifecycle}
          now={now}
        >
          {(d) => <LifecycleBody data={d} />}
        </OverviewTile>
      </TwoColumns>

      <OverviewTile tileId="activity" title="Agent activity" description="What each agent detected and recommended" links={[{ text: "All agent activity", href: ACTIVITY_ROUTE }]} state={activity} now={now}>
        {(d) => <ActivityBody data={d} now={now} />}
      </OverviewTile>
    </SpaceBetween>
  );
};

export default FleetIntelligenceOverview;
