// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Edit Fleet renders only its form inside the app shell
// (issue 2026-10-02-fi-dead-controls-and-overclaiming-copy). The separate Associate Vehicles page
// these tests also covered was deleted; Fleet Details' modal is the working copy
// (issue 2026-10-03-associate-vehicles-writes-nothing). Rendered, not read from source:
// - no second top navigation, heading, breadcrumb trail or help panel, and no Info link that
//   opens nothing;
// - the forms still work: the fleet comes from the URL hash, submit sends the request, Cancel
//   leaves for Fleets.

import React from "react";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../../../utils/authFetch", () => ({ authFetch: vi.fn() }));
vi.mock("../../../config/api", () => ({
  getRuntimeConfig: () => ({ apiEndpoint: "https://api.example.com/" }),
  getApiEndpoint: () => "https://api.example.com/",
  isDemoMode: () => false,
}));

import { authFetch } from "../../../utils/authFetch";
import { EditFleetPage } from "../edit-fleet/EditFleetPage";
import { CreateFleetPage } from "../create-fleet/CreateFleetPage";
import { UI_ROUTES } from "@/utils/constants";

const mockFetch = vi.mocked(authFetch);
const json = (body: unknown, status = 200) =>
  Promise.resolve(new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } }));

/** Where Cancel lands: Fleets, with the hash it was given. */
function FleetsPage() {
  const { hash } = useLocation();
  return <div>FLEETS PAGE{hash}</div>;
}

function renderAt(path: string, page: React.ReactElement) {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route path={path} element={page} />
        <Route path={UI_ROUTES.FLEET_MANAGEMENT} element={<FleetsPage />} />
      </Routes>
    </MemoryRouter>,
  );
}

/**
 * Cancel and submit act through onClick only: both render as type="button" (formAction="none").
 * Cancel used to be a submit button, so its click also fired a native submit, which called
 * onSubmit(undefined) and threw. The primary must stay type="button" too: with no submit button in
 * the form, Enter in a field does nothing; with the primary as a submit button, Enter would submit.
 */
function expectButtonsDontSubmitNatively() {
  expect(screen.getByTestId("create").getAttribute("type")).toBe("button");
  expect(screen.getByRole("button", { name: "Cancel" }).getAttribute("type")).toBe("button");
}

/**
 * The chrome the pages used to render a second copy of. The shell isn't rendered here, so any
 * heading carrying the page's name, at any level, is the duplicate.
 */
function expectOnlyTheForm(container: HTMLElement, pageName: RegExp) {
  expect(container.querySelectorAll("h1")).toHaveLength(0);
  expect(screen.queryAllByRole("heading", { name: pageName })).toHaveLength(0);
  expect(screen.queryByText("Connected Mobility Intelligence")).toBeNull();
  expect(screen.queryByRole("navigation")).toBeNull(); // breadcrumbs and top navigation
  // Cloudscape renders an href-less Link as a button, so look for the text, not a role.
  expect(screen.queryByText("Info")).toBeNull();
  expect(screen.queryByRole("button", { name: /^(User|Settings)$/ })).toBeNull();
  expect(container.textContent).not.toMatch(/TODO|User Guide for CMS/);
}

beforeEach(() => {
  mockFetch.mockReset();
  window.location.hash = "#FLEET-1";
  window.scrollTo = vi.fn() as unknown as typeof window.scrollTo; // useLocationHash scrolls; jsdom lacks it
  Element.prototype.scrollIntoView = vi.fn(); // Create Fleet scrolls to a field that fails validation
});
afterEach(() => {
  window.location.hash = "";
});

