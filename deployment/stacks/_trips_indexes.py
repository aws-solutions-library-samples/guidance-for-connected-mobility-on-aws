# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Names shared by the trips table's thin totals index and its one reader.

``storage_stack.py`` creates the index; ``ui_stack.py`` grants the dashboard
aggregates refresher ``dynamodb:Query`` on exactly this index and passes the name
in ``TRIPS_TOTALS_INDEX_NAME``. Spec ``2026-12-19-cost-defects-f1-f2``.

The index projects only the fields ``trip_units.trip_miles`` reads, so a Query
reads ~100 bytes a trip instead of the ~3 KB trip row (route lists included)
that the table's other four ALL-projection indexes and the base table return.
"""

TRIPS_TOTALS_INDEX = "vehicleId-tripTotals-index"

# Non-key attributes the index carries. vehicleId (index key) and tripId (table
# key) are projected automatically.
TRIPS_TOTALS_ATTRIBUTES = ("totalDistance", "distance", "durationMs")
