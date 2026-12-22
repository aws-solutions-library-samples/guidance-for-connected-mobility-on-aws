// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * One page of GET /api/v1/vehicles for the Vehicles table.
 *
 * Throws on a failed request (network error, non-2xx, unreadable body) so the table can
 * show "Couldn't load vehicles" with Retry. It used to swallow every failure and return
 * an empty page, so a failed load read "No vehicles" with "Create vehicle".
 * issues/2026-10-28-vehicle-tables-match-across-portals/ (review cycle 1, W1).
 *
 * The thrown Error's `name` is the HTTP status ("403", "500"), or "network".
 */

import { getRuntimeConfig } from "../../../config/api";
import { authFetch } from "../../../utils/authFetch";
import { ALL_FLEETS_ID } from "@/components/fleet-picker/useFleetSelection";
import type { VehicleItem } from "@/types/fleet-types";
import { parseVehicleListSummary, type VehicleListSummary } from "./vehicleListSummary";

export interface VehiclePage {
  vehicles: VehicleItem[];
  total: number;
  pagination: {
    currentPage: number;
    totalPages: number;
    pageSize: number;
    totalItems: number;
    hasNextPage: boolean;
    hasPreviousPage: boolean;
  };
  summary: VehicleListSummary | null;
}

function failure(name: string, message: string): Error {
  const err = new Error(message);
  err.name = name;
  return err;
}

export async function fetchVehiclePage(
  page: number = 1,
  pageSz: number = 25,
  fleetId?: string,
  search?: string,
  sortField?: string,
  sortDir?: string,
): Promise<VehiclePage> {
  const effSortBy = sortField ?? "createdAt";
  const effSortOrder = sortDir ?? "desc";
  let url = `${getRuntimeConfig().apiEndpoint}api/v1/vehicles?limit=${pageSz}&page=${page}&sortBy=${encodeURIComponent(effSortBy)}&sortOrder=${encodeURIComponent(effSortOrder)}`;
  if (fleetId && fleetId !== ALL_FLEETS_ID) {
    url += `&fleetId=${fleetId}`;
  }
  if (search && search.trim()) {
    url += `&search=${encodeURIComponent(search.trim())}`;
  }

  let response: Response;
  try {
    response = await authFetch(url);
  } catch {
    throw failure("network", "Couldn't reach the vehicles API");
  }
  if (!response.ok) {
    throw failure(String(response.status), `Vehicles API returned ${response.status}`);
  }
  let data: any;
  try {
    data = await response.json();
  } catch {
    throw failure(String(response.status), "Vehicles API returned an unreadable body");
  }

  const total = data.total || data.count || (data.vehicles?.length || 0);
  return {
    vehicles: data.vehicles || [],
    total,
    summary: parseVehicleListSummary(data.summary),
    pagination: data.pagination || {
      currentPage: page,
      totalPages: data.totalPages || Math.ceil(total / pageSz),
      pageSize: pageSz,
      totalItems: total,
      hasNextPage: data.hasMore || false,
      hasPreviousPage: page > 1,
    },
  };
}
