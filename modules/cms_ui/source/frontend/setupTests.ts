// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import '@testing-library/jest-dom';

// Unit tests have no network. A component that calls the global fetch itself
// (VehicleDTCsTable does) otherwise opens a real socket to a mocked endpoint such
// as http://localhost/. When that settles after the file's jsdom environment is
// torn down, its setState throws "window is not defined" as an unhandled
// rejection, and vitest fails the run even though every test passed
// (issues/2026-12-15-cms-frontend-vitest-41-failing). Fail at once instead, with
// the TypeError a refused connection already gave these components. A test that
// mocks fetch (vi.stubGlobal, vi.spyOn, assignment) replaces this as before.
globalThis.fetch = ((input: RequestInfo | URL) =>
  Promise.reject(
    new TypeError(`fetch failed: unit tests have no network (${String(input)})`),
  )) as typeof fetch;
