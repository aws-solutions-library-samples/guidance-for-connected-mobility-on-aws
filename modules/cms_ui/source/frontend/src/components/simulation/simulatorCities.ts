// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Cities the Fleet Simulation panel offers.
 *
 * Must be exactly the cities the simulator accepts: the `--city` argparse `choices` and the
 * `CITY_COORDINATES` keys in services/simulation/realtime_telemetry_simulator.py. A city the
 * simulator rejects makes the ECS task exit on argument parsing while the start call reports
 * success. `__tests__/simulatorCities.test.tsx` reads the simulator source and fails on any
 * difference. issues/2026-09-20-cms-fleet-simulation-panel-offers-invalid-cities/
 */
export const SIMULATOR_CITIES: ReadonlyArray<{ value: string; label: string }> = [
  { value: 'seattle', label: 'Seattle' },
  { value: 'atlanta', label: 'Atlanta' },
  { value: 'chicago', label: 'Chicago' },
  { value: 'miami', label: 'Miami' },
  { value: 'munich', label: 'Munich' },
  { value: 'nyc', label: 'New York' },
  { value: 'sf', label: 'San Francisco' },
];
