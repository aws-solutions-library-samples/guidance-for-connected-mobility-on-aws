// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// issues/2026-10-05-iot-key-delivery-follow-ons: the launcher's 409
// certificate_store_out_of_sync refusal gets a UI sentence, not the operator CLI text.

import {
  CERTIFICATE_STORE_OUT_OF_SYNC_MESSAGE,
  CERTIFICATE_STORE_OUT_OF_SYNC_MESSAGE_FLEET,
  simulationStartErrorMessage,
} from '../simulationStartError';

// The body simulation_lambda._get_cert_launch_override returns with the 409.
const OUT_OF_SYNC = {
  success: false,
  reason: 'certificate_store_out_of_sync',
  error:
    'Vehicle VEH-1 has not been migrated to Secrets Manager delivery (certSecretArn missing or ' +
    'certSecretCertificateId mismatch). Run: python deployment/scripts/migrate_vehicle_cert_secrets.py ' +
    '--stage staging --phase copy --apply',
};

test('the out-of-sync refusal shows the UI sentence, not the operator command', () => {
  const msg = simulationStartErrorMessage(OUT_OF_SYNC, 'Failed');
  expect(msg).toBe(CERTIFICATE_STORE_OUT_OF_SYNC_MESSAGE);
  expect(msg).not.toMatch(/migrate_vehicle_cert_secrets|--apply|Secrets Manager/);
  expect(msg).toMatch(/nothing was started/);
  // The remedy is the copy step; scrub isn't needed to retry (review cycle 1).
  expect(msg).toMatch(/copy step/);
  expect(msg).not.toMatch(/scrub/);
});

test('a start of several vehicles says a selected vehicle, not this vehicle', () => {
  const msg = simulationStartErrorMessage(OUT_OF_SYNC, 'Failed', { severalVehicles: true });
  expect(msg).toBe(CERTIFICATE_STORE_OUT_OF_SYNC_MESSAGE_FLEET);
  expect(msg).toMatch(/^A selected vehicle's certificate/);
  expect(msg).not.toMatch(/migrate_vehicle_cert_secrets/);
});

test('other refusals keep the service error text', () => {
  expect(simulationStartErrorMessage({ success: false, error: 'No campaign assigned' }, 'Failed'))
    .toBe('No campaign assigned');
});

test('no usable body falls back', () => {
  for (const body of [null, undefined, 'x', 7, {}, { error: '' }, { error: 42 }, { reason: 'other' }]) {
    expect(simulationStartErrorMessage(body, 'Failed to start simulation')).toBe('Failed to start simulation');
  }
});
