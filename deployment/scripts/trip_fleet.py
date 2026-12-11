# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The ``fleetId`` stamp every trip-creating writer puts on a trip.

ADP spec ``2026-10-04-cms-adp-convergence-stage2`` task S6.1. The fleet-wide trip
list (``GET /api/v1/trips``) queries the trips table's ``fleetId-startTime-index``,
so a trip carries its vehicle row's ``fleetId`` at write time. When the vehicle row
is missing or has no fleet, the trip has no ``fleetId`` attribute at all: a GSI
key attribute cannot be an empty string. Flink's ``TripProcessor`` applies the same
rule in Java (``lookupVehicleFleetId``).
"""
from __future__ import annotations


def fleet_of(vehicle_row):
    """The vehicle row's ``fleetId`` if it is a non-empty string, else None."""
    fleet_id = (vehicle_row or {}).get('fleetId')
    return fleet_id if isinstance(fleet_id, str) and fleet_id else None


def stamp(trip, vehicle_row):
    """Set ``trip['fleetId']`` from ``vehicle_row``, or remove it when there is none. Returns ``trip``."""
    fleet_id = fleet_of(vehicle_row)
    if fleet_id is None:
        trip.pop('fleetId', None)
    else:
        trip['fleetId'] = fleet_id
    return trip


def vehicle_row(vehicles_table, vehicle_id):
    """The vehicle row (``fleetId`` only) by one ``GetItem``, or None when there is no row."""
    resp = vehicles_table.get_item(Key={'vehicleId': vehicle_id}, ProjectionExpression='fleetId')
    return resp.get('Item')
