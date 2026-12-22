# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Attach driver display names to rows that carry a ``driverId``.

The fleet-wide safety-events list returned only ``driverId``, so the Safety alerts
screen showed raw IDs (``DRV-0004``) in its events table and risky-driver list.
Same lookup as the vehicle trips route: one BatchGetItem (≤100 keys per call) on
the drivers table for the distinct IDs on the page.

Best effort: a failed read leaves rows without ``driverName`` (the screen falls
back to the ID); it never fails the request. An ID with no driver row gets no name.
"""
from typing import Iterable, List

_BATCH = 100
_MAX_ROUNDS = 5  # UnprocessedKeys retries per chunk


def driver_names_by_id(dynamodb, table_name: str, driver_ids: Iterable[str]) -> dict:
    """Return ``{driverId: "First Last"}`` for the IDs that resolve to a named driver."""
    ids: List[str] = []
    seen = set()
    for d in driver_ids:
        if isinstance(d, str) and d and d not in seen:
            seen.add(d)
            ids.append(d)
    names: dict = {}
    if not ids or not table_name:
        return names
    for i in range(0, len(ids), _BATCH):
        request = {table_name: {
            'Keys': [{'driverId': d} for d in ids[i:i + _BATCH]],
            'ProjectionExpression': 'driverId, firstName, lastName',
        }}
        for _ in range(_MAX_ROUNDS):
            resp = dynamodb.batch_get_item(RequestItems=request)
            for row in (resp.get('Responses') or {}).get(table_name, []):
                full = f"{(row.get('firstName') or '').strip()} {(row.get('lastName') or '').strip()}".strip()
                if full and row.get('driverId'):
                    names[row['driverId']] = full
            request = resp.get('UnprocessedKeys') or {}
            if not request.get(table_name, {}).get('Keys'):
                break
    return names


def attach_driver_names(dynamodb, table_name: str, rows: list) -> list:
    """Set ``driverName`` on each row whose ``driverId`` resolves. Never raises."""
    try:
        names = driver_names_by_id(dynamodb, table_name, (r.get('driverId') for r in rows))
    except Exception as e:  # best effort: the screen falls back to the ID
        print(f'driver_names: lookup failed ({type(e).__name__}: {e})')
        return rows
    for r in rows:
        name = names.get(r.get('driverId'))
        if name:
            r['driverName'] = name
    return rows
