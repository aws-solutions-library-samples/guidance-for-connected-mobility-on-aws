// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

export interface MetricStatistic {
  metric_name: string;
  value: number;
  unit: 'Count';
}

export interface MetricData {
  label: string;
  data: number[];
}

export interface MetricDataResponse {
  series: MetricData[];
  xaxis: number[];
}

export interface ChartSeries {
  label: string;
  data: { x: Date; y: number }[];
}

import { getSimulationApiBase } from '../utils/simulation-config';

export type StatisticsResponse = MetricStatistic[];

class IoTMetricsService {
  private get baseUrl() { return import.meta.env.VITE_IOT_API_BASE_URL || getSimulationApiBase(); }

  async getDeviceOverview(): Promise<StatisticsResponse> {
    try {
      const response = await fetch(`${this.baseUrl}/metrics/statistics`);
      if (!response.ok) throw new Error('API unavailable');
      return await response.json();
    } catch {
      // Return empty statistics when API is unavailable
      return [
        { metric_name: 'TotalConnections', value: 0, unit: 'Count' },
        { metric_name: 'ActiveConnections', value: 0, unit: 'Count' },
        { metric_name: 'TotalTopics', value: 0, unit: 'Count' },
        { metric_name: 'ActiveSubscriptions', value: 0, unit: 'Count' },
      ];
    }
  }

  async listConnections(filters?: any[], sorts?: any[], pageSize?: number, offset?: number): Promise<any> {
    try {
      const response = await fetch(`${this.baseUrl}/connections/list`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ filters: filters || [], sorts: sorts || [], pageSize, offset }),
      });
      if (!response.ok) throw new Error('API unavailable');
      const data = await response.json();

      // issues/2026-10-09-system-monitoring-zero-connections/:
      // The previous implementation stripped any client_id containing the
      // substring 'vehicle-001'/'vehicle-002' and any ip_address beginning
      // with '192.168.1.'. That filter was authored for a different
      // generator's synthetic data and never updated; it dropped legitimate
      // simulator connections, which left /system-monitoring reading 0
      // connections during a 3-vehicle sim. A "fake-data" filter belongs on
      // the backend, not here — pass the API's rows through unchanged.
      const items = data.items || [];
      return {
        items,
        totalCount: items.length,
      };
    } catch (error) {
      console.error('API call failed:', error);
      return {
        items: [],
        totalCount: 0
      };
    }
  }

  async listPolicies(filters?: any[], sorts?: any[], pageSize?: number, offset?: number): Promise<any> {
    const response = await fetch(`${this.baseUrl}/policies/list`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ filters: filters || [], sorts: sorts || [], pageSize, offset }),
    });
    if (!response.ok) throw new Error(`Policies API unavailable (${response.status})`);
    const data = await response.json();
    return { items: data.items || [], total: data.total || 0 };
  }

  async listUsers(filters?: any[], sorts?: any[], pageSize?: number, offset?: number): Promise<any> {
    const response = await fetch(`${this.baseUrl}/users/list`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ filters: filters || [], sorts: sorts || [], pageSize, offset }),
    });
    if (!response.ok) throw new Error(`Users API unavailable (${response.status})`);
    const data = await response.json();
    return { items: data.items || [], total: data.total || 0 };
  }

  async listAlarms(filters?: any[], sorts?: any[], pageSize?: number, offset?: number): Promise<any> {
    const response = await fetch(`${this.baseUrl}/alarms/list`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ filters: filters || [], sorts: sorts || [], pageSize, offset }),
    });
    if (!response.ok) throw new Error(`Alarms API unavailable (${response.status})`);
    const data = await response.json();
    return { items: data.items || [], total: data.total || 0 };
  }

  async listSubscriptions(filters?: any[], sorts?: any[], pageSize?: number, offset?: number): Promise<any> {
    const response = await fetch(`${this.baseUrl}/subscriptions/list`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ filters: filters || [], sorts: sorts || [], pageSize, offset }),
    });
    if (!response.ok) throw new Error(`Subscriptions API unavailable (${response.status})`);
    const data = await response.json();
    return { items: data.items || [], total: data.total || 0 };
  }

  async listTopics(filters?: any[], sorts?: any[], pageSize?: number, offset?: number): Promise<any> {
    const response = await fetch(`${this.baseUrl}/topics/list`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ filters: filters || [], sorts: sorts || [], pageSize, offset }),
    });
    if (!response.ok) throw new Error(`Topics API unavailable (${response.status})`);
    const data = await response.json();
    return { items: data.items || [], total: data.total || 0 };
  }

  convertChartData(response: MetricDataResponse): ChartSeries[] {
    return response.series.map(series => ({
      label: series.label,
      data: series.data.map((value, index) => ({
        x: new Date(response.xaxis[index]),
        y: value
      }))
    }));
  }
}

const iotMetricsService = new IoTMetricsService();
export default iotMetricsService;
