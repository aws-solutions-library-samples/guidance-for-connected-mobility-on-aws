#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Give the car-share fleet's driverless trips and safety events a member driver.

Issue ``issues/2026-10-20-safety-rules-without-json-fields/`` (the user's option C).
Each car in ``demo-rental-carshare`` gets ``RENTAL_MEMBERS_PER_VEHICLE`` member rows in
the drivers table (ids from ``backfill_managed_fleet_history.rental_member_ids``); each
driverless rental trip gets ``rental_member_for_trip`` of its car, and each driverless
rental safety event gets its trip's driver. The daily top-up and the backfill use the
same two functions, so new days follow the same rule.

Order: members, then trips, then events. Every write is conditional (members: the row
does not exist; trips and events: no driver yet), so a re-run resumes where a cut-off
run stopped and never overwrites a driver.

Before any write the run refuses unless:
- every stream reader of the drivers, trips and safety-events tables is a reviewed one
  (the ADP transformer; ``SafetyEventLatestUpdater`` at its reviewed ``handler.py``
  digest), and no Pipe, Kinesis destination, replica or stream policy reads them;
- the planned counts equal ``--expect-trips`` / ``--expect-events``;
- no member is on two overlapping trips, and every trip's car has members;
- no car on the live-tier roster (any ``live#`` coverage row, open or closed) is
  touched: not its trips, not its events, not its members.

Readers and the live roster are checked again each time a pause ends, so a reader or a
live enrolment added mid-run stops it.

Limits of the reader check: a consumer in this account that calls ``GetRecords`` with its
own IAM role (no event-source mapping, Pipe or stream policy) cannot be seen here; the
synth-time control for that is ``deployment/stacks/tests/test_stream_reader_budget.py``.
The reviewed updater is pinned by the SHA-256 of its ``handler.py`` (the digest ADP's
``cms_ingest_touch`` reviewed), not of its whole package.

Scope: rows reached through the ``fleetId`` GSIs. A rental trip or event with no
``fleetId`` is out of scope here; the post-run check (``post_check``, run after an
apply and on its own with ``--verify``) counts driverless rows per rental car through the
``vehicleId`` GSIs instead, so an unstamped row shows up there.

Resuming: the count gate is exact, so after a cut-off run do a dry run first and pass
the counts it reports as still to write. An event whose trip write was skipped (another
writer drove the trip first) stays driverless; the re-run gives it its trip's driver.

Writes are capped at ``--rate`` per second (default 25, as ADP's ``cms_ingest_touch``)
and pause between ``--pause-from`` and ``--pause-until`` UTC (default 04:00-06:15, the
nightly FI jobs, the 05:00 top-up and the 05:30 planner).

Usage (dry run is the default and is provably read-only)::

    python3 deployment/scripts/assign_rental_member_drivers.py \
        --expect-trips 342593 --expect-events 10343
    python3 deployment/scripts/assign_rental_member_drivers.py --apply \
        --account-id <12 digits> --expect-trips 342593 --expect-events 10343
"""

from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import io
import json
import random
import re
import sys
import time
import urllib.request
import zipfile
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import readonly_guard  # noqa: E402
import backfill_managed_fleet_history as bf  # noqa: E402
import seed_demo_fleet_drivers as names  # noqa: E402  (synthetic name lists)

FLEET = bf._RENTAL_FLEET_ID
TABLES = ("drivers", "trips", "safety-events")

#: Reviewed stream readers other than the ADP transformer: function -> SHA-256 of
#: its deployed handler.py. SafetyEventLatestUpdater skips a MODIFY whose
#: (vehicleId, timestamp) is unchanged, which a driver change is (pinned by ADP's
#: cms_ingest_touch, reviewed 2026-10-08).
KNOWN_READERS = {
    "safety-events": {
        "cms-staging-storage-SafetyEventLatestUpdaterE9E9F2-v8K0cksCUmog":
            "7224d2bb50b9904802a20987c0ebf8ff7cb1a27419bdd63fa89062cfd0be721d",
    },
}
TRANSFORMER = "adp-{stage}-foundation-cms-ingest-transformer"


def _client(session, service: str, region: str):
    """A client whose reads time out instead of hanging on a dead connection (a
    2026-10-20 dry run sat 20+ minutes in an SSL read with no timeout firing)."""
    from botocore.config import Config
    return session.client(service, region_name=region, config=Config(
        connect_timeout=10, read_timeout=30, retries={"max_attempts": 5, "mode": "standard"},
        max_pool_connections=64))   # >= --workers, so no connection is dropped and re-made


def _transient(exc: BaseException) -> bool:
    """A network error worth waiting out: botocore's own transient set (every
    ``ConnectionError`` and ``HTTPClientError``: DNS, TLS, timeouts, resets). A DNS blip
    on 2026-10-20 ended a dry run 40 minutes into its reads; a 4-hour write must outlast
    one. Service errors (conditions, throttling after botocore's retries) are not."""
    from botocore import exceptions as be
    return isinstance(exc, (be.ConnectionError, be.HTTPClientError))


def with_retry(call: Callable[[], Any], sleep=None, budget_s: float = 1800.0,
               log=print, clock=None) -> Any:
    """``call()``, retried on a transient network error until *budget_s* wall-clock
    seconds have passed since the first try (time inside each call counts too)."""
    sleep, clock = sleep or time.sleep, clock or time.monotonic
    start, delay = clock(), 10.0
    while True:
        try:
            return call()
        except Exception as exc:  # noqa: BLE001 - re-raised unless transient
            if not _transient(exc) or clock() - start >= budget_s:
                raise
            log(json.dumps({"network": type(exc).__name__, "retry_in_s": delay}))
            sleep(delay)
            delay = min(delay * 2, 120.0)


class Refused(Exception):
    """A precondition failed; nothing more is written."""


# ── Plan (pure) ───────────────────────────────────────────────────────────────


def member_row(member_id: str, vehicle_id: str, metro: str, trips: int, miles: float,
               now: _dt.datetime) -> dict:
    """A deterministic synthetic member row, the drivers table's schema."""
    rng = random.Random(hashlib.sha256(f"rental-member-row|{member_id}".encode()).digest())
    first, last = rng.choice(names._FIRST_NAMES), rng.choice(names._LAST_NAMES)
    joined = now - _dt.timedelta(days=rng.randint(120, 1500))
    return {
        "driverId": member_id,
        "fleetId": FLEET,
        "firstName": first,
        "lastName": last,
        "email": f"{first.lower()}.{last.lower()}.{member_id[-12:].lower()}@example.com",
        "phone": f"555-{rng.randint(1000, 9999)}",
        "licenseNumber": f"DL-ClassC-{rng.randint(100_000, 999_999)}",
        "licenseClass": rng.choice(["Class C", "Class C", "Class D"]),
        "licenseState": rng.choice(names._LICENSE_STATES),
        "licenseExpiry": (now + _dt.timedelta(days=rng.randint(60, 1500))).strftime("%Y-%m-%d"),
        "hireDate": joined.strftime("%Y-%m-%d"),          # member since
        "homeBase": metro,
        "status": "active",
        "safetyScore": Decimal(str(round(max(55.0, min(100.0, rng.gauss(84.0, 8.0))), 1))),
        "incidentCount": 0,
        "totalTrips": int(trips),
        "totalMiles": int(round(miles)),
        "yearsExperience": rng.randint(2, 30),
        "createdAt": joined.isoformat(),
        "updatedAt": now.isoformat(),
    }


def plan_assignment(vehicles: list, trips: list, events: list, live: set) -> dict:
    """``{'members', 'trips', 'events', 'checks'}``: what to write, and why it is safe.

    *trips*: ``{tripId, vehicleId, driverId?, startTime, endTime, distance?}``;
    *events*: ``{eventId, vehicleId?, tripId?, driverId?}``; *live*: vehicleIds on the
    live roster. A live car is checked first, so neither its trips nor its events nor
    its members are planned, whatever drivers they already carry.
    """
    cars = {v["vehicleId"]: v for v in vehicles if v["vehicleId"] not in live}
    trip_driver: dict = {}
    trip_writes, per_member, planned = [], {}, {}
    skipped = {"has_driver": 0, "live_vehicle": 0, "not_in_fleet": 0}
    for t in trips:
        vid = t["vehicleId"]
        if vid in live:
            skipped["live_vehicle"] += 1 if not t.get("driverId") else 0
            continue
        if vid not in cars:
            skipped["not_in_fleet"] += 1 if not t.get("driverId") else 0
            continue
        if t.get("driverId"):
            trip_driver[t["tripId"]] = t["driverId"]
            skipped["has_driver"] += 1
            if str(t["driverId"]).startswith(bf.RENTAL_MEMBER_PREFIX):
                per_member.setdefault(t["driverId"], []).append(t)   # overlap gate only
            continue
        d = bf.rental_member_for_trip(bf.rental_member_ids(vid), t["tripId"])
        trip_driver[t["tripId"]] = d
        trip_writes.append({"tripId": t["tripId"], "vehicleId": vid, "driverId": d})
        per_member.setdefault(d, []).append(t)
        planned.setdefault(d, []).append(t)
    event_writes, events_unmatched, events_live = [], 0, 0
    for e in events:
        if e.get("driverId"):
            continue
        if e.get("vehicleId") in live:
            events_live += 1
            continue
        d = trip_driver.get(e.get("tripId") or "")
        if d is None:
            events_unmatched += 1
            continue
        event_writes.append({"eventId": e["eventId"], "tripId": e["tripId"], "driverId": d})
    # A member never drives two trips at once: the trips planned here and the ones
    # that already carry a member, together. A trip with no endTime is still open.
    overlaps = 0
    for ts in per_member.values():
        spans = sorted((int(x["startTime"]),
                        int(x["endTime"]) if x.get("endTime") else float("inf")) for x in ts)
        reach = None
        for start, end in spans:
            if reach is not None and start < reach:
                overlaps += 1
            reach = end if reach is None else max(reach, end)
    members = [(m, vid) for vid in sorted(cars) for m in bf.rental_member_ids(vid)]
    return {
        "members": members, "trips": trip_writes, "events": event_writes,
        "per_member": {m: (len(ts), sum(float(x.get("distance") or 0) for x in ts))
                       for m, ts in planned.items()},
        "checks": {"overlaps": overlaps, "events_unmatched": events_unmatched,
                   "events_live_vehicle": events_live, **skipped},
    }


# ── Reads ─────────────────────────────────────────────────────────────────────


def _query_all(ddb, **kw) -> list:
    """Every page of a Query; each page retried on its own, so a blip does not restart it."""
    out, kw, n = [], dict(kw), 0
    while True:
        page = with_retry(lambda: ddb.query(**kw))
        n += 1
        out.extend(page.get("Items", []))
        if n % 100 == 0:
            print(json.dumps({"reading": kw["TableName"], "pages": n, "items": len(out)}), flush=True)
        lek = page.get("LastEvaluatedKey")
        if not lek:
            return out
        kw["ExclusiveStartKey"] = lek


def read_live_roster(ddb, stage: str) -> set:
    """vehicleIds with any ``live#`` coverage row (open or closed)."""
    live: set = set()
    for page in ddb.get_paginator("scan").paginate(
            TableName=f"cms-{stage}-storage-record-coverage",
            FilterExpression="begins_with(coverageKey, :l)",
            ExpressionAttributeValues={":l": {"S": "live#"}},
            ProjectionExpression="vehicleId"):
        live.update(i["vehicleId"]["S"] for i in page.get("Items", []))
    return live


def read_inputs(ddb, stage: str) -> dict:
    vehicles = bf.read_fleet_vehicles(stage, FLEET, ddb)
    locs = bf.read_locations(stage, FLEET, ddb)
    raw_trips = _query_all(ddb, TableName=f"cms-{stage}-storage-trips",
                           IndexName="fleetId-startTime-index",
                           KeyConditionExpression="fleetId = :f",
                           ExpressionAttributeValues={":f": {"S": FLEET}},
                           ProjectionExpression="tripId, vehicleId, driverId, startTime, endTime, distance")
    raw_events = _query_all(ddb, TableName=f"cms-{stage}-storage-safety-events",
                            IndexName="fleetId-timestamp-index",
                            KeyConditionExpression="fleetId = :f",
                            ExpressionAttributeValues={":f": {"S": FLEET}},
                            ProjectionExpression="eventId, vehicleId, tripId, driverId")
    live = read_live_roster(ddb, stage)
    return {"vehicles": vehicles, "locations": locs, "live": live,
            "trips": [bf._deser_item(i) for i in raw_trips],
            "events": [bf._deser_item(i) for i in raw_events]}


def check_readers(session, stage: str, region: str,
                  fetch: Callable[[str], bytes] | None = None) -> dict:
    """Refuse unless every reader of the three tables is a reviewed one."""
    ddb = _client(session, "dynamodb", region)
    lam = _client(session, "lambda", region)
    pipes = _client(session, "pipes", region)
    transformer = TRANSFORMER.format(stage=stage)
    facts = {}
    for t in TABLES:
        name = f"cms-{stage}-storage-{t}"
        desc = ddb.describe_table(TableName=name)["Table"]
        if desc.get("Replicas"):
            raise Refused(f"{name}: global-table replicas read it")
        dest = ddb.describe_kinesis_streaming_destination(TableName=name)
        if [d for d in dest.get("KinesisDataStreamDestinations", [])
                if d.get("DestinationStatus") not in ("DISABLED", "ENABLE_FAILED")]:
            raise Refused(f"{name}: a Kinesis streaming destination reads it")
        arn = desc.get("LatestStreamArn")
        if not arn:
            facts[t] = []
            continue
        try:
            ddb.get_resource_policy(ResourceArn=arn)
            raise Refused(f"{name}: its stream has a resource policy")
        except ddb.exceptions.PolicyNotFoundException:
            pass
        found = []
        for page in lam.get_paginator("list_event_source_mappings").paginate(EventSourceArn=arn):
            for m in page.get("EventSourceMappings", []):
                fn = m["FunctionArn"].split(":")[-1]
                if fn == transformer:
                    found.append(fn)
                    continue
                want = KNOWN_READERS.get(t, {}).get(fn)
                if want is None:
                    raise Refused(f"{name}: unknown stream reader {fn}")
                got = handler_digest(lam, fn, fetch=fetch)
                if got != want:
                    raise Refused(f"{name}: {fn} handler.py changed since review ({got[:12]})")
                found.append(fn)
        pl, token = [], None
        while True:
            resp = pipes.list_pipes(SourcePrefix=arn, **({"NextToken": token} if token else {}))
            pl.extend(resp.get("Pipes", []))
            token = resp.get("NextToken")
            if not token:
                break
        if pl:
            raise Refused(f"{name}: EventBridge Pipe(s) read it: {[p['Name'] for p in pl]}")
        facts[t] = found
    return facts


def handler_digest(lam, fn: str, fetch=None) -> str:
    url = lam.get_function(FunctionName=fn)["Code"]["Location"]
    if fetch is None:
        if not url.startswith("https://"):
            raise Refused(f"{fn}: unexpected code location")
        with urllib.request.urlopen(url, timeout=60) as r:  # noqa: S310 (https only)
            data = r.read()
    else:
        data = fetch(url)
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        return hashlib.sha256(zf.read("handler.py")).hexdigest()


# ── Writes ────────────────────────────────────────────────────────────────────


_HHMM = re.compile(r"^([01][0-9]|2[0-3]):[0-5][0-9]$")


def valid_pause(start: str, until: str) -> bool:
    """Zero-padded ``HH:MM`` both, and ``start < until`` (no window across midnight)."""
    return bool(_HHMM.match(start) and _HHMM.match(until) and start < until)


def in_pause(now: _dt.datetime, start: str, until: str) -> bool:
    t = now.strftime("%H:%M")
    return start <= t < until


class Pacer:
    """At most *rate* writes per second; sleeps through the pause window."""

    def __init__(self, rate: float, pause: tuple[str, str], clock=time.monotonic,
                 sleep=time.sleep, now=lambda: _dt.datetime.now(_dt.timezone.utc),
                 on_resume: Callable[[], None] | None = None):
        self.interval, self.pause = 1.0 / rate, pause
        self.clock, self.sleep, self.now = clock, sleep, now
        self.on_resume = on_resume
        self.next_at = clock()

    def wait(self) -> None:
        paused = False
        while in_pause(self.now(), *self.pause):
            paused = True
            self.sleep(60)
            self.next_at = self.clock()
        if paused and self.on_resume is not None:
            self.on_resume()          # raises Refused to stop the run
        delay = self.next_at - self.clock()
        if delay > 0:
            self.sleep(delay)
        self.next_at = max(self.next_at, self.clock()) + self.interval


def _cond_update(ddb, table: str, key: dict, set_expr: str, values: dict) -> str:
    """``written``; ``already`` if the row already carries this very driver (a retried
    write whose first response was lost); ``skipped`` if it has another driver or is gone."""
    try:
        with_retry(lambda: ddb.update_item(
            TableName=table, Key=key, UpdateExpression=set_expr,
            ConditionExpression=("attribute_exists(#k) AND "
                                 "(attribute_not_exists(driverId) OR driverId = :e)"),
            ExpressionAttributeNames={"#k": next(iter(key))},
            ExpressionAttributeValues={**values, ":e": {"S": ""}},
            ReturnValuesOnConditionCheckFailure="ALL_OLD"))
        return "written"
    except ddb.exceptions.ConditionalCheckFailedException as exc:
        old = (getattr(exc, "response", None) or {}).get("Item") or {}
        if (old.get("driverId") or {}).get("S") == values[":d"]["S"]:
            return "already"
        return "skipped"


def _run_phase(items: list, write: Callable[[Any], str], pacer: Pacer, workers: int,
               on_done: Callable[[Any, str], None]) -> None:
    """``write(item)`` for every item, paced by *pacer*, at most *workers* in flight.

    The pacer is the one rate limit (it is waited on before each submission), so
    *workers* only hides the round trip (~1.4 s per call from this Mac on 2026-10-20,
    which caps one-at-a-time writing at under 1/s). The phase returns only once every
    write has finished, so the next phase starts after this one (members → trips →
    events). The first error stops new submissions; in-flight writes finish; it is raised.
    """
    if workers <= 1:
        for item in items:
            pacer.wait()
            on_done(item, write(item))
        return
    import concurrent.futures as cf
    import threading
    slots = threading.BoundedSemaphore(workers)
    error: list = []
    stop: BaseException | None = None
    with cf.ThreadPoolExecutor(max_workers=workers) as pool:
        def run(item):
            try:
                on_done(item, write(item))
            except BaseException as exc:  # noqa: BLE001 - re-raised on the main thread
                error.append(exc)
            finally:
                slots.release()
        for item in items:
            if error:
                break
            slots.acquire()
            if error:
                slots.release()
                break
            try:
                pacer.wait()
            except BaseException as exc:     # Refused from the recheck, Ctrl-C
                slots.release()
                stop = exc
                break
            if error:
                slots.release()
                break
            pool.submit(run, item)
    # In-flight writes have finished (the pool's exit waits for them). Every write error
    # is logged; the pacer's stop, else the first write error, is raised.
    for exc in (error if stop is not None else error[1:]):
        print(json.dumps({"also_failed": repr(exc)}), file=sys.stderr)
    if stop is not None:
        raise stop
    if error:
        raise error[0]


def apply(ddb, stage: str, plan: dict, locations: dict, vehicles: dict, pacer: Pacer,
          log=print, counts: dict | None = None, workers: int = 1) -> dict:
    """Write *plan*; *counts* (if given) is filled as it goes, so a stop keeps them."""
    import threading
    counts = counts if counts is not None else {}
    for k in ("members", "trips", "events"):
        counts.setdefault(k, {})
    done = {"members": 0, "trips": 0, "events": 0}
    lock = threading.Lock()
    now = _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0)
    drivers = f"cms-{stage}-storage-drivers"
    from boto3.dynamodb.types import TypeSerializer
    ser = TypeSerializer()

    def bump(kind, outcome):
        with lock:
            counts[kind][outcome] = counts[kind].get(outcome, 0) + 1
            done[kind] += 1
            if done[kind] % 2000 == 0:
                log(json.dumps({"progress": kind, "done": done[kind], **counts[kind],
                                "at": _dt.datetime.now(_dt.timezone.utc).isoformat()}))

    def put_member(m) -> str:
        mid, vid = m
        loc = locations.get(vehicles[vid].get("locationId") or "") or {}
        trips_n, miles = plan["per_member"].get(mid, (0, 0.0))
        row = member_row(mid, vid, loc.get("metro") or "", trips_n, miles * 0.621371, now)
        item = {k: ser.serialize(v) for k, v in row.items()}
        try:
            with_retry(lambda: ddb.put_item(TableName=drivers, Item=item,
                                            ConditionExpression="attribute_not_exists(driverId)",
                                            ReturnValuesOnConditionCheckFailure="ALL_OLD"))
            return "written"
        except ddb.exceptions.ConditionalCheckFailedException as exc:
            old = (getattr(exc, "response", None) or {}).get("Item") or {}
            same = (old.get("fleetId") or {}).get("S") == FLEET and \
                (old.get("driverId") or {}).get("S") == mid
            return "already" if same else "skipped"

    _run_phase(plan["members"], put_member, pacer, workers, lambda m, o: bump("members", o))

    not_written: set = set()

    def trip_done(t, outcome):
        if outcome == "skipped":
            with lock:
                not_written.add(t["tripId"])   # someone else drove it since the read
        bump("trips", outcome)

    _run_phase(plan["trips"], lambda t: _cond_update(
        ddb, f"cms-{stage}-storage-trips", {"tripId": {"S": t["tripId"]}},
        "SET driverId = :d, driverName = :d", {":d": {"S": t["driverId"]}}),
        pacer, workers, trip_done)

    to_write = []
    for e in plan["events"]:
        if e.get("tripId") in not_written:
            bump("events", "trip_skipped")     # its trip's driver is not the planned one
        else:
            to_write.append(e)
    _run_phase(to_write, lambda e: _cond_update(
        ddb, f"cms-{stage}-storage-safety-events", {"eventId": {"S": e["eventId"]}},
        "SET driverId = :d", {":d": {"S": e["driverId"]}}),
        pacer, workers, lambda e, o: bump("events", o))
    return counts


def make_recheck(session, ddb, stage: str, region: str, touched: set) -> Callable[[], None]:
    """The check run each time a pause ends: readers again, and the live roster against
    the cars this run touches. Raises :class:`Refused` to stop the run."""
    def recheck() -> None:
        # The first calls after a two-hour pause: wait out a blip rather than end the run.
        with_retry(lambda: check_readers(session, stage, region))
        now_live = with_retry(lambda: read_live_roster(ddb, stage)) & touched
        if now_live:
            raise Refused(f"cars joined the live roster mid-run: {sorted(now_live)[:5]}")
        print(json.dumps({"rechecked": _dt.datetime.now(_dt.timezone.utc).isoformat()}))
    return recheck


def post_check(ddb, stage: str, vehicle_ids: list, live: set = frozenset()) -> dict:
    """Driverless trips and events per rental car (live-roster cars skipped, as the plan
    skips them), read through the ``vehicleId`` GSIs, which also reach rows with no
    ``fleetId``. Those are counted apart (``*_no_fleet``), since the run cannot see them.
    Only cars still enrolled in the rental fleet are passed in, so a car unenrolled since
    the run is not checked. GSI reads lag: re-run ``--verify`` a minute after an apply."""
    driverless = "attribute_not_exists(driverId) OR driverId = :e"
    out = {"trips": 0, "events": 0, "trips_no_fleet": 0, "events_no_fleet": 0, "cars": []}
    for vid in vehicle_ids:
        if vid in live:
            continue
        n_car = 0
        for kind, table, index in (("trips", "trips", "vehicleId-startTime-index"),
                                   ("events", "safety-events", "vehicleId-timestamp-index")):
            kw = dict(TableName=f"cms-{stage}-storage-{table}", IndexName=index,
                      KeyConditionExpression="vehicleId = :v", FilterExpression=driverless,
                      ExpressionAttributeValues={":v": {"S": vid}, ":e": {"S": ""}},
                      ProjectionExpression="fleetId")
            for page in ddb.get_paginator("query").paginate(**kw):
                for item in page.get("Items", []):
                    out[kind] += 1
                    n_car += 1
                    if "fleetId" not in item:
                        out[f"{kind}_no_fleet"] += 1
        if n_car:
            out["cars"].append(vid)
    return out


def _report(result: dict) -> None:
    print(json.dumps({"verify": {**result, "cars": result["cars"][:20],
                                 "cars_with_driverless": len(result["cars"])}}))


# ── CLI ───────────────────────────────────────────────────────────────────────


def main(argv: list | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--stage", default="staging")
    p.add_argument("--region", default="us-west-2")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--verify", action="store_true",
                   help="read-only: count driverless rows per rental car and exit (0 = none)")
    p.add_argument("--account-id")
    p.add_argument("--expect-trips", type=int)
    p.add_argument("--expect-events", type=int)
    p.add_argument("--rate", type=float, default=25.0)
    p.add_argument("--workers", type=int, default=40,
                   help="writes in flight (the rate cap still applies); default 40")
    p.add_argument("--pause-from", default="04:00")
    p.add_argument("--pause-until", default="06:15")
    args = p.parse_args(argv)
    if args.rate <= 0 or args.rate > 25:
        p.error("--rate must be in (0, 25]")
    if not 1 <= args.workers <= 64:
        p.error("--workers must be in [1, 64]")
    if not valid_pause(args.pause_from, args.pause_until):
        p.error("--pause-from/--pause-until must be zero-padded HH:MM with from < until")
    if args.verify and args.apply:
        p.error("--verify is read-only; drop --apply")
    if not args.verify and (args.expect_trips is None or args.expect_events is None):
        p.error("--expect-trips and --expect-events are required")
    if not args.apply:
        readonly_guard.install_process_guard()
    import boto3
    session = boto3.Session(region_name=args.region)
    if args.verify:
        ddb = _client(session, "dynamodb", args.region)
        cars = [v["vehicleId"] for v in bf.read_fleet_vehicles(args.stage, FLEET, ddb)]
        result = post_check(ddb, args.stage, cars, read_live_roster(ddb, args.stage))
        _report(result)
        return 0 if not (result["trips"] or result["events"]) else 1
    try:
        if args.apply:
            bf.check_apply_guards(stage=args.stage, account_id=args.account_id,
                                  sts_client=session.client("sts"))
        readers = check_readers(session, args.stage, args.region)
        ddb = _client(session, "dynamodb", args.region)
        inputs = read_inputs(ddb, args.stage)
        plan = plan_assignment(inputs["vehicles"], inputs["trips"], inputs["events"], inputs["live"])
        summary = {"readers": readers, "vehicles": len(inputs["vehicles"]),
                   "live_roster": len(inputs["live"]), "members": len(plan["members"]),
                   "trips": len(plan["trips"]), "events": len(plan["events"]),
                   "checks": plan["checks"],
                   "trips_per_member": _spread([n for n, _ in plan["per_member"].values()])}
        print(json.dumps({"plan": summary}, default=str))
        c = plan["checks"]
        if c["overlaps"]:
            raise Refused(f"{c['overlaps']} trips start before a member's earlier trip ends")
        if c["live_vehicle"] or c["not_in_fleet"] or c["events_live_vehicle"]:
            raise Refused(f"trips on live or unenrolled cars: {c}")
        if len(plan["trips"]) != args.expect_trips or len(plan["events"]) != args.expect_events:
            raise Refused(f"counts {len(plan['trips'])} trips / {len(plan['events'])} events, "
                          f"expected {args.expect_trips} / {args.expect_events}")
        if not args.apply:
            print("[DRY-RUN] no writes")
            return 0
        touched = {t["vehicleId"] for t in plan["trips"]} | {vid for _, vid in plan["members"]}
        pacer = Pacer(args.rate, (args.pause_from, args.pause_until),
                      on_resume=make_recheck(session, ddb, args.stage, args.region, touched))
        counts: dict = {}
        try:
            apply(ddb, args.stage, plan, inputs["locations"],
                  {v["vehicleId"]: v for v in inputs["vehicles"]}, pacer, counts=counts,
                  workers=args.workers)
        finally:
            print(json.dumps({"done": counts}))
        result = post_check(ddb, args.stage, sorted({v["vehicleId"] for v in inputs["vehicles"]}),
                            inputs["live"])
        _report(result)
        # 3: written, but driverless rows remain (or the GSIs lag): run --verify again.
        return 0 if not (result["trips"] or result["events"]) else 3
    except Refused as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2


def _spread(xs: list) -> dict:
    if not xs:
        return {}
    xs = sorted(xs)
    return {"min": xs[0], "median": xs[len(xs) // 2], "p95": xs[int(len(xs) * 0.95)], "max": xs[-1]}


if __name__ == "__main__":
    sys.exit(main())
