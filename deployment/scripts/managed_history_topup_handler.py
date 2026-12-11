# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Daily top-up Lambda for managed-fleet history (D8, task 5.6).

Spec: ADP ``.kiro/specs/2026-10-04-cms-adp-convergence-stage2/`` § D8, task 5.6.

Runs ``backfill_managed_fleet_history.run_backfill(mode='topup')`` for each
fleet in ``FLEETS``: yesterday's trips and safety events for every managed
vehicle that was not live, extending its ``backfill`` interval. Scheduled at
05:00 UTC (S3) by ``deployment/stacks/managed_history_topup_stack.py``, whose
rule is created disabled.

Environment: ``STAGE`` (only ``staging``), ``ACCOUNT_ID``, ``FLEETS``,
``ROUTE_LIBRARY_BUCKET``, ``ROUTE_LIBRARY_KEY``, ``ROUTE_LIBRARY_DIGEST``,
``REGION``.

A rental fleet whose bookings are unreadable is refused (nothing of it written
or covered) and the depot fleets still run. The handler raises at the end if
any fleet was refused or any vehicle failed, so the function's ``Errors``
metric reports it; the report is logged first as one JSON line.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import backfill_managed_fleet_history as bf  # noqa: E402

_LIBRARY_PATH = '/tmp/route_library.json.gz'


class TopupFailed(RuntimeError):
    """At least one fleet was refused or one vehicle failed."""


def _env(name: str) -> str:
    value = os.environ.get(name, '')
    if not value:
        raise bf.Refused(f'{name} is not set')
    return value


def _load_library(s3_client, bucket: str, key: str, digest: str) -> dict:
    s3_client.download_file(bucket, key, _LIBRARY_PATH)
    return bf._route_library().load(_LIBRARY_PATH, expected_digest=digest)


def handler(event, context, *, session=None):
    """Top up one fleet (``event['fleet']``) or every fleet in ``FLEETS``.

    The schedule invokes once per fleet, ``{"fleet": <slug>}`` per rule target
    (review cycle 1 W1), so each fleet gets its own 15-minute budget and the
    rental fleet cannot starve the depot fleets. Without ``fleet`` (a manual
    run) the fleets run in order, rental last. A fleet not in ``FLEETS`` is
    refused. Each run stops cleanly between vehicles near the time limit; any
    refusal, failed vehicle or stop raises :class:`TopupFailed`.
    """
    import boto3

    stage = _env('STAGE')
    account_id = _env('ACCOUNT_ID')
    region = os.environ.get('REGION', 'us-west-2')
    fleets = [f.strip() for f in _env('FLEETS').split(',') if f.strip()]
    wanted = (event or {}).get('fleet')
    if wanted is not None:
        if wanted not in fleets:
            raise bf.Refused(f'fleet {wanted!r} is not in FLEETS')
        fleets = [wanted]
    else:
        fleets = sorted(fleets, key=lambda f: f == bf._RENTAL_FLEET_ID)   # rental last
    time_left_s = None
    if context is not None and hasattr(context, 'get_remaining_time_in_millis'):
        time_left_s = lambda: context.get_remaining_time_in_millis() / 1000.0  # noqa: E731
    session = session or boto3.Session(region_name=region)
    library = _load_library(session.client('s3', region_name=region),
                            _env('ROUTE_LIBRARY_BUCKET'), _env('ROUTE_LIBRARY_KEY'),
                            _env('ROUTE_LIBRARY_DIGEST'))
    run_date = (event or {}).get('runDate')       # tests and a manual re-run; default today
    result = {'stage': stage, 'fleets': {}}
    problems: list[str] = []
    for fleet in fleets:
        booking_source = None
        if fleet == bf._RENTAL_FLEET_ID:
            booking_source = bf.AthenaBookingSource(stage=stage, account=account_id)
        try:
            report = bf.run_backfill(dry_run=False, mode='topup', fleet_id=fleet,
                                     run_date=run_date, library=library,
                                     booking_source=booking_source, session=session,
                                     stage=stage, account_id=account_id, region=region,
                                     time_left_s=time_left_s)
        except bf.Refused as exc:
            result['fleets'][fleet] = {'refused': str(exc)}
            problems.append(f'{fleet}: refused')
            continue
        result['fleets'][fleet] = {'totals': report['totals'], 'stats': report['stats']}
        if report['totals']['failed']:
            problems.append(f"{fleet}: {report['totals']['failed']} vehicle(s) failed")
        if report['totals'].get('stopped'):
            problems.append(f"{fleet}: {report['totals']['stopped']} vehicle(s) not reached "
                            "before the time limit")
    print(json.dumps({'managedHistoryTopup': result}, sort_keys=True, default=str))
    if problems:
        raise TopupFailed('; '.join(problems))
    return result
