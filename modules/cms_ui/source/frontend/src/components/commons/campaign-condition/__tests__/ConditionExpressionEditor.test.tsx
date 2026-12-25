// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Unit tests for ConditionExpressionEditor + useValidateDebounced (spec 2026-12-02 §D7, T7.1b).
//
// Fetcher is injected via the component prop — authFetch is never called directly.
//
// Mutants caught by this suite:
//   M-B1 (hook never calls):        comment out the fetch call → tests 2, 4 fail.
//   M-B2 (no debounce):             remove timer → test 7 fails (called >2 times).
//   M-B3 (component swallows errs): hard-code errors=[] → test 4 fails.
//   M-B4 (stale response guard):    remove `if (stale) return` → test 9 fails.

import React, { useState } from 'react';
import { act, render, screen, waitFor } from '@testing-library/react';
import createWrapper from '@cloudscape-design/components/test-utils/dom';
import { describe, it, expect, vi, afterEach } from 'vitest';

import { ConditionExpressionEditor } from '../ConditionExpressionEditor';
import type { ValidateResult } from '../useValidateDebounced';

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

/** All-clear ValidateResult shape returned by the server on a clean expression. */
const BASE_RESULT: ValidateResult = {
  ok: true,
  errors: [],
  warnings: [],
  tree: null,
  depth: null,
  display: '',
  partitions: [],
};

/** Build a fake Response from a ValidateResult body. */
function makeResponse(body: ValidateResult, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => body,
  } as unknown as Response;
}

/** Default props so individual tests only override what they need. */
const DEFAULT_PROPS: Pick<
  React.ComponentProps<typeof ConditionExpressionEditor>,
  'campaignName' | 'restrictToDecoderManifest' | 'signalsToCollect' | 'schemeType' | 'debounceMs'
> = {
  campaignName: 'test-campaign',
  restrictToDecoderManifest: 'dm-1',
  signalsToCollect: [1],
  schemeType: 'CONDITION_BASED',
  debounceMs: 10,
};

/**
 * Controlled wrapper. Manages `value` state so the textarea behaves like a
 * real controlled input. Extra props (fetcher, debounceMs, schemeType) flow
 * through to the component.
 */
function Wrapper({
  initialValue = '',
  ...rest
}: Partial<React.ComponentProps<typeof ConditionExpressionEditor>> & {
  initialValue?: string;
}) {
  const [value, setValue] = useState(initialValue);
  return (
    <ConditionExpressionEditor
      value={value}
      onChange={setValue}
      {...DEFAULT_PROPS}
      {...rest}
    />
  );
}

/** Convenience: get the Cloudscape Textarea wrapper from the document. */
function getTextareaWrapper() {
  return createWrapper(document.body).findTextarea()!;
}

/** Type a value into the Cloudscape Textarea (triggers onChange → re-render). */
function typeValue(value: string) {
  getTextareaWrapper().setTextareaValue(value);
}

afterEach(() => {
  vi.restoreAllMocks();
});

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

