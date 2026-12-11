// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// What to show when the simulation service refuses to start a simulation or an
// agent (issues/2026-10-05-iot-key-delivery-follow-ons).
//
// The launcher answers 409 with reason `certificate_store_out_of_sync` when the
// vehicle's certificate row has no Secrets Manager copy of its key, or the copy is
// for a different certificate (spec 2026-10-03-cms-iot-key-delivery § D3). Its
// `error` text is an operator command line, so the UI shows its own sentence
// instead. Other refusals keep the service's own `error` text.

export const CERTIFICATE_STORE_OUT_OF_SYNC = 'certificate_store_out_of_sync';

// The launcher checks only that the certificate row names a key-store copy of the
// live certificate, so the migration's copy step is the remedy (scrub isn't needed
// to retry).
export const CERTIFICATE_STORE_OUT_OF_SYNC_MESSAGE =
  "This vehicle's certificate isn't in the key store the simulator reads, so nothing was started. " +
  "An administrator needs to copy the vehicle's certificate into the key store (the certificate " +
  "migration's copy step), then try again.";

// For a start that covers several vehicles: the refusal doesn't say which one.
export const CERTIFICATE_STORE_OUT_OF_SYNC_MESSAGE_FLEET =
  "A selected vehicle's certificate isn't in the key store the simulator reads, so nothing was " +
  "started. An administrator needs to copy its certificate into the key store (the certificate " +
  "migration's copy step), then try again.";

export function simulationStartErrorMessage(
  body: unknown,
  fallback: string,
  options: { severalVehicles?: boolean } = {},
): string {
  if (body && typeof body === 'object') {
    const { reason, error } = body as { reason?: unknown; error?: unknown };
    if (reason === CERTIFICATE_STORE_OUT_OF_SYNC) {
      return options.severalVehicles
        ? CERTIFICATE_STORE_OUT_OF_SYNC_MESSAGE_FLEET
        : CERTIFICATE_STORE_OUT_OF_SYNC_MESSAGE;
    }
    if (typeof error === 'string' && error.trim()) return error;
  }
  return fallback;
}
