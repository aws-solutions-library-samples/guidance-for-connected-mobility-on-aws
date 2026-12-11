// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { Box, Header, Link, SpaceBetween, StatusIndicator, Table } from "@cloudscape-design/components";
import type { WarrantyClaim, WarrantyCandidate } from "./recallApi";

// null/undefined/non-finite → "—" so one missing amount can't take the whole tab down.
const fmtMoney = (n: number | null | undefined): string =>
  typeof n === "number" && Number.isFinite(n)
    ? `$${n.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
    : "—";

interface WarrantyData {
  available: boolean;
  claims: WarrantyClaim[];
  candidates?: WarrantyCandidate[];
  computed_at?: string;
}

interface Props { data: WarrantyData; fleetId: string; }

const WarrantyTab: React.FC<Props> = ({ data }) => {
  if (!data.available)
    return <Box><StatusIndicator type="error">Unavailable</StatusIndicator></Box>;

  return (
    <SpaceBetween size="l">
      <Table
        columnDefinitions={[
          { id: "claim",   header: "Claim #",        cell: (c) => c.claim_id },
          { id: "vin",     header: "VIN",             cell: (c) => { const display = c.vin || c.vehicle_id || "—"; return <Link href={`/vehicles/management/${c.vehicle_id ?? c.vin ?? ""}`}>{display}</Link>; } },
          { id: "status",  header: "Status",          cell: (c) => c.status },
          { id: "verdict", header: "Verdict",         cell: (c) => c.verdict },
          { id: "reason",  header: "Verdict reason",  cell: (c) => c.verdict_reason },
          { id: "claimed", header: "Claimed",         cell: (c) => fmtMoney(c.claimed_amount_usd) },
          { id: "paid",    header: "Amount paid",     cell: (c) => c.status === "Paid" && c.paid_amount_usd != null ? fmtMoney(c.paid_amount_usd) : null },
        ]}
        items={data.claims}
        variant="embedded"
      />
      {data.candidates && data.candidates.length > 0 && (
        <Table
          header={<Header variant="h3">Candidates</Header>}
          columnDefinitions={[
            { id: "ro",       header: "Repair order", cell: (c) => (c.line_no != null ? `${c.ro_id} · line ${c.line_no}` : c.ro_id) },
            { id: "vin",      header: "VIN",          cell: (c) => { const display = c.vin || c.vehicle_id || "—"; return <Link href={`/vehicles/management/${c.vehicle_id ?? c.vin ?? ""}`}>{display}</Link>; } },
            { id: "date",     header: "Repair date",  cell: (c) => c.repair_date ?? "—" },
            { id: "op",       header: "Labor op",     cell: (c) => c.labor_op ?? "—" },
            { id: "fault",    header: "Fault code",   cell: (c) => c.fault_code ?? "—" },
            { id: "coverage", header: "Coverage",     cell: (c) => c.coverage_group ?? "—" },
            { id: "verdict",  header: "Verdict",      cell: (c) => c.verdict },
            { id: "reason",   header: "Reason",       cell: (c) => c.verdict_reason },
          ]}
          items={data.candidates}
          variant="embedded"
        />
      )}
    </SpaceBetween>
  );
};

export default WarrantyTab;