describe('ConditionExpressionEditor', () => {
  /**
   * test_renders_initial_without_fetch
   * Mount with empty value. Fetcher must NOT be called.
   * Catches M-B1 indirectly: if the hook ignores body=null guard and calls anyway, test fails.
   */
  it('test_renders_initial_without_fetch', async () => {
    const fetcher = vi.fn();
    render(<Wrapper initialValue="" fetcher={fetcher} />);

    // Allow any debounce to settle
    await act(async () => {
      await new Promise((r) => setTimeout(r, 50));
    });

    expect(fetcher).not.toHaveBeenCalled();
    // No error UI
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  /**
   * test_calls_validate_after_debounce
   * Type an expression; after the debounce fires the fetcher is called once
   * with POST to .../campaigns/validate and the body carries the expression.
   * Catches M-B1: if fetch is commented out, fetcher is never called.
   */
  it('test_calls_validate_after_debounce', async () => {
    const fetcher = vi.fn().mockResolvedValue(makeResponse(BASE_RESULT));
    render(<Wrapper initialValue="" fetcher={fetcher} />);

    typeValue('signal(1) > 50');

    await waitFor(() => expect(fetcher).toHaveBeenCalledTimes(1), { timeout: 500 });

    const [url, init] = fetcher.mock.calls[0] as [string, RequestInit];
    expect(url).toContain('campaigns/validate');
    expect((init as RequestInit).method).toBe('POST');

    const bodyObj = JSON.parse((init as RequestInit).body as string);
    expect(bodyObj.collectionScheme.conditionExpression).toBe('signal(1) > 50');
  });

  /**
   * test_does_not_call_on_time_based_scheme
   * TIME_BASED campaigns must never trigger a validation call.
   */
  it('test_does_not_call_on_time_based_scheme', async () => {
    const fetcher = vi.fn();
    render(<Wrapper initialValue="" schemeType="TIME_BASED" fetcher={fetcher} />);

    typeValue('signal(1) > 50');

    // Wait longer than debounce to confirm no call fires
    await act(async () => {
      await new Promise((r) => setTimeout(r, 100));
    });

    expect(fetcher).not.toHaveBeenCalled();
  });

  /**
   * test_shows_api_errors
   * When the server returns ok:false with errors, each error code and message
   * must appear in the DOM.
   * Catches M-B1 (no fetch → no result → no error UI) and M-B3 (errors=[]).
   */
  it('test_shows_api_errors', async () => {
    const errorResult: ValidateResult = {
      ...BASE_RESULT,
      ok: false,
      errors: [{ code: 'CONDITION_SYNTAX', message: 'oops' }],
    };
    const fetcher = vi.fn().mockResolvedValue(makeResponse(errorResult, 400));
    render(<Wrapper initialValue="" fetcher={fetcher} />);

    typeValue('bad expression');

    await waitFor(() => expect(screen.getByText('CONDITION_SYNTAX')).toBeInTheDocument(), {
      timeout: 500,
    });
    expect(screen.getByText('oops')).toBeInTheDocument();
  });

  /**
   * test_shows_api_warnings
   * When the server returns ok:true with warnings, each warning code and message
   * must appear in the DOM.
   */
  it('test_shows_api_warnings', async () => {
    const warnResult: ValidateResult = {
      ...BASE_RESULT,
      ok: true,
      warnings: [{ code: 'SIGNAL_UNDECODABLE', message: 'x' }],
    };
    const fetcher = vi.fn().mockResolvedValue(makeResponse(warnResult));
    render(<Wrapper initialValue="" fetcher={fetcher} />);

    typeValue('signal(1) > 10');

    await waitFor(() => expect(screen.getByText('SIGNAL_UNDECODABLE')).toBeInTheDocument(), {
      timeout: 500,
    });
    expect(screen.getByText('x')).toBeInTheDocument();
  });

  /**
   * test_shows_display_as_constraint
   * The API's `display` string (expression with signal names substituted)
   * must appear near the textarea field.
   */
  it('test_shows_display_as_constraint', async () => {
    const displayResult: ValidateResult = {
      ...BASE_RESULT,
      ok: true,
      display: 'EngineSpeed (1) > 50',
    };
    const fetcher = vi.fn().mockResolvedValue(makeResponse(displayResult));
    render(<Wrapper initialValue="" fetcher={fetcher} />);

    typeValue('signal(1) > 50');

    await waitFor(
      () => expect(screen.getByText('EngineSpeed (1) > 50')).toBeInTheDocument(),
      { timeout: 500 },
    );
  });

  /**
   * test_debounce_drops_intermediate_edits
   * Three rapid edits (a → ab → abc) must coalesce into at most two fetcher
   * calls; the final call must carry 'abc'.
   * Catches M-B2: without debounce, intermediate calls fire for every change.
   */
  it('test_debounce_drops_intermediate_edits', async () => {
    const fetcher = vi.fn().mockResolvedValue(makeResponse(BASE_RESULT));
    render(<Wrapper initialValue="" fetcher={fetcher} />);

    // Fire three changes synchronously (each setTextareaValue is wrapped in act
    // by Cloudscape test-utils, flushing synchronously; the 10 ms timer does not
    // fire between them because no real time passes between synchronous actions).
    typeValue('a');
    typeValue('ab');
    typeValue('abc');

    // Wait past debounce (10 ms + margin)
    await act(async () => {
      await new Promise((r) => setTimeout(r, 100));
    });

    // Debounce should have coalesced intermediate edits
    expect(fetcher.mock.calls.length).toBeLessThanOrEqual(2);
    // The last (and effectively only relevant) call must use 'abc'
    const lastCall = fetcher.mock.calls[fetcher.mock.calls.length - 1] as [string, RequestInit];
    const bodyObj = JSON.parse((lastCall[1] as RequestInit).body as string);
    expect(bodyObj.collectionScheme.conditionExpression).toBe('abc');
  });

  /**
   * test_transport_error_shown
   * When the fetcher throws (network failure), a Cloudscape Alert with the
   * error message must appear on screen.
   */
  it('test_transport_error_shown', async () => {
    const fetcher = vi.fn().mockRejectedValue(new Error('network down'));
    render(<Wrapper initialValue="" fetcher={fetcher} />);

    typeValue('signal(1) > 0');

    await waitFor(() => expect(screen.getByText(/network down/i)).toBeInTheDocument(), {
      timeout: 500,
    });
  });

  /**
   * test_abort_on_rapid_retyping_does_not_show_stale_result
   * When the user retypes while a request is in-flight, the stale result from
   * the first request must NOT overwrite the result from the second.
   * Catches M-B4: without `if (stale) return`, the first promise's late
   * resolution overwrites state with 'stale-display'.
   */
  it('test_abort_on_rapid_retyping_does_not_show_stale_result', async () => {
    // Manually-controlled promise for the first fetch: hangs until we call resolveFirst.
    let resolveFirst!: (r: Response) => void;
    const firstPending = new Promise<Response>((res) => {
      resolveFirst = res;
    });

    let callCount = 0;
    const fetcher = vi.fn(async (_url: string, _init: RequestInit) => {
      callCount += 1;
      if (callCount === 1) return firstPending; // first call hangs
      return makeResponse({ ...BASE_RESULT, display: 'second-display' }); // second resolves fast
    });

    // Render with 'first' so a debounce fires immediately.
    const { rerender } = render(
      <ConditionExpressionEditor
        value="first"
        onChange={() => {}}
        {...DEFAULT_PROPS}
        fetcher={fetcher}
      />,
    );

    // Wait until the first fetch has actually started (debounce fired).
    await waitFor(() => expect(fetcher).toHaveBeenCalledTimes(1), { timeout: 500 });

    // Retype before the first resolves.  The hook's cleanup sets stale=true and
    // aborts.  A second debounce starts; the second fetcher call resolves fast.
    rerender(
      <ConditionExpressionEditor
        value="second"
        onChange={() => {}}
        {...DEFAULT_PROPS}
        fetcher={fetcher}
      />,
    );

    // Wait for the second call to complete and render its display.
    await waitFor(() => expect(screen.getByText('second-display')).toBeInTheDocument(), {
      timeout: 500,
    });

    // Now resolve the stale first call with different data.
    resolveFirst(makeResponse({ ...BASE_RESULT, display: 'stale-display' }));

    // Allow microtasks to flush so any state update (if stale guard is missing) has time.
    await act(async () => {
      await new Promise((r) => setTimeout(r, 50));
    });

    // The stale first result must NOT replace the second result.
    expect(screen.queryByText('stale-display')).not.toBeInTheDocument();
    expect(screen.getByText('second-display')).toBeInTheDocument();
  });
});

// ---------------------------------------------------------------------------
// W7: signal picker and function list
// ---------------------------------------------------------------------------

describe('ConditionExpressionEditor — signal and function pickers (W7)', () => {
  const sigList = [
    { value: '1', label: 'Speed' },
    { value: '7', label: 'Temp' },
  ];

  /**
   * test_insert_signal_appends_signal_wrapper
   * Selecting a signal from the picker must append signal(N) — with the wrapper.
   * Mutant "inserts without signal() wrapper": onChange called with just '1' instead of
   * 'signal(1)' → the toContain('signal(1)') assertion fails.
   */
  it('test_insert_signal_appends_signal_wrapper', async () => {
    const onChange = vi.fn();
    render(
      <ConditionExpressionEditor
        value=""
        onChange={onChange}
        {...DEFAULT_PROPS}
        signals={sigList}
      />,
    );

    const wrapper = createWrapper(document.body);
    // The first Select in the picker area is "Insert signal"
    const insertSignalSelect = wrapper.findAllSelects()[0];

    act(() => {
      insertSignalSelect.openDropdown();
    });
    act(() => {
      insertSignalSelect.selectOption(1); // 'Speed' (value='1')
    });

    expect(onChange).toHaveBeenCalled();
    const calledWith = onChange.mock.calls[onChange.mock.calls.length - 1][0] as string;
    expect(calledWith).toContain('signal(1)');
    // Must NOT be just the bare number
    expect(calledWith).not.toMatch(/^1$/);
  });

  /**
   * test_insert_signal_adds_space_separator
   * When the existing expression is non-empty and doesn't end with a space,
   * a space is inserted before signal(N).
   */
  it('test_insert_signal_adds_space_separator', async () => {
    const onChange = vi.fn();
    render(
      <ConditionExpressionEditor
        value="signal(1) > 0"
        onChange={onChange}
        {...DEFAULT_PROPS}
        signals={sigList}
      />,
    );

    const wrapper = createWrapper(document.body);
    const insertSignalSelect = wrapper.findAllSelects()[0];

    act(() => {
      insertSignalSelect.openDropdown();
    });
    act(() => {
      insertSignalSelect.selectOption(2); // 'Temp' (value='7')
    });

    expect(onChange).toHaveBeenCalled();
    const calledWith = onChange.mock.calls[onChange.mock.calls.length - 1][0] as string;
    expect(calledWith).toBe('signal(1) > 0 signal(7)');
  });

  /**
   * test_insert_function_appends_template
   * Selecting a function inserts its template text at the end of the expression.
   * Mutant "inserts without signal() wrapper" is also caught here: the template
   * text must contain the full function signature.
   */
  it('test_insert_function_appends_template', async () => {
    const onChange = vi.fn();
    render(
      <ConditionExpressionEditor
        value=""
        onChange={onChange}
        {...DEFAULT_PROPS}
        signals={sigList}
      />,
    );

    const wrapper = createWrapper(document.body);
    // "Functions" is the second Select
    const functionsSelect = wrapper.findAllSelects()[1];

    act(() => {
      functionsSelect.openDropdown();
    });
    // Select 'abs' (option 7 in the FUNCTION_TEMPLATES list)
    act(() => {
      functionsSelect.selectOption(7);
    });

    expect(onChange).toHaveBeenCalled();
    const calledWith = onChange.mock.calls[onChange.mock.calls.length - 1][0] as string;
    expect(calledWith).toContain('abs(signal(N))');
  });

  it('pickers not shown when signals prop is absent', () => {
    render(
      <ConditionExpressionEditor
        value=""
        onChange={() => {}}
        {...DEFAULT_PROPS}
        // No signals prop
      />,
    );

    expect(screen.queryByText('Insert signal')).not.toBeInTheDocument();
    expect(screen.queryByText('Functions')).not.toBeInTheDocument();
  });
});

// ---------------------------------------------------------------------------
// m2 (FG16.2a): validate body never carries decoderManifestId; carries
// restrictToDecoderManifest when restricted (review g6 cycle 1 W5 m2)
// Mutant m2: add `decoderManifestId: 'retired-base-v0'` to validateBody in the hook/component
//   → body.decoderManifestId exists → the first assertion below FAILS
// ---------------------------------------------------------------------------

describe('m2 — ConditionExpressionEditor validate body contract', () => {
  it('validate body has no decoderManifestId and carries restrictToDecoderManifest', async () => {
    let capturedBody: any = null;
    const fetcher = vi.fn(async (_url: string, init: RequestInit) => {
      capturedBody = JSON.parse(init.body as string);
      return makeResponse(BASE_RESULT);
    });

    // DEFAULT_PROPS has restrictToDecoderManifest: 'dm-1'
    render(<Wrapper initialValue="" fetcher={fetcher} />);

    typeValue('signal(1) > 50');

    await waitFor(() => expect(capturedBody).not.toBeNull(), { timeout: 500 });

    // Must never carry decoderManifestId
    expect(capturedBody).not.toHaveProperty('decoderManifestId');
    // Must carry restrictToDecoderManifest from the prop
    expect(capturedBody.restrictToDecoderManifest).toBe('dm-1');
  });

  it('validate body omits restrictToDecoderManifest when prop is undefined', async () => {
    let capturedBody: any = null;
    const fetcher = vi.fn(async (_url: string, init: RequestInit) => {
      capturedBody = JSON.parse(init.body as string);
      return makeResponse(BASE_RESULT);
    });

    render(
      <Wrapper
        initialValue=""
        fetcher={fetcher}
        restrictToDecoderManifest={undefined}
      />,
    );

    typeValue('signal(1) > 50');

    await waitFor(() => expect(capturedBody).not.toBeNull(), { timeout: 500 });

    expect(capturedBody).not.toHaveProperty('decoderManifestId');
    expect(capturedBody).not.toHaveProperty('restrictToDecoderManifest');
  });
});