describe("Edit Fleet", () => {
  it("renders only its form, loaded from main_api's {fleet: {...}} for the fleet in the URL hash", async () => {
    mockFetch.mockImplementation(() => json({ fleet: { fleetId: "FLEET-1", name: "Fleet One", description: "First fleet" } }));
    const { container } = renderAt(UI_ROUTES.FLEET_EDIT, <EditFleetPage />);
    // It read the top level, so both loaded empty
    // (issue 2026-10-02-placeholder-pages-and-edit-fleet-load).
    await screen.findByDisplayValue("Fleet One");
    expect(screen.getByDisplayValue("First fleet")).toBeInTheDocument();
    expect(String(mockFetch.mock.calls[0][0])).toBe("https://api.example.com/api/v1/fleets/FLEET-1");
    expectOnlyTheForm(container, /edit fleet/i);
    // No Tags panel: main_api's PUT saves only name, description and status.
    expect(screen.queryByText("Tags")).toBeNull();
    expectButtonsDontSubmitNatively();
  });

  it("its first paint, before any effect runs, is the loading state, not an empty form", () => {
    // A browser paints once before useEffect starts the load; a server render shows that paint.
    const html = renderToStaticMarkup(
      <MemoryRouter initialEntries={[UI_ROUTES.FLEET_EDIT]}>
        <EditFleetPage />
      </MemoryRouter>,
    );
    expect(html).toContain("Loading ...");
    expect(html).not.toContain('data-testid="create"');
  });

  it("shows nothing it could save over while the fleet is loading", () => {
    mockFetch.mockImplementation(() => new Promise<Response>(() => undefined));
    renderAt(UI_ROUTES.FLEET_EDIT, <EditFleetPage />);
    expect(screen.getByText("Loading ...")).toBeInTheDocument();
    expect(screen.queryByTestId("create")).toBeNull();
  });

  it.each([
    ["403", () => json({ error: "Access denied" }, 403), "Your account can't view this fleet."],
    ["404", () => json({ error: "Fleet FLEET-1 not found" }, 404), "This fleet doesn't exist."],
    ["a body with no fleet", () => json({ name: "Fleet One" }), "Couldn't load this fleet."],
    ["a failed request", () => Promise.reject(new Error("offline")), "Couldn't load this fleet."],
  ])("a load that fails (%s) says why and shows no form to save", async (_label, answer, reason) => {
    mockFetch.mockImplementation(answer as () => Promise<Response>);
    renderAt(UI_ROUTES.FLEET_EDIT, <EditFleetPage />);
    expect(await screen.findByText(reason)).toBeInTheDocument();
    expect(screen.queryByTestId("create")).toBeNull();
    expect(screen.queryByRole("textbox")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Back to Fleets" }));
    expect(await screen.findByText("FLEETS PAGE")).toBeInTheDocument();
    expect(mockFetch.mock.calls.filter(([, i]) => i?.method === "PUT")).toHaveLength(0);
  });

  it("with no fleet in the URL, says so and loads nothing", async () => {
    window.location.hash = "";
    mockFetch.mockImplementation(() => json({ fleet: { name: "x" } }));
    renderAt(UI_ROUTES.FLEET_EDIT, <EditFleetPage />);
    expect(await screen.findByText(/No fleet was selected/)).toBeInTheDocument();
    expect(mockFetch).not.toHaveBeenCalled();
  });

  it("escapes the fleet id from the URL in both requests", async () => {
    window.location.hash = "#a/b?c";
    mockFetch.mockImplementation((_u, init) => (init?.method === "PUT" ? json({}) : json({ fleet: { name: "Fleet One" } })));
    renderAt(UI_ROUTES.FLEET_EDIT, <EditFleetPage />);
    await screen.findByDisplayValue("Fleet One");
    fireEvent.click(screen.getByTestId("create"));
    await waitFor(() => expect(mockFetch.mock.calls.some(([, i]) => i?.method === "PUT")).toBe(true));
    for (const [url] of mockFetch.mock.calls) expect(String(url)).toBe("https://api.example.com/api/v1/fleets/a%2Fb%3Fc");
  });

  it("a refused save says only platform admins can edit fleets", async () => {
    mockFetch.mockImplementation((_u, init) => (init?.method === "PUT" ? json({ error: "Only platform admins can update fleets" }, 403) : json({ fleet: { name: "Fleet One" } })));
    renderAt(UI_ROUTES.FLEET_EDIT, <EditFleetPage />);
    await screen.findByDisplayValue("Fleet One");
    fireEvent.click(screen.getByTestId("create"));
    expect(await screen.findByText("Only platform admins can edit fleets.")).toBeInTheDocument();
  });

  it("submit sends the edit for that fleet", async () => {
    mockFetch.mockImplementation((_u, init) => (init?.method === "PUT" ? json({}) : json({ fleet: { name: "Fleet One", description: "First fleet", status: "paused" } })));
    renderAt(UI_ROUTES.FLEET_EDIT, <EditFleetPage />);
    await screen.findByDisplayValue("Fleet One");
    fireEvent.click(screen.getByTestId("create"));
    await waitFor(() => expect(mockFetch.mock.calls.some(([, init]) => init?.method === "PUT")).toBe(true));
    const [url, init] = mockFetch.mock.calls.find(([, i]) => i?.method === "PUT")!;
    expect(String(url)).toBe("https://api.example.com/api/v1/fleets/FLEET-1");
    // The loaded fields go back unchanged, so an untouched save changes nothing. status must be
    // sent: main_api's PUT always declares #status and DynamoDB rejects it unused (a 500, live-confirmed).
    expect(JSON.parse(String(init!.body))).toMatchObject({ id: "FLEET-1", entry: { name: "Fleet One", description: "First fleet", status: "paused" } });
    expect(mockFetch.mock.calls.filter(([, i]) => i?.method === "PUT")).toHaveLength(1);
  });

  it("Cancel goes back to Fleets", async () => {
    mockFetch.mockImplementation(() => json({ fleet: { name: "Fleet One", description: "" } }));
    renderAt(UI_ROUTES.FLEET_EDIT, <EditFleetPage />);
    await screen.findByDisplayValue("Fleet One");
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(await screen.findByText("FLEETS PAGE")).toBeInTheDocument();
    // Cancel doesn't also submit the form.
    expect(mockFetch.mock.calls.filter(([, i]) => i?.method === "PUT")).toHaveLength(0);
  });
});

/** Create Fleet's Fleet Name input: the first text field (the source picker's inputs are radios). */
const nameInput = (container: HTMLElement) => container.querySelector<HTMLInputElement>('input[type="text"]:not([disabled])')!;

describe("Create Fleet", () => {
  const posts = () => mockFetch.mock.calls.filter(([u, i]) => i?.method === "POST" && String(u).endsWith("/api/v1/fleets"));
  const answer = () => mockFetch.mockImplementation((_u, init) => (init?.method === "POST" ? json({ fleetId: "FLEET-NEW" }) : json({ fleets: [], items: [] })));

  it("has no Tags panel (the create request stores no tags), no Info link, and buttons that don't submit natively", async () => {
    answer();
    renderAt(UI_ROUTES.FLEET_CREATE, <CreateFleetPage />);
    await screen.findByText("Fleet Name");
    expect(screen.queryByText("Tags")).toBeNull();
    expect(screen.queryByText("Info")).toBeNull();
    expectButtonsDontSubmitNatively();
  });

  it("the Create fleet button sends one create request", async () => {
    answer();
    const { container } = renderAt(UI_ROUTES.FLEET_CREATE, <CreateFleetPage />);
    await screen.findByText("Fleet Name");
    fireEvent.change(nameInput(container), { target: { value: "Test Fleet" } });
    fireEvent.click(screen.getByTestId("create"));
    await waitFor(() => expect(posts()).toHaveLength(1));
    expect(JSON.parse(String(posts()[0][1]!.body)).entry).toMatchObject({ name: "Test Fleet" });
  });

  it("Enter in the form (a browser submits it, having one text field) validates, then creates once", async () => {
    answer();
    const { container } = renderAt(UI_ROUTES.FLEET_CREATE, <CreateFleetPage />);
    await screen.findByText("Fleet Name");
    const form = container.querySelector("form")!;
    // Empty name: validation stops it.
    fireEvent.submit(form);
    await screen.findByText("Fleet Name is required.");
    expect(posts()).toHaveLength(0);
    fireEvent.change(nameInput(container), { target: { value: "Test Fleet" } });
    fireEvent.submit(form);
    await waitFor(() => expect(posts()).toHaveLength(1));
  });

  it("a second submit while the first create is in flight sends nothing", async () => {
    let finish: (r: Response) => void = () => undefined;
    mockFetch.mockImplementation((_u, init) =>
      init?.method === "POST" ? new Promise<Response>((r) => { finish = r; }) : json({ fleets: [], items: [] }));
    const { container } = renderAt(UI_ROUTES.FLEET_CREATE, <CreateFleetPage />);
    await screen.findByText("Fleet Name");
    fireEvent.change(nameInput(container), { target: { value: "Test Fleet" } });
    const form = container.querySelector("form")!;
    fireEvent.submit(form);
    fireEvent.submit(form);
    await waitFor(() => expect(posts()).toHaveLength(1));
    await new Promise((r) => setTimeout(r, 50));
    expect(posts()).toHaveLength(1);
    await act(async () => finish(new Response(JSON.stringify({ fleetId: "FLEET-NEW" }), { status: 200 })));
    await screen.findByText(/Continue|Close/);
  });

  it("after a failed create, the form can submit again", async () => {
    let calls = 0;
    mockFetch.mockImplementation((_u, init) => {
      if (init?.method !== "POST") return json({ fleets: [], items: [] });
      calls += 1;
      return calls === 1 ? Promise.reject(new Error("offline")) : json({ fleetId: "FLEET-NEW" });
    });
    const { container } = renderAt(UI_ROUTES.FLEET_CREATE, <CreateFleetPage />);
    await screen.findByText("Fleet Name");
    fireEvent.change(nameInput(container), { target: { value: "Test Fleet" } });
    fireEvent.submit(container.querySelector("form")!);
    await waitFor(() => expect(posts()).toHaveLength(1));
    // The failure is reported; dismiss it and try again.
    await waitFor(() => expect(container.querySelector("form")).not.toBeNull());
    const close = screen.queryByRole("button", { name: "Close" });
    if (close) fireEvent.click(close);
    await waitFor(() => expect(container.querySelector("form")).not.toBeNull());
    if (!nameInput(container).value) fireEvent.change(nameInput(container), { target: { value: "Test Fleet" } });
    fireEvent.submit(container.querySelector("form")!);
    await waitFor(() => expect(posts()).toHaveLength(2));
  });

  it("Cancel sends nothing", async () => {
    answer();
    renderAt(UI_ROUTES.FLEET_CREATE, <CreateFleetPage />);
    await screen.findByText("Fleet Name");
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await new Promise((r) => setTimeout(r, 50));
    expect(posts()).toHaveLength(0);
  });
});
