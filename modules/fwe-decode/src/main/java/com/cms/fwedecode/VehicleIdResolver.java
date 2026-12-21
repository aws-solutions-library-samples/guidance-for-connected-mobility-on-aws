package com.cms.fwedecode;

/**
 * Resolves a raw VIN to the CMS internal vehicleId.
 *
 * <p>The DDB-backed implementation ({@link DdbVehicleIdResolver}) queries the
 * vehicles table's {@code vin-index}. Tests inject a no-op that returns the
 * VIN unchanged.
 *
 * <p>spec: 2026-12-01-fwe-every-sample-stored T4.1
 */
public interface VehicleIdResolver {

    /**
     * @param vin raw VIN from the IoT-rule JSON envelope
     * @return the CMS vehicleId, or the raw VIN when no vehicle row is found
     */
    String resolve(String vin);
}
