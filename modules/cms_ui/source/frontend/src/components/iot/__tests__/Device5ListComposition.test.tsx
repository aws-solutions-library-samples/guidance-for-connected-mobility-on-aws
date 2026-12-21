// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// spec 2026-10-27-fi-sweep-sm F1.4
//
// Composition tests: real iotMetricsService + failing global fetch.
// Reviewer probe M1 was: five screens with real service and fetch returning 503
// → no error Alert, empty state shown (service was swallowing the throw).
// These tests lock that the screens DO show the error Alert and do NOT show
// the empty-state text after the F1.4 fix.
//
// NOTE: do NOT vi.mock("../../../services/iotMetricsService") here — the real
// service is under test. Only simulation-config is mocked so baseUrl resolves.

import React from "react";
import { render, screen, waitFor } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach } from "vitest";

// Mock simulation-config so the service's baseUrl is deterministic.
vi.mock("../../../utils/simulation-config", () => ({
  getSimulationApiBase: () => "http://test-api.example.com",
}));

import DevicePolicyList from "../DevicePolicyList";
import DeviceUserList from "../DeviceUserList";
import DeviceAlarmList from "../DeviceAlarmList";
import DeviceSubscriptionList from "../DeviceSubscriptionList";
import DeviceTopicList from "../DeviceTopicList";

const g = globalThis as unknown as { fetch: ReturnType<typeof vi.fn> };

const fetchReturns503 = () =>
  Promise.resolve({ ok: false, status: 503 } as Response);

const fetchThrowsNetwork = () =>
  Promise.reject(new Error("Failed to fetch"));

beforeEach(() => {
  g.fetch = vi.fn();
  vi.spyOn(console, "error").mockImplementation(() => {});
});

// ─── DevicePolicyList ─────────────────────────────────────────────────────────

describe("DevicePolicyList — real service, failing fetch", () => {
  it("shows error Alert and no empty-state text on 503", async () => {
    g.fetch.mockReturnValue(fetchReturns503());
    render(<DevicePolicyList />);
    await waitFor(() => {
      expect(screen.getByTestId("iot-list-error")).toBeInTheDocument();
    });
    expect(screen.queryByText("No policies found")).not.toBeInTheDocument();
    expect(screen.queryByText("No IoT policies are currently configured.")).not.toBeInTheDocument();
  });

  it("shows error Alert and no empty-state text on network error", async () => {
    g.fetch.mockReturnValue(fetchThrowsNetwork());
    render(<DevicePolicyList />);
    await waitFor(() => {
      expect(screen.getByTestId("iot-list-error")).toBeInTheDocument();
    });
    expect(screen.queryByText("No policies found")).not.toBeInTheDocument();
  });
});

// ─── DeviceUserList ───────────────────────────────────────────────────────────

describe("DeviceUserList — real service, failing fetch", () => {
  it("shows error Alert and no empty-state text on 503", async () => {
    g.fetch.mockReturnValue(fetchReturns503());
    render(<DeviceUserList />);
    await waitFor(() => {
      expect(screen.getByTestId("iot-list-error")).toBeInTheDocument();
    });
    expect(screen.queryByText("No users found")).not.toBeInTheDocument();
    expect(screen.queryByText("No IoT users are currently configured.")).not.toBeInTheDocument();
  });

  it("shows error Alert and no empty-state text on network error", async () => {
    g.fetch.mockReturnValue(fetchThrowsNetwork());
    render(<DeviceUserList />);
    await waitFor(() => {
      expect(screen.getByTestId("iot-list-error")).toBeInTheDocument();
    });
    expect(screen.queryByText("No users found")).not.toBeInTheDocument();
  });
});

// ─── DeviceAlarmList ──────────────────────────────────────────────────────────

describe("DeviceAlarmList — real service, failing fetch", () => {
  it("shows error Alert and no empty-state text on 503", async () => {
    g.fetch.mockReturnValue(fetchReturns503());
    render(<DeviceAlarmList />);
    await waitFor(() => {
      expect(screen.getByTestId("iot-list-error")).toBeInTheDocument();
    });
    expect(screen.queryByText("No alarms found")).not.toBeInTheDocument();
    expect(screen.queryByText("No CloudWatch alarms are currently configured.")).not.toBeInTheDocument();
  });

  it("shows error Alert and no empty-state text on network error", async () => {
    g.fetch.mockReturnValue(fetchThrowsNetwork());
    render(<DeviceAlarmList />);
    await waitFor(() => {
      expect(screen.getByTestId("iot-list-error")).toBeInTheDocument();
    });
    expect(screen.queryByText("No alarms found")).not.toBeInTheDocument();
  });
});

// ─── DeviceSubscriptionList ───────────────────────────────────────────────────

describe("DeviceSubscriptionList — real service, failing fetch", () => {
  it("shows error Alert and no empty-state text on 503", async () => {
    g.fetch.mockReturnValue(fetchReturns503());
    render(<DeviceSubscriptionList />);
    await waitFor(() => {
      expect(screen.getByTestId("iot-list-error")).toBeInTheDocument();
    });
    expect(screen.queryByText("No subscriptions found")).not.toBeInTheDocument();
    expect(screen.queryByText("No MQTT subscriptions are currently active.")).not.toBeInTheDocument();
  });

  it("shows error Alert and no empty-state text on network error", async () => {
    g.fetch.mockReturnValue(fetchThrowsNetwork());
    render(<DeviceSubscriptionList />);
    await waitFor(() => {
      expect(screen.getByTestId("iot-list-error")).toBeInTheDocument();
    });
    expect(screen.queryByText("No subscriptions found")).not.toBeInTheDocument();
  });
});

// ─── DeviceTopicList ──────────────────────────────────────────────────────────

describe("DeviceTopicList — real service, failing fetch", () => {
  it("shows error Alert and no empty-state text on 503", async () => {
    g.fetch.mockReturnValue(fetchReturns503());
    render(<DeviceTopicList />);
    await waitFor(() => {
      expect(screen.getByTestId("iot-list-error")).toBeInTheDocument();
    });
    expect(screen.queryByText("No topics found")).not.toBeInTheDocument();
    expect(screen.queryByText("No MQTT topics are currently configured.")).not.toBeInTheDocument();
  });

  it("shows error Alert and no empty-state text on network error", async () => {
    g.fetch.mockReturnValue(fetchThrowsNetwork());
    render(<DeviceTopicList />);
    await waitFor(() => {
      expect(screen.getByTestId("iot-list-error")).toBeInTheDocument();
    });
    expect(screen.queryByText("No topics found")).not.toBeInTheDocument();
  });
});
