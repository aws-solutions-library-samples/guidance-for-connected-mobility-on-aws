// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// OEM1 enrollment and readiness panel. Moved unchanged out of
// VehicleDetailView.tsx (where it was inline since OEM1VehicleDetailView.tsx was
// merged into it on 2026-06-10) into its own file for the tab split of spec
// 2026-09-30-cms-vehicle-detail-ia (D3). Mounted by tabs/DetailsTab.tsx.

import React from 'react';
import { Button, Container, Header, SpaceBetween, StatusIndicator } from '@cloudscape-design/components';
import KeyValuePairs from '@cloudscape-design/components/key-value-pairs';
import type { VehicleItem } from '@/types/fleet-types';
import { getOEM1Status } from '@/types/fleet-types';
import { oem1RefreshStatus } from '@/api/oem1RefreshStatus';

function secondsSinceOEM1(iso: string | undefined): number | null {
  if (!iso) return null;
  const diff = Date.now() - new Date(iso).getTime();
  return diff >= 0 ? Math.floor(diff / 1000) : null;
}

interface OEM1EnrollmentPanelProps {
  vehicle: VehicleItem & { [k: string]: unknown };
  vin: string;
  canRefresh: boolean;
}

const OEM1EnrollmentPanel: React.FC<OEM1EnrollmentPanelProps> = ({ vehicle, vin, canRefresh }) => {
  const [refreshing, setRefreshing] = React.useState(false);
  const [refreshError, setRefreshError] = React.useState<string | null>(null);
  const [localRefreshedAt, setLocalRefreshedAt] = React.useState<string | undefined>(
    (vehicle as any).oem1_status_refreshed_at,
  );

  const status = getOEM1Status(vehicle);
  const secondsAgo = secondsSinceOEM1(localRefreshedAt);
  const isRateLimited = secondsAgo !== null && secondsAgo < 60;
  const refreshLabel = isRateLimited ? `Last refreshed ${secondsAgo}s ago` : 'Refresh now';

  const handleRefresh = React.useCallback(async () => {
    if (isRateLimited || refreshing) return;
    setRefreshing(true);
    setRefreshError(null);
    try {
      await oem1RefreshStatus({ vehicle_ids: [vin] });
      setLocalRefreshedAt(new Date().toISOString());
    } catch (err) {
      setRefreshError(err instanceof Error ? err.message : 'Refresh failed');
    } finally {
      setRefreshing(false);
    }
  }, [vin, isRateLimited, refreshing]);

  // "Retry enrollment" button removed (spec 2026-09-30-cms-vehicle-detail-ia
  // Task 6.1b): no handler exists for it, so it was a dead control.
  // "View enrollment history" link also removed: the anchor #enrollment-history-*
  // does not exist on any page; dead control per spec D4.
  const formatOptional = (v: string | number | undefined) => (v != null ? String(v) : '—');

  // Use actual fields present on OEM1 vehicle records.
  // M-MGR fields (oem1_enrollment_status, oem1_active_sku etc.) are only populated
  // for vehicles enrolled via the bulk-enroll flow. Most OEM1 vehicles have:
  // enrolledAt, lastSeenAt, status, oem1_status_refreshed_at.
  const enrolledAt = (vehicle as any).enrolledAt;
  const lastSeenAt = (vehicle as any).lastSeenAt;
  const vehicleStatus = (vehicle as any).status;
  const refreshedAt = (vehicle as any).oem1_status_refreshed_at || status.refreshedAt;

  const pairs = [
    { label: 'Enrollment status', value: enrolledAt ? 'Enrolled' : (formatOptional(status.enrollmentStatus) || 'Not enrolled') },
    { label: 'Enrolled at', value: enrolledAt ? new Date(enrolledAt).toLocaleString() : '—' },
    { label: 'Vehicle status', value: formatOptional(vehicleStatus) },
    { label: 'Last seen', value: lastSeenAt ? new Date(lastSeenAt).toLocaleString() : '—' },
    { label: 'Status refreshed at', value: refreshedAt ? new Date(refreshedAt).toLocaleString() : '—' },
    // M-MGR fields (populated when enrolled via bulk-enroll flow)
    ...(status.enrollmentStatus && status.enrollmentStatus !== 'UNKNOWN' ? [{ label: 'OEM1 enrollment status', value: formatOptional(status.enrollmentStatus) }] : []),
    ...((vehicle as any).oem1_active_sku ? [{ label: 'Active SKU', value: formatOptional((vehicle as any).oem1_active_sku) }] : []),
    ...(status.readiness ? [{ label: 'Readiness summary', value: formatOptional(status.readiness) }] : []),
  ];

  return (
    <Container
      data-testid="oem1-enrollment-panel"
      header={
        <Header
          variant="h2"
          actions={
            <SpaceBetween direction="horizontal" size="xs">
              {canRefresh && (
                <Button
                  data-testid="refresh-now-btn"
                  loading={refreshing}
                  disabled={isRateLimited}
                  onClick={handleRefresh}
                  iconName="refresh"
                >
                  {refreshLabel}
                </Button>
              )}
            </SpaceBetween>
          }
        >
          Off-board enrollment &amp; readiness
        </Header>
      }
    >
      <SpaceBetween size="m">
        <KeyValuePairs columns={3} items={pairs} />
        {refreshError && <StatusIndicator type="error">{refreshError}</StatusIndicator>}
      </SpaceBetween>
    </Container>
  );
};

export default OEM1EnrollmentPanel;
