// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// spec 2026-10-27-fi-sweep-sm T2.3
//
// Each Device*List screen must show an error state when the service fails.
// Service is mocked at module level; individual test cases swap the mock return.

import React from "react";
import { render, screen, waitFor } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import createWrapper from "@cloudscape-design/components/test-utils/dom";

// ─── Mock the service so tests don't touch the network ───────────────────────

vi.mock("../../../services/iotMetricsService", () => ({
  default: {
    listPolicies: vi.fn(),
    listUsers: vi.fn(),
    listAlarms: vi.fn(),
    listSubscriptions: vi.fn(),
    listTopics: vi.fn(),
  },
}));

// Import after mock
import iotMetricsService from "../../../services/iotMetricsService";
import DevicePolicyList from "../DevicePolicyList";
import DeviceUserList from "../DeviceUserList";
import DeviceAlarmList from "../DeviceAlarmList";
import DeviceSubscriptionList from "../DeviceSubscriptionList";
import DeviceTopicList from "../DeviceTopicList";

const mockService = iotMetricsService as unknown as {
  listPolicies: ReturnType<typeof vi.fn>;
  listUsers: ReturnType<typeof vi.fn>;
  listAlarms: ReturnType<typeof vi.fn>;
  listSubscriptions: ReturnType<typeof vi.fn>;
  listTopics: ReturnType<typeof vi.fn>;
};

beforeEach(() => {
  vi.resetAllMocks();
});

// ─── DevicePolicyList ─────────────────────────────────────────────────────────

describe("DevicePolicyList — error state on fetch failure", () => {
  it("shows an error when listPolicies rejects", async () => {
    mockService.listPolicies.mockRejectedValue(new Error("Policies API unavailable"));
    render(<DevicePolicyList />);
    await waitFor(() => {
      expect(screen.getByTestId("iot-list-error")).toBeInTheDocument();
    });
  });

  it("shows no fabricated row and no header count when listPolicies rejects", async () => {
    mockService.listPolicies.mockRejectedValue(new Error("API down"));
    const { container } = render(<DevicePolicyList />);
    await waitFor(() => {
      expect(screen.getByTestId("iot-list-error")).toBeInTheDocument();
    });
    expect(screen.queryByText("AdminFullAccess")).not.toBeInTheDocument();
    // Counter must be absent in the header when showing an error (F2.2 suggestion).
    expect(createWrapper(container).findHeader()!.findCounter()).toBeNull();
  });

  it("renders items when listPolicies succeeds", async () => {
    mockService.listPolicies.mockResolvedValue({
      items: [{ uid: "p1", name: "FleetPolicy", description: "Fleet", related_user_count: 1 }],
      total: 1,
    });
    render(<DevicePolicyList />);
    await waitFor(() => {
      expect(screen.getByText("FleetPolicy")).toBeInTheDocument();
    });
  });
});

// ─── DeviceUserList ───────────────────────────────────────────────────────────

describe("DeviceUserList — error state on fetch failure", () => {
  it("shows an error when listUsers rejects", async () => {
    mockService.listUsers.mockRejectedValue(new Error("Users API unavailable"));
    render(<DeviceUserList />);
    await waitFor(() => {
      expect(screen.getByTestId("iot-list-error")).toBeInTheDocument();
    });
  });

  it("shows no fabricated row and no header count when listUsers rejects", async () => {
    mockService.listUsers.mockRejectedValue(new Error("API down"));
    const { container } = render(<DeviceUserList />);
    await waitFor(() => {
      expect(screen.getByTestId("iot-list-error")).toBeInTheDocument();
    });
    // Old fabrication: name 'admin'
    expect(screen.queryByText(/^admin$/)).not.toBeInTheDocument();
    expect(createWrapper(container).findHeader()!.findCounter()).toBeNull();
  });

  it("renders items when listUsers succeeds", async () => {
    mockService.listUsers.mockResolvedValue({
      items: [{ uid: "u1", name: "fleet_agent", status: "ENABLED", disconnect_after_in_seconds: 3600, refresh_after_in_seconds: 1800 }],
      total: 1,
    });
    render(<DeviceUserList />);
    await waitFor(() => {
      expect(screen.getByText("fleet_agent")).toBeInTheDocument();
    });
  });
});

// ─── DeviceAlarmList ──────────────────────────────────────────────────────────

describe("DeviceAlarmList — error state on fetch failure", () => {
  it("shows an error when listAlarms rejects", async () => {
    mockService.listAlarms.mockRejectedValue(new Error("Alarms API unavailable"));
    render(<DeviceAlarmList />);
    await waitFor(() => {
      expect(screen.getByTestId("iot-list-error")).toBeInTheDocument();
    });
  });

  it("shows no fabricated row and no header count when listAlarms rejects", async () => {
    mockService.listAlarms.mockRejectedValue(new Error("API down"));
    const { container } = render(<DeviceAlarmList />);
    await waitFor(() => {
      expect(screen.getByTestId("iot-list-error")).toBeInTheDocument();
    });
    // Old fabrication: alarm_name 'HighConnectionCount'
    expect(screen.queryByText("HighConnectionCount")).not.toBeInTheDocument();
    expect(createWrapper(container).findHeader()!.findCounter()).toBeNull();
  });
});

// ─── DeviceSubscriptionList ───────────────────────────────────────────────────

describe("DeviceSubscriptionList — error state on fetch failure", () => {
  it("shows an error when listSubscriptions rejects", async () => {
    mockService.listSubscriptions.mockRejectedValue(new Error("Subscriptions API unavailable"));
    render(<DeviceSubscriptionList />);
    await waitFor(() => {
      expect(screen.getByTestId("iot-list-error")).toBeInTheDocument();
    });
  });

  it("shows no fabricated row and no header count when listSubscriptions rejects", async () => {
    mockService.listSubscriptions.mockRejectedValue(new Error("API down"));
    const { container } = render(<DeviceSubscriptionList />);
    await waitFor(() => {
      expect(screen.getByTestId("iot-list-error")).toBeInTheDocument();
    });
    // Old fabrication: topic_name 'fleet/vehicle/001/telemetry'
    expect(screen.queryByText("fleet/vehicle/001/telemetry")).not.toBeInTheDocument();
    expect(createWrapper(container).findHeader()!.findCounter()).toBeNull();
  });
});

// ─── DeviceTopicList ──────────────────────────────────────────────────────────

describe("DeviceTopicList — error state on fetch failure", () => {
  it("shows an error when listTopics rejects", async () => {
    mockService.listTopics.mockRejectedValue(new Error("Topics API unavailable"));
    render(<DeviceTopicList />);
    await waitFor(() => {
      expect(screen.getByTestId("iot-list-error")).toBeInTheDocument();
    });
  });

  it("shows no fabricated row and no header count when listTopics rejects", async () => {
    mockService.listTopics.mockRejectedValue(new Error("API down"));
    const { container } = render(<DeviceTopicList />);
    await waitFor(() => {
      expect(screen.getByTestId("iot-list-error")).toBeInTheDocument();
    });
    // Old fabrication: 'fleet/vehicle/001/telemetry' and 'fleet/alerts/emergency'
    expect(screen.queryByText("fleet/vehicle/001/telemetry")).not.toBeInTheDocument();
    expect(screen.queryByText("fleet/alerts/emergency")).not.toBeInTheDocument();
    expect(createWrapper(container).findHeader()!.findCounter()).toBeNull();
  });
});
