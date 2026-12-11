import React, { useState, useEffect } from 'react';
import {
  Container,
  Header,
  SpaceBetween,
  KeyValuePairs,
  StatusIndicator,
  Box,
  Grid,
  Button,
} from '@cloudscape-design/components';
import iotMetricsService from '../../services/iotMetricsService';

export default function DeviceStatusOverview() {
  const [statistics, setStatistics] = useState([]);
  const [connections, setConnections] = useState([]);
  const [loading, setLoading] = useState(true);

  const loadData = async () => {
    try {
      setLoading(true);
      const [stats, conns] = await Promise.all([
        iotMetricsService.getDeviceOverview(),
        iotMetricsService.listConnections()
      ]);
      setStatistics(stats);
      setConnections(conns.items || []);
    } catch (error) {
      console.error('Failed to load overview data:', error);
      // issues/2026-10-09-system-monitoring-zero-connections/: the previous
      // fallback silently substituted a plausible-looking 2/1/1/1 KPI set,
      // which is the "fabricated records" defect class the IG review flagged
      // on #21 fm-analytics. Fall through to the honest empty state instead:
      // zero stats + an empty connection list render as "0 connections" and
      // the empty-state card below says "No devices currently connected",
      // not a made-up count.
      setStatistics([]);
      setConnections([]);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    loadData();
  }, []);

  const connectedDevices = connections.filter(c => c.status === 'CONNECTED');
  const disconnectedDevices = connections.filter(c => c.status === 'DISCONNECTED');

  return (
    <Container
      header={
        <Header
          variant="h2"
          actions={
            <Button onClick={loadData} loading={loading}>
              Refresh
            </Button>
          }
        >
          Device Status Overview
        </Header>
      }
    >
      <SpaceBetween size="l">
        {/* High-level metrics */}
        <KeyValuePairs
          columns={4}
          items={[
            { label: 'Total Connections', value: connections.length.toLocaleString() },
            { label: 'Active Connections', value: connectedDevices.length.toLocaleString() },
            { label: 'Disconnected', value: disconnectedDevices.length.toLocaleString() },
            { label: 'Connection Rate', value: connections.length > 0 ? `${Math.round((connectedDevices.length / connections.length) * 100)}%` : '0%' },
          ]}
        />

        {/* Device status breakdown */}
        <Grid gridDefinition={[{ colspan: 6 }, { colspan: 6 }]}>
          {/* A section of the Device Status Overview container, not a container inside it. */}
          <SpaceBetween size="s">
            <Header variant="h3" counter={`(${connectedDevices.length})`}>
              Connected Devices
            </Header>
            {connectedDevices.length > 0 ? (
              <SpaceBetween size="s">
                {connectedDevices.slice(0, 10).map(device => (
                  <Box key={device.client_id}>
                    <StatusIndicator type="success">
                      <strong>{device.thing_name || device.client_id}</strong>
                      <br />
                      <small style={{ color: '#5f6b7a' }}>
                        {device.client_id} • {device.ip_address} • {device.protocol}
                      </small>
                    </StatusIndicator>
                  </Box>
                ))}
                {connectedDevices.length > 10 && (
                  <Box color="text-body-secondary" textAlign="center">
                    <Button variant="link">
                      View all {connectedDevices.length} connected devices
                    </Button>
                  </Box>
                )}
              </SpaceBetween>
            ) : (
              <Box color="text-body-secondary" textAlign="center" padding="l">
                <StatusIndicator type="info">
                  No devices currently connected
                </StatusIndicator>
                <br />
                <small>Devices will appear here when they connect to IoT Core</small>
              </Box>
            )}
          </SpaceBetween>

          {/* A section of the Device Status Overview container, not a container inside it. */}
          <SpaceBetween size="s">
            <Header variant="h3" counter={`(${disconnectedDevices.length})`}>
              Recent Disconnections
            </Header>
            {disconnectedDevices.length > 0 ? (
              <SpaceBetween size="s">
                {disconnectedDevices.slice(0, 10).map(device => (
                  <Box key={device.client_id}>
                    <StatusIndicator type="stopped">
                      <strong>{device.thing_name || device.client_id}</strong>
                      <br />
                      <small style={{ color: '#5f6b7a' }}>
                        {device.client_id} • {device.ip_address} • {device.protocol}
                      </small>
                    </StatusIndicator>
                  </Box>
                ))}
                {disconnectedDevices.length > 10 && (
                  <Box color="text-body-secondary" textAlign="center">
                    <Button variant="link">
                      View all {disconnectedDevices.length} disconnected devices
                    </Button>
                  </Box>
                )}
              </SpaceBetween>
            ) : (
              <Box color="text-body-secondary" textAlign="center" padding="l">
                <StatusIndicator type="success">
                  No recent disconnections
                </StatusIndicator>
                <br />
                <small>All devices are maintaining stable connections</small>
              </Box>
            )}
          </SpaceBetween>
        </Grid>
      </SpaceBetween>
    </Container>
  );
}
