// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React, { useEffect, useState } from 'react';
import {
  Alert,
  Container,
  Header,
  SpaceBetween,
  Box,
  Button,
  Table,
  Badge,
  Link,
} from '@cloudscape-design/components';
import iotMetricsService from '../../services/iotMetricsService';

export default function DevicePolicyList() {
  const [loading, setLoading] = useState(true);
  const [policies, setPolicies] = useState<any[]>([]);
  const [error, setError] = useState<string | null>(null);

  const fetchPolicies = async () => {
    try {
      setLoading(true);
      setError(null);
      const result = await iotMetricsService.listPolicies();
      setPolicies(result.items || []);
    } catch (err) {
      console.error('Failed to fetch policies:', err);
      setError('Failed to load IoT policies. The monitoring API may be unavailable.');
      setPolicies([]);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    fetchPolicies();
  }, []);

  const columnDefinitions = [
    {
      id: 'name',
      header: 'Policy Name',
      cell: (item: any) => (
        <Link href={`#/policy-details/${item.uid}`}>
          {item.name}
        </Link>
      ),
      isRowHeader: true,
    },
    {
      id: 'description',
      header: 'Description',
      cell: (item: any) => item.description,
    },
    {
      id: 'related_user_count',
      header: 'Attached Users',
      cell: (item: any) => (
        <Badge color="blue">{item.related_user_count}</Badge>
      ),
    },
    {
      id: 'created_at',
      header: 'Created',
      cell: (item: any) => item.created_at ? new Date(item.created_at).toLocaleString() : '-',
    },
  ];

  return (
    <Container
      header={
        <Header
          variant="h2"
          description="Manage IoT policies for device authentication, authorization, and access control."
          actions={
            <SpaceBetween direction="horizontal" size="xs">
              <Button iconName="refresh" onClick={fetchPolicies}>
                Refresh
              </Button>
              <Button variant="primary" disabled>
                Create Policy
              </Button>
            </SpaceBetween>
          }
          counter={error ? undefined : `(${policies.length})`}
        >
          IoT Policies
        </Header>
      }
    >
      {error ? (
        <Alert data-testid="iot-list-error" type="error">{error}</Alert>
      ) : (
        <Table
          columnDefinitions={columnDefinitions}
          items={policies}
          loadingText="Loading policies..."
          loading={loading}
          empty={
            <Box textAlign="center" color="inherit">
              <b>No policies found</b>
              <Box variant="p" color="inherit">
                No IoT policies are currently configured.
              </Box>
            </Box>
          }
        />
      )}
    </Container>
  );
}
