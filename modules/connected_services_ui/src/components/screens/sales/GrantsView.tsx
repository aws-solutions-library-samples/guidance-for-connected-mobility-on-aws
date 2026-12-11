// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * GrantsView — OEM operator view of data-product grants.
 *
 * Route: `/sales/grants` (nav: Sales & Subscriptions).
 *
 * Spec: `.kiro/specs/2026-11-09-cs-data-products/` (Group 5, task 5.2).
 *
 * Server-cursor paging: a cursor stack is kept per query key (product+state+fleet).
 * `pagesCount` is `stack.length`; `openEnd` is true while `next_cursor` is set on the
 * last response. Any filter change resets the stack. Late answers are dropped via a
 * per-request monotone counter. The route filters state/fleet AFTER reading a page, so
 * a page may be empty while `next_cursor` is still set ("No matching grants on this
 * page"); Next stays enabled in that case.
 *
 * D10: `expected_count` = `planned` for VIN targets, `vehicle_count` for fleet targets.
 *
 * S3: Modal state lives in GrantModal (extracted) so keystrokes don't re-render the table.
 * W4: count_changed 409 triggers an automatic re-preview.
 * W5: trackBy="grant_ref"; selection cleared after write; fleet rows map to fleet_ref;
 *     mixed VIN+fleet selection is refused.
 * S5: Confirm disabled when preview planned === 0.
 */

import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import ButtonDropdown from "@cloudscape-design/components/button-dropdown";
import CollectionPreferences from "@cloudscape-design/components/collection-preferences";
import ColumnLayout from "@cloudscape-design/components/column-layout";
import Container from "@cloudscape-design/components/container";
import FormField from "@cloudscape-design/components/form-field";
import Header from "@cloudscape-design/components/header";
import Modal from "@cloudscape-design/components/modal";
import Pagination from "@cloudscape-design/components/pagination";
import Select from "@cloudscape-design/components/select";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Table from "@cloudscape-design/components/table";
import Textarea from "@cloudscape-design/components/textarea";
import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";

import {
  confirmGrant,
  confirmRevoke,
  fetchProducts,
  listGrants,
  previewGrant,
  previewRevoke,
  type GrantOperationResult,
  type GrantRow,
  type ProductCatalogEntry,
} from "../../../api/subscriptionsClient";
import {
  FLEET_TYPE_LABELS,
  GRANT_STATE_LABELS,
  CONSENT_STATE_LABELS,
  labelFor,
} from "./dataSharingFormat";
import { formatUtcDate } from "./subscriberFormat";

/**
 * What a grant row is granted to, from the row's `target_type`: the vehicle's VIN, or
 * "Whole fleet" (the Fleet column names the fleet). The grant key (`grant_ref`) stays
 * off the screen (it's an internal id). One column instead of a kind column plus a VIN
 * column keeps the table inside the content area.
 */
export function grantTargetText(
  targetType: string | null | undefined,
  vin: string | null | undefined,
): string {
  if (targetType === "fleet") return "Whole fleet";
  if (targetType === "vin") return vin || "—";
  return "—";
}

// ── Constants ──────────────────────────────────────────────────────────────────

const SETTLE_MARKER = "cs-settle-grants-availability-table";

type ModalMode = "grant" | "revoke";
type TargetKind = "rows" | "vins" | "fleet";

interface FleetOption {
  readonly value: string;
  readonly label: string;
}

// ── Helpers ────────────────────────────────────────────────────────────────────

type RowsTarget =
  | { readonly kind: "vins"; readonly vins: readonly string[] }
  | { readonly kind: "fleet"; readonly fleet_ref: string }
  | { readonly kind: "mixed" }
  | { readonly kind: "multi-fleet" }
  | { readonly kind: "empty" };

function resolveRowsTarget(rows: readonly GrantRow[]): RowsTarget {
  if (rows.length === 0) return { kind: "empty" };
  const hasVin = rows.some((r) => r.vin !== null);
  const hasFleet = rows.some((r) => r.vin === null);
  if (hasVin && hasFleet) return { kind: "mixed" };
  if (hasFleet) {
    // W4: refuse if any fleet row has null fleet_ref or more than one distinct fleet
    if (rows.some((r) => r.vin === null && r.fleet_ref === null)) return { kind: "multi-fleet" };
    const fleetRefs = [...new Set(rows.map((r) => r.fleet_ref).filter(Boolean))];
    if (fleetRefs.length !== 1) return { kind: "multi-fleet" };
    return { kind: "fleet", fleet_ref: fleetRefs[0] as string };
  }
  // Built on its own line: `{ ... r.vin ...}` on one line reads as JSX interpolation to
  // the provenanceRender guard.
  const vins = rows.filter((r) => r.vin !== null).map((r) => r.vin as string);
  return { kind: "vins", vins };
}

function effectSummary(result: Extract<GrantOperationResult, { kind: "ok" }>): string {
  const vinList = result.effect.enrolled_vins_changed;
  const subCount = result.effect.subscriptions.length;
  if (vinList.length === 0) return "No delivery changes.";
  const plural = vinList.length === 1 ? "car" : "cars";
  const subLabel = subCount === 1 ? "1 subscription" : `${subCount} subscriptions`;
  const header = `${vinList.length} ${plural} in ${subLabel} change delivery`;
  const lines = vinList.join(", ");
  return `${header}: ${lines}`;
}

// ── GrantModal (S3: extracted to avoid re-rendering table on each keystroke) ───

interface GrantModalProps {
  readonly mode: ModalMode;
  readonly selectedProduct: ProductCatalogEntry;
  readonly selectedRows: readonly GrantRow[];
  readonly onClose: () => void;
  readonly onSuccess: () => void;
}

const GrantModal: React.FC<GrantModalProps> = ({
  mode,
  selectedProduct,
  selectedRows,
  onClose,
  onSuccess,
}) => {
  const [targetKind, setTargetKind] = useState<TargetKind>(
    selectedRows.length > 0 ? "rows" : "vins",
  );
  const [typedVins, setTypedVins] = useState("");
  const [fleetRef, setFleetRef] = useState("");
  const [previewResult, setPreviewResult] = useState<GrantOperationResult | null>(null);
  const [modalLoading, setModalLoading] = useState(false);
  const [modalMessage, setModalMessage] = useState<string | null>(null);
  const [submitted, setSubmitted] = useState(false);

  // C1: refs for stale-answer detection and current-input reads in re-preview (P1, P5, P6)
  const inputTokenRef = useRef(0);
  const typedVinsRef = useRef("");
  const fleetRefRef = useRef("");
  const targetKindRef = useRef<TargetKind>(selectedRows.length > 0 ? "rows" : "vins");
  const previewInFlightRef = useRef(false);
  const confirmInFlightRef = useRef(false);

  const previewOk = previewResult?.kind === "ok" ? previewResult : null;

  // S6: fleet target active + preview with no vehicle_count blocks confirm
  const fleetTargetActive =
    targetKind === "fleet" ||
    (targetKind === "rows" && resolveRowsTarget(selectedRows).kind === "fleet");
  const s6Block = fleetTargetActive && !!previewOk && typeof previewOk.vehicle_count !== "number";

  // C1: read current input from refs so re-preview after count_changed uses up-to-date values
  const resolveVins = (): readonly string[] => {
    const kind = targetKindRef.current;
    if (kind === "rows") {
      const t = resolveRowsTarget(selectedRows);
      if (t.kind === "vins") return t.vins;
      return [];
    }
    if (kind === "vins") {
      return typedVinsRef.current
        .split(/[\s,]+/)
        .map((v) => v.trim())
        .filter(Boolean);
    }
    return [];
  };

  const resolveFleetRef = (): string | undefined => {
    const kind = targetKindRef.current;
    if (kind === "fleet") return fleetRefRef.current.trim() || undefined;
    if (kind === "rows") {
      const t = resolveRowsTarget(selectedRows);
      if (t.kind === "fleet") return t.fleet_ref;
    }
    return undefined;
  };

  // W4: keepMessage=true preserves a count_changed notice during the auto re-preview
  const handlePreview = async ({ keepMessage = false }: { keepMessage?: boolean } = {}) => {
    // P5/C1: blocked while a confirm is in flight
    if (confirmInFlightRef.current) return;
    // Guard double preview
    if (previewInFlightRef.current) return;
    // W5: reject mixed / empty / multi-fleet rows selections before hitting the network
    if (targetKindRef.current === "rows") {
      const t = resolveRowsTarget(selectedRows);
      if (t.kind === "mixed") {
        setModalMessage(
          "Cannot act on a mixed VIN and fleet selection. Select only VINs or only fleet rows.",
        );
        return;
      }
      if (t.kind === "multi-fleet") {
        setModalMessage(
          "Cannot act on multiple fleets or a fleet row with no fleet reference. Select rows from a single fleet only.",
        );
        return;
      }
      if (t.kind === "empty") {
        setModalMessage("No rows selected.");
        return;
      }
    }
    // C1: capture token; any answer whose token differs is stale and must be dropped
    const capturedToken = inputTokenRef.current;
    previewInFlightRef.current = true;
    setModalLoading(true);
    if (!keepMessage) setModalMessage(null);
    setPreviewResult(null);
    try {
      const vins = resolveVins();
      const fRef = resolveFleetRef();
      const body = fRef
        ? { product_id: selectedProduct.product_id, fleet_ref: fRef }
        : { product_id: selectedProduct.product_id, vins };
      const result =
        mode === "grant"
          ? await previewGrant(body)
          : await previewRevoke(body as {
              product_id: string;
              vins?: readonly string[];
              fleet_ref?: string;
            });
      // C1: drop stale answer (input changed while preview was in flight)
      if (inputTokenRef.current !== capturedToken) return;
      if (result?.kind === "malformed_vins") {
        setModalMessage(`Malformed VINs: ${result.vins.join(", ")}`);
      } else if (
        result?.kind === "ok" &&
        fRef !== undefined &&
        typeof result.vehicle_count !== "number"
      ) {
        // S6: fleet preview without numeric vehicle_count — show preview but block confirm
        setPreviewResult(result);
        setModalMessage("Fleet preview has no vehicle count — cannot confirm.");
      } else {
        setPreviewResult(result);
      }
    } catch (e: unknown) {
      if (inputTokenRef.current !== capturedToken) return;
      setModalMessage(`Error: ${e instanceof Error ? e.message : String(e)}`);
    } finally {
      previewInFlightRef.current = false;
      setModalLoading(false);
    }
  };

  const handleConfirm = async () => {
    if (!previewResult || previewResult.kind !== "ok") return;
    if (submitted) return; // guard double submit
    setSubmitted(true);
    confirmInFlightRef.current = true;
    setModalLoading(true);
    setModalMessage(null);
    // W4: track outcome without using `return` inside the try block so the
    // code after try-catch-finally is reachable (a `return` inside `try`
    // skips statements after the try-catch-finally block entirely).
    let rePreviewNeeded = false;
    try {
      const vins = resolveVins();
      const fRef = resolveFleetRef();
      // D10: expected_count = planned for VINs, vehicle_count for fleet
      const isFleet = !!fRef;
      const expectedCount = isFleet
        ? (previewResult.vehicle_count ?? previewResult.planned)
        : previewResult.planned;
      const body = fRef
        ? { product_id: selectedProduct.product_id, fleet_ref: fRef, expected_count: expectedCount }
        : { product_id: selectedProduct.product_id, vins, expected_count: expectedCount };
      const result =
        mode === "grant"
          ? await confirmGrant(body)
          : await confirmRevoke(body as {
              product_id: string;
              vins?: readonly string[];
              fleet_ref?: string;
              expected_count: number;
            });
      if (!result) {
        setModalMessage("No response from server.");
        setSubmitted(false);
      } else if (result.kind === "count_changed") {
        // W4: message first, then auto re-preview
        setModalMessage(
          "The affected count changed. Review the new preview and confirm again.",
        );
        setSubmitted(false);
        rePreviewNeeded = true;
      } else if (result.kind === "grant_conflict") {
        setModalMessage(
          `A concurrent change occurred; ${result.written} target(s) were written before the conflict.`,
        );
        setSubmitted(false);
      } else if (result.kind === "malformed_vins") {
        setModalMessage(`Malformed VINs: ${result.vins.join(", ")}`);
        setSubmitted(false);
      } else {
        // Success
        onSuccess();
      }
    } catch (e: unknown) {
      setModalMessage(`Error: ${e instanceof Error ? e.message : String(e)}`);
      setSubmitted(false);
    } finally {
      confirmInFlightRef.current = false;
      setModalLoading(false);
    }
    // W4: trigger re-preview after count_changed — reachable because no `return` in try
    if (rePreviewNeeded) {
      void handlePreview({ keepMessage: true });
    }
  };

  // Derived display for "Selected rows" target summary (W5)
  const rowsTarget = targetKind === "rows" ? resolveRowsTarget(selectedRows) : null;

  return (
    <Modal
      data-testid="grant-modal"
      visible
      onDismiss={onClose}
      header={mode === "grant" ? "Grant for a product\u2026" : "Revoke\u2026"}
      footer={
        <SpaceBetween direction="horizontal" size="xs">
          <Button variant="link" onClick={onClose}>
            Cancel
          </Button>
          <Button
            data-testid="modal-preview-btn"
            variant="normal"
            onClick={() => void handlePreview()}
            disabled={modalLoading}
            loading={modalLoading && !previewOk}
          >
            Preview
          </Button>
          <Button
            data-testid="modal-confirm-btn"
            variant="primary"
            onClick={() => void handleConfirm()}
            loading={modalLoading && !!previewOk}
            disabled={!previewOk || submitted || previewOk.planned === 0 || s6Block}
          >
            Confirm
          </Button>
        </SpaceBetween>
      }
    >
      <SpaceBetween size="m">
        <FormField label="Target">
          <Select
            data-testid="modal-target-kind"
            disabled={modalLoading}
            selectedOption={{
              value: targetKind,
              label:
                targetKind === "rows"
                  ? "Selected rows"
                  : targetKind === "vins"
                    ? "Typed VINs"
                    : "Fleet",
            }}
            options={[
              { value: "rows", label: "Selected rows" },
              { value: "vins", label: "Typed VINs" },
              { value: "fleet", label: "Fleet" },
            ]}
            onChange={({ detail }) => {
              const kind = detail.selectedOption.value as TargetKind;
              targetKindRef.current = kind;
              setTargetKind(kind);
              inputTokenRef.current++;
              setPreviewResult(null);
              setModalMessage(null);
            }}
          />
        </FormField>

        {/* W5: Show selected targets (or error) when "Selected rows" is chosen */}
        {targetKind === "rows" && rowsTarget && (
          <Box
            data-testid="modal-rows-target"
            fontSize="body-s"
            color={rowsTarget.kind === "mixed" || rowsTarget.kind === "multi-fleet" ? "text-status-error" : "text-status-inactive"}
          >
            {rowsTarget.kind === "vins" &&
              `${rowsTarget.vins.length} VIN(s): ${rowsTarget.vins.join(", ")}`}
            {rowsTarget.kind === "fleet" && `Fleet: ${rowsTarget.fleet_ref}`}
            {rowsTarget.kind === "mixed" &&
              "Mixed VIN and fleet rows selected — select only VINs or only fleet rows."}
            {rowsTarget.kind === "multi-fleet" &&
              "Multiple fleet rows selected or missing fleet reference — select rows from a single fleet only."}
            {rowsTarget.kind === "empty" && "No rows selected."}
          </Box>
        )}

        {targetKind === "vins" && (
          <FormField label="VINs (comma or newline separated)">
            <Textarea
              data-testid="modal-vins-input"
              disabled={modalLoading}
              value={typedVins}
              onChange={({ detail }) => {
                typedVinsRef.current = detail.value;
                setTypedVins(detail.value);
                inputTokenRef.current++;
                setPreviewResult(null);
                setModalMessage(null);
              }}
              placeholder="VIN1, VIN2, ..."
            />
          </FormField>
        )}

        {targetKind === "fleet" && (
          <FormField label="Fleet ref">
            <Textarea
              data-testid="modal-fleet-input"
              disabled={modalLoading}
              value={fleetRef}
              onChange={({ detail }) => {
                fleetRefRef.current = detail.value;
                setFleetRef(detail.value);
                inputTokenRef.current++;
                setPreviewResult(null);
                setModalMessage(null);
              }}
              placeholder="flt_..."
            />
          </FormField>
        )}

        {mode === "grant" && (
          <Box color="text-status-inactive" fontSize="body-s">
            Note: re-granting a car whose owner has changed restarts its grant
            (earlier records remain held back until the new owner consents).
          </Box>
        )}

        {modalMessage && (
          <Alert
            data-testid="modal-message"
            type={modalMessage.startsWith("Error") ? "error" : "info"}
          >
            {modalMessage}
          </Alert>
        )}

        {previewOk && (
          <SpaceBetween size="xs">
            <ColumnLayout columns={2} variant="text-grid">
              <div>
                <Box variant="awsui-key-label">Planned changes</Box>
                <span data-testid="preview-planned">{previewOk.planned}</span>
              </div>
              <div>
                <Box variant="awsui-key-label">Unchanged</Box>
                <span data-testid="preview-unchanged">{previewOk.unchanged}</span>
              </div>
              {previewOk.vehicle_count !== undefined && (
                <div>
                  <Box variant="awsui-key-label">Fleet vehicles</Box>
                  <span data-testid="preview-vehicle-count">{previewOk.vehicle_count}</span>
                </div>
              )}
              {previewOk.unresolved_vins && previewOk.unresolved_vins.length > 0 && (
                <div>
                  <Box variant="awsui-key-label">Unresolved VINs</Box>
                  <span data-testid="preview-unresolved">
                    {previewOk.unresolved_vins.join(", ")}
                  </span>
                </div>
              )}
            </ColumnLayout>
            <Box data-testid="preview-effect">{effectSummary(previewOk)}</Box>
          </SpaceBetween>
        )}
      </SpaceBetween>
    </Modal>
  );
};

// ── Component ──────────────────────────────────────────────────────────────────

const GrantsView: React.FC = () => {
  // ── Product catalog ─────────────────────────────────────────────────────────
  const [products, setProducts] = useState<readonly ProductCatalogEntry[]>([]);
  const [productsError, setProductsError] = useState<string | null>(null);
  const [selectedProduct, setSelectedProduct] = useState<ProductCatalogEntry | null>(null);
  // 'loading' until fetchProducts resolves; 'unconfigured' when it returns null
  const [catalogStatus, setCatalogStatus] = useState<"loading" | "ready" | "unconfigured">(
    "loading",
  );

  useEffect(() => {
    fetchProducts()
      .then((resp) => {
        if (resp === null) {
          setCatalogStatus("unconfigured");
          return;
        }
        const list = resp.products ?? [];
        setProducts(list);
        if (list.length > 0) setSelectedProduct(list[0]);
        setCatalogStatus("ready");
      })
      .catch((e: unknown) => {
        setProductsError(e instanceof Error ? e.message : String(e));
        setCatalogStatus("ready");
      });
  }, []);

  // ── Filters ──────────────────────────────────────────────────────────────────
  const [stateFilter, setStateFilter] = useState("");
  const [fleetFilter, setFleetFilter] = useState("");
  // Accumulated fleet options from rows seen so far in this product session
  const [knownFleets, setKnownFleets] = useState<Map<string, string>>(new Map());

  // ── Paging ───────────────────────────────────────────────────────────────────
  // cursor stack: cursorStack[0] = undefined (first page), cursorStack[n] = cursor for page n
  const [cursorStack, setCursorStack] = useState<(string | undefined)[]>([undefined]);
  const [currentPage, setCurrentPage] = useState(1);
  const [nextCursor, setNextCursor] = useState<string | null>(null);

  // Per-request counter to drop late answers
  const requestCounter = useRef(0);
  // Ref-based in-flight guard so the Pagination onChange can read it synchronously
  const loadingRef = useRef(false);

  // ── Page data ────────────────────────────────────────────────────────────────
  const [rows, setRows] = useState<readonly GrantRow[]>([]);
  const [loading, setLoading] = useState(false);
  const [pageError, setPageError] = useState<string | null>(null);
  // true when listGrants returns null (API not configured for this product)
  const [grantsUnconfigured, setGrantsUnconfigured] = useState(false);

  // ── Selection ────────────────────────────────────────────────────────────────
  const [selectedRows, setSelectedRows] = useState<readonly GrantRow[]>([]);

  // ── Modal ────────────────────────────────────────────────────────────────────
  const [modalMode, setModalMode] = useState<ModalMode | null>(null);

  // ── Load page ────────────────────────────────────────────────────────────────
  const loadPage = useCallback(
    (
      product: string,
      state: string,
      fleet: string,
      cursor: string | undefined,
      reqId: number,
    ) => {
      setLoading(true);
      loadingRef.current = true;
      setPageError(null);
      setGrantsUnconfigured(false);
      setRows([]); // W2: clear previous page while loading so stale rows are absent
      setNextCursor(null); // W3: clear cursor so a failed read can't reuse the old cursor
      listGrants({ product, fleetRef: fleet || undefined, state: state || undefined, cursor })
        .then((resp) => {
          if (reqId !== requestCounter.current) return; // late answer dropped
          if (resp === null) {
            // API not configured for this product
            setGrantsUnconfigured(true);
            setRows([]);
            setLoading(false);
            loadingRef.current = false;
            return;
          }
          const pageRows = resp.rows ?? [];
          setRows(pageRows);
          setNextCursor(resp.next_cursor ?? null);
          // Accumulate fleet options
          setKnownFleets((prev) => {
            const next = new Map(prev);
            for (const r of pageRows) {
              if (r.fleet_ref && r.fleet_type && !next.has(r.fleet_ref)) {
                next.set(r.fleet_ref, r.fleet_type);
              }
            }
            return next;
          });
          setLoading(false);
          loadingRef.current = false;
        })
        .catch((e: unknown) => {
          if (reqId !== requestCounter.current) return;
          setRows([]); // W1: clear rows so error renders in empty slot
          setPageError(e instanceof Error ? e.message : String(e));
          setLoading(false);
          loadingRef.current = false;
        });
    },
    [],
  );

  // Reset stack on filter change
  const resetAndLoad = useCallback(
    (product: string, state: string, fleet: string) => {
      requestCounter.current += 1;
      const id = requestCounter.current;
      setCursorStack([undefined]);
      setCurrentPage(1);
      setNextCursor(null);
      setSelectedRows([]);
      loadPage(product, state, fleet, undefined, id);
    },
    [loadPage],
  );

  // Initial load when product is selected
  useEffect(() => {
    if (!selectedProduct) return;
    resetAndLoad(selectedProduct.product_id, stateFilter, fleetFilter);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedProduct]);

  // ── Filter change handlers ────────────────────────────────────────────────────

  const handleStateChange = (val: string) => {
    setStateFilter(val);
    if (!selectedProduct) return;
    resetAndLoad(selectedProduct.product_id, val, fleetFilter);
  };

  const handleFleetChange = (val: string) => {
    setFleetFilter(val);
    if (!selectedProduct) return;
    resetAndLoad(selectedProduct.product_id, stateFilter, val);
  };

  const handleClearFilters = () => {
    setStateFilter("");
    setFleetFilter("");
    if (selectedProduct) {
      resetAndLoad(selectedProduct.product_id, "", "");
    }
  };

  const handleProductChange = (productId: string) => {
    const p = products.find((x) => x.product_id === productId) ?? null;
    setKnownFleets(new Map());
    setStateFilter("");
    setFleetFilter("");
    if (p !== null && selectedProduct !== null && p.product_id === selectedProduct.product_id) {
      // The product already selected was picked again (Cloudscape Select still fires
      // onChange). The [selectedProduct] effect won't run for the same object, so load
      // here with the reset filters; otherwise the filters read "All states" over rows
      // from the old query, and a failed first read is never retried (review g5 cycle 3 W1).
      resetAndLoad(p.product_id, "", "");
      return;
    }
    setSelectedProduct(p);
    // S3: do NOT call resetAndLoad here; the [selectedProduct] effect fires after this
    // batch and calls resetAndLoad with the now-reset stateFilter/fleetFilter values.
  };

  // ── Modal helpers ─────────────────────────────────────────────────────────────

  const openModal = (mode: ModalMode) => {
    setModalMode(mode);
  };

  const closeModal = () => {
    setModalMode(null);
  };

  // ── Derived fleet options ─────────────────────────────────────────────────────
  const fleetOptions: FleetOption[] = useMemo(() => {
    const opts: FleetOption[] = [{ value: "", label: "All fleets" }];
    for (const [ref, type] of knownFleets) {
      // W5: use labelFor so the UI shows "Commercial" not raw "commercial"
      opts.push({ value: ref, label: `${labelFor(FLEET_TYPE_LABELS, type)} (${ref})` });
    }
    return opts;
  }, [knownFleets]);

  // ── State filter options ──────────────────────────────────────────────────────
  const stateOptions = useMemo(
    () => [
      { value: "", label: "All states" },
      ...Object.entries(GRANT_STATE_LABELS).map(([k, v]) => ({ value: k, label: v })),
    ],
    [],
  );

  // ── Product options ───────────────────────────────────────────────────────────
  const productOptions = useMemo(
    () =>
      products.map((p) => ({
        value: p.product_id,
        label: p.name ?? p.product_id,
      })),
    [products],
  );

  // ── Empty/loading cell content ────────────────────────────────────────────────
  const isFilterActive = stateFilter !== "" || fleetFilter !== "";

  const emptyContent = grantsUnconfigured ? (
    <Box textAlign="center" color="text-status-inactive">
      Grants API not configured for this environment.
    </Box>
  ) : pageError ? (
    <Box textAlign="center" color="text-status-error">
      {pageError}
    </Box>
  ) : rows.length === 0 && nextCursor ? (
    <Box textAlign="center" color="text-status-inactive">
      No matching grants on this page
    </Box>
  ) : isFilterActive ? (
    <Box textAlign="center">
      <SpaceBetween size="xs" direction="vertical">
        <span>No matches</span>
        <Button onClick={handleClearFilters}>Clear filters</Button>
      </SpaceBetween>
    </Box>
  ) : (
    <Box textAlign="center" color="text-status-inactive">
      No grants found
    </Box>
  );

  // ── Column definitions ────────────────────────────────────────────────────────
  const columnDefinitions = useMemo(
    () => [
      {
        id: "grant_ref",
        header: "Granted to",
        // The key is the row's test handle only; the screen shows the VIN or "Whole fleet".
        cell: (r: GrantRow) => (
          <span data-testid={`grant-target-${r.grant_ref}`}>{grantTargetText(r.target_type, r.vin)}</span>
        ),
      },
      {
        id: "fleet_ref",
        header: "Fleet",
        cell: (r: GrantRow) =>
          r.fleet_ref
            ? `${labelFor(FLEET_TYPE_LABELS, r.fleet_type ?? "")} (${r.fleet_ref})`
            : "—",
      },
      {
        id: "vehicle_count",
        header: "Vehicles",
        cell: (r: GrantRow) => r.vehicle_count,
      },
      {
        id: "state",
        header: "State",
        cell: (r: GrantRow) => labelFor(GRANT_STATE_LABELS, r.state),
      },
      {
        id: "held_by",
        header: "Held by",
        cell: (r: GrantRow) =>
          r.held_by.length > 0
            ? r.held_by.map((h) => h.subscriber_label).join(", ")
            : "—",
      },
      {
        id: "granted_at",
        header: "Granted",
        // The date only (UTC): a full timestamp wrapped over three lines in a narrow column.
        cell: (r: GrantRow) => formatUtcDate(r.granted_at),
      },
      {
        id: "consent_state",
        header: "Consent",
        cell: (r: GrantRow) => labelFor(CONSENT_STATE_LABELS, r.consent_state),
      },
    ],
    [],
  );

  // ── Column display preferences (W7) ──────────────────────────────────────────
  const [columnDisplay, setColumnDisplay] = useState<{ id: string; visible: boolean }[]>([
    { id: "grant_ref", visible: true },
    { id: "fleet_ref", visible: true },
    { id: "vehicle_count", visible: true },
    { id: "state", visible: true },
    { id: "held_by", visible: true },
    { id: "granted_at", visible: true },
    { id: "consent_state", visible: true },
  ]);
  const visibleColumnDefs = useMemo(
    () =>
      columnDisplay
        .filter((c) => c.visible)
        .flatMap((c) => {
          const col = columnDefinitions.find((d) => d.id === c.id);
          return col ? [col] : [];
        }),
    [columnDisplay, columnDefinitions],
  );

  if (productsError) {
    return (
      <Alert type="error" header="Could not load product catalog">
        {productsError}
      </Alert>
    );
  }

  if (catalogStatus === "unconfigured") {
    return (
      <Alert type="info" header="Grants not configured">
        The data product catalog is not available in this environment.
      </Alert>
    );
  }

  return (
    <SpaceBetween size="l">
      <span
        data-settle-marker={SETTLE_MARKER}
        data-testid="grants-settle-marker"
        style={{ display: "none" }}
        aria-hidden="true"
      >
        {SETTLE_MARKER}
      </span>

      {/* ── Filter bar ────────────────────────────────────────────────────── */}
      {/* In a Container, first on the page: the shell pulls the body up into the dark
          header band, so bare FormFields put their dark labels on dark. Same defect and fix
          as Fault Patterns and Digital Thread (filtersOnHeaderBand.test.tsx). */}
      <Container data-testid="grants-filters">
        <SpaceBetween size="xs" direction="horizontal">
          <FormField label="Product">
            <Select
              data-testid="product-select"
              selectedOption={
                selectedProduct
                  ? {
                      value: selectedProduct.product_id,
                      label: selectedProduct.name ?? selectedProduct.product_id,
                    }
                  : null
              }
              options={productOptions}
              onChange={({ detail }) =>
                handleProductChange(detail.selectedOption.value ?? "")
              }
              placeholder="Select a product"
            />
          </FormField>
          <FormField label="State">
            <Select
              data-testid="state-filter"
              selectedOption={
                stateOptions.find((o) => o.value === stateFilter) ?? {
                  value: "",
                  label: "All states",
                }
              }
              options={stateOptions}
              onChange={({ detail }) =>
                handleStateChange(detail.selectedOption.value ?? "")
              }
            />
          </FormField>
          <FormField label="Fleet">
            <Select
              data-testid="fleet-filter"
              selectedOption={
                fleetOptions.find((o) => o.value === fleetFilter) ?? {
                  value: "",
                  label: "All fleets",
                }
              }
              options={fleetOptions}
              onChange={({ detail }) =>
                handleFleetChange(detail.selectedOption.value ?? "")
              }
            />
          </FormField>
        </SpaceBetween>
      </Container>

      {/* ── Grants table ──────────────────────────────────────────────────── */}
      <Table
        data-testid="grants-table"
        variant="container"
        // Wrap cell text so the table fits the content area; without it the long
        // State and grant-date values pushed Consent off to the right at any width.
        wrapLines={true}
        selectionType="multi"
        trackBy="grant_ref"
        selectedItems={selectedRows as GrantRow[]}
        onSelectionChange={({ detail }) => setSelectedRows(detail.selectedItems)}
        header={
          <Header
            counter={loading ? undefined : `(${rows.length})`}
            actions={
              <SpaceBetween size="xs" direction="horizontal">
                <ButtonDropdown
                  data-testid="grants-actions"
                  items={[
                    { id: "grant", text: "Grant for a product\u2026" },
                    { id: "revoke", text: "Revoke\u2026" },
                  ]}
                  onItemClick={({ detail }) => openModal(detail.id as ModalMode)}
                >
                  Actions
                </ButtonDropdown>
              </SpaceBetween>
            }
          >
            Grants
          </Header>
        }
        pagination={
          <Pagination
            data-testid="grants-pagination"
            currentPageIndex={currentPage}
            pagesCount={cursorStack.length}
            openEnd={!!nextCursor}
            onChange={({ detail }) => {
              const page = detail.currentPageIndex;
              if (page === currentPage) return;
              // W2: ignore a second Next while a read is in-flight (loadingRef is sync)
              if (loadingRef.current) return;
              if (!selectedProduct) return;

              let cursor: string | undefined;

              if (page <= cursorStack.length) {
                // Use stored cursor — covers backward navigation and re-visiting a known page
                cursor = cursorStack[page - 1];
              } else if (page === cursorStack.length + 1 && nextCursor) {
                // New page — push cursor onto stack
                const newStack = [...cursorStack, nextCursor];
                setCursorStack(newStack);
                cursor = nextCursor;
              } else {
                return; // Out of range — ignore
              }

              requestCounter.current += 1;
              const id = requestCounter.current;
              setCurrentPage(page);
              setSelectedRows([]);
              loadPage(selectedProduct.product_id, stateFilter, fleetFilter, cursor, id);
            }}
          />
        }
        columnDefinitions={visibleColumnDefs}
        items={rows}
        empty={emptyContent}
        loading={catalogStatus === "loading" || loading}
        loadingText={`Loading page ${currentPage}`}
        preferences={
          <CollectionPreferences
            data-testid="column-preferences"
            title="Preferences"
            confirmLabel="Confirm"
            cancelLabel="Cancel"
            preferences={{ contentDisplay: columnDisplay }}
            onConfirm={({ detail }) => {
              setColumnDisplay(
                (detail.contentDisplay ?? columnDisplay).map(({ id, visible }) => ({
                  id,
                  visible,
                })),
              );
            }}
            contentDisplayPreference={{
              title: "Column display",
              options: [
                { id: "grant_ref", label: "Granted to", alwaysVisible: true },
                { id: "fleet_ref", label: "Fleet" },
                { id: "vehicle_count", label: "Vehicles" },
                { id: "state", label: "State" },
                { id: "held_by", label: "Held by" },
                { id: "granted_at", label: "Granted" },
                { id: "consent_state", label: "Consent" },
              ],
            }}
          />
        }
      />

      {/* ── Grant / Revoke modal (S3: extracted as GrantModal component) ──── */}
      {modalMode !== null && selectedProduct !== null && (
        <GrantModal
          mode={modalMode}
          selectedProduct={selectedProduct}
          selectedRows={selectedRows}
          onClose={closeModal}
          onSuccess={() => {
            setSelectedRows([]); // W5: the next modal never acts on rows from before the write
            setModalMode(null);
            requestCounter.current += 1;
            const id = requestCounter.current;
            const cursor = cursorStack[currentPage - 1];
            loadPage(selectedProduct.product_id, stateFilter, fleetFilter, cursor, id);
          }}
        />
      )}
    </SpaceBetween>
  );
};

export default GrantsView;
