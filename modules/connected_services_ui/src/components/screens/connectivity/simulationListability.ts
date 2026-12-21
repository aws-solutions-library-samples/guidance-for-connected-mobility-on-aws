/**
 * Which vehicles the Simulate screen lists (and so which `?vin=` it will select).
 *
 * Shared by SimulateVehicleView and the vehicle record's Simulation tab, so the
 * record offers Start only for a vehicle Simulate will select (review 8.2 cycle 1
 * A-W11). Kept in its own small module so the record page doesn't import the whole
 * Simulate screen (and its log viewers and modals) just for this rule.
 *
 * Listed = ready now (`isSimulatable`) OR onboard and missing only a campaign
 * (`needsOnlyCampaign`). Everything else — no certificate, not in a simulation
 * fleet, readiness `null` (could not be checked) or absent — is NOT listed, fail
 * closed. Start works only on a ready vehicle; a campaign-only vehicle becomes
 * ready once the page's assign succeeds. The server's start path still refuses
 * a not-ready vehicle whatever this page sends; this is the UX half.
 * See issues/2026-10-07-cs-simulate-picker-defaults-to-unstartable-vehicle/.
 */
import type { SimulationVehicleEntry } from "../../../api/subscriptionsClient";

export function isSimulatable(v: SimulationVehicleEntry): boolean {
  return v.simulation_ready === true && Boolean(v.dataSource);
}

/** Onboard, server-checked, and the ONLY missing prerequisite is a telemetry campaign. */
export function needsOnlyCampaign(v: SimulationVehicleEntry): boolean {
  const reasons = v.not_ready_reasons ?? [];
  return (
    v.simulation_ready === false &&
    v.dataSource === "vehicle-telemetry" &&
    reasons.length === 1 &&
    reasons[0] === "no_telemetry_campaign"
  );
}

export function isListable(v: SimulationVehicleEntry): boolean {
  return isSimulatable(v) || needsOnlyCampaign(v);
}
