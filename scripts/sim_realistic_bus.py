#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Operator script for the realistic-bus switch (fallback writer).

Spec: .kiro/specs/2026-12-07-fwe-realistic-bus-switch/ § D11.

Reads by default; writes only with --apply.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Union

# ---------------------------------------------------------------------------
# sys.path so services/_shared is importable
# ---------------------------------------------------------------------------
_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_HERE, ".."))
_SERVICES = os.path.join(_REPO_ROOT, "services")
if _SERVICES not in sys.path:
    sys.path.insert(0, _SERVICES)

from _shared.sim_realistic_bus import (  # noqa: E402
    TABLE_NAME_TEMPLATE,
    SETTING_ID,
    SettingsError,
    canonical,
    car_set,
    change_items,
    covered,
    expiries,
    scope_changed,
    validate,
)

UTC = timezone.utc


# ---------------------------------------------------------------------------
# boto3 client factory (tests replace this)
# ---------------------------------------------------------------------------

def _clients(args: argparse.Namespace) -> SimpleNamespace:
    """Create and return all boto3 clients/resources needed by this script."""
    import boto3  # noqa: PLC0415

    session = boto3.Session(
        region_name=args.region,
        profile_name=getattr(args, "profile", None),
    )
    dynamo_resource = session.resource("dynamodb")
    dynamo_client = session.client("dynamodb")
    sts_client = session.client("sts")

    return SimpleNamespace(
        settings=dynamo_resource.Table(TABLE_NAME_TEMPLATE.format(stage=args.stage)),
        vehicles=dynamo_resource.Table(f"cms-{args.stage}-storage-vehicles"),
        roster=dynamo_resource.Table(f"cms-{args.stage}-storage-live-plan"),
        dynamo=dynamo_client,
        sts=sts_client,
    )


# ---------------------------------------------------------------------------
# Principal extraction — account ID never stored
# ---------------------------------------------------------------------------

def _extract_principal(arn: str) -> str:
    """Return the caller principal label with the account ID stripped.

    - ``arn:aws:iam::<acct>:user/<path>/<n>``  → ``user/<n>`` (last segment)
    - ``arn:aws:sts::<acct>:assumed-role/<role>/<session>``  → ``assumed-role/<role>/<session>``
    - ``arn:aws:sts::<acct>:federated-user/<n>``  → ``federated-user/<n>``
    - anything else (incl. ``:root``)  → ``unknown-principal``
    """
    # IAM user (optional path)
    m = re.match(r"^arn:aws:iam::\d{12}:user/(.+)$", arn)
    if m:
        name = m.group(1).rsplit("/", 1)[-1]
        return f"user/{name}"

    # Assumed role (SSO roles take this shape too)
    m = re.match(r"^arn:aws:sts::\d{12}:(assumed-role/[^/]+/.+)$", arn)
    if m:
        return m.group(1)

    # Federated user
    m = re.match(r"^arn:aws:sts::\d{12}:(federated-user/.+)$", arn)
    if m:
        return m.group(1)

    return "unknown-principal"


def _make_who(sts_client: object) -> dict:
    identity = sts_client.get_caller_identity()
    principal = _extract_principal(identity["Arn"])
    return {
        "name": principal,
        "source": "script",
        "principal": principal,
    }


# ---------------------------------------------------------------------------
# DynamoDB read helpers
# ---------------------------------------------------------------------------

def _get_current(settings_table: object) -> Union[dict, None]:
    """Return the CURRENT item or None (strongly consistent read)."""
    resp = settings_table.get_item(
        Key={"settingId": SETTING_ID, "sk": "CURRENT"},
        ConsistentRead=True,
    )
    return resp.get("Item")


def _parse_current_settings(current: Union[dict, None]) -> Union[dict, None]:
    if current is None:
        return None
    raw = current.get("settings")
    if not raw:
        return None
    try:
        return json.loads(str(raw))
    except (json.JSONDecodeError, TypeError, ValueError):
        return None


def _get_vehicle_rows(vehicles_table: object) -> list:
    """Paginated scan of the vehicles table (projection vehicleId, vin, dataSource)."""
    rows: list = []
    kw: dict = {"ProjectionExpression": "vehicleId, vin, dataSource"}
    while True:
        resp = vehicles_table.scan(**kw)
        rows.extend(resp.get("Items", []))
        last = resp.get("LastEvaluatedKey")
        if not last:
            break
        kw = dict(kw)
        kw["ExclusiveStartKey"] = last
    return rows


def _get_roster_vids(roster_table: object) -> set:
    """Paginated query of the roster partition; returns set of vehicleIds."""
    from boto3.dynamodb.conditions import Key as K  # noqa: PLC0415

    vids: set = set()
    kw: dict = {"KeyConditionExpression": K("planDate").eq("roster")}
    while True:
        resp = roster_table.query(**kw)
        for item in resp.get("Items", []):
            vid = item.get("vehicleId")
            if vid:
                vids.add(str(vid))
        last = resp.get("LastEvaluatedKey")
        if not last:
            break
        kw = dict(kw)
        kw["ExclusiveStartKey"] = last
    return vids


# ---------------------------------------------------------------------------
# Window / duration argument parsers
# ---------------------------------------------------------------------------

_WIN_RE = re.compile(r"^(\d{2}:\d{2})-(\d{2}:\d{2})(?:@(.+))?$")
_DUR_RE = re.compile(r"^(\d+)([hmd])$")


def _parse_window_arg(s: str) -> dict:
    m = _WIN_RE.match(s)
    if not m:
        raise argparse.ArgumentTypeError(f"invalid window: {s!r}")
    w: dict = {"start": m.group(1), "end": m.group(2)}
    if m.group(3):
        w["days"] = m.group(3).split(",")
    return w


def _parse_duration(s: str) -> timedelta:
    m = _DUR_RE.match(s)
    if not m:
        raise argparse.ArgumentTypeError(f"invalid duration: {s!r}")
    n, unit = int(m.group(1)), m.group(2)
    if unit == "h":
        return timedelta(hours=n)
    if unit == "m":
        return timedelta(minutes=n)
    return timedelta(days=n)  # d


# ---------------------------------------------------------------------------
# Display helpers
# ---------------------------------------------------------------------------

def _fmt_settings(doc: Union[dict, None]) -> str:
    return canonical(doc) if doc is not None else "null"


def _print_coverage_diff(
    old_doc: Union[dict, None],
    new_doc: Union[dict, None],
    vehicle_rows: list,
    roster_vids: set,
    now: datetime,
) -> None:
    entry_vins: set = set()
    for doc in (old_doc, new_doc):
        if doc and "cars" in doc:
            entry_vins.update(doc["cars"].keys())

    cars = car_set(vehicle_rows, roster_vids, entry_vins)
    old_cov = covered(old_doc, cars, now=now)
    new_cov = covered(new_doc, cars, now=now)

    newly_on = []
    for vin, dec in sorted(new_cov.items()):
        was = old_cov.get(vin)
        if dec.on and (was is None or not was.on):
            if cars.get(vin):  # on_roster
                newly_on.append(f"  {vin} (not covered: live tier)")
            else:
                newly_on.append(f"  {vin}")

    if newly_on:
        print("newly covered:")
        for line in newly_on:
            print(line)
    else:
        print("no newly covered cars")


# ---------------------------------------------------------------------------
# Expired-scope helpers (for restore)
# ---------------------------------------------------------------------------

def _get_expired_scopes(doc: dict, now: datetime, *, previous_doc: Union[dict, None] = None) -> list:
    """Return labels of enabled scopes whose expiresAt is at or before *now*
    and that are new or changed versus *previous_doc*.

    When *previous_doc* is None every expired enabled scope is returned.
    When *previous_doc* is provided, unchanged scopes (scope_changed returns False)
    are excluded — change_items will accept them via the write-time bypass.
    """
    result: list = []
    fw = doc.get("fleetWide")
    if isinstance(fw, dict) and fw.get("enabled"):
        exp = fw.get("expiresAt")
        if isinstance(exp, str):
            try:
                dt = datetime.strptime(exp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
                if dt <= now and (previous_doc is None or scope_changed(previous_doc, doc, "fleetWide")):
                    result.append("fleetWide")
            except ValueError:
                pass
    for vin, entry in doc.get("cars", {}).items():
        if isinstance(entry, dict) and entry.get("enabled"):
            exp = entry.get("expiresAt")
            if isinstance(exp, str):
                try:
                    dt = datetime.strptime(exp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
                    if dt <= now and (previous_doc is None or scope_changed(previous_doc, doc, vin)):
                        result.append(vin)
                except ValueError:
                    pass
    return result


def _drop_expired_scopes(doc: dict, now: datetime) -> tuple:
    """Return *(modified_doc, dropped_labels)*.

    Expired enabled cars are removed; expired enabled fleetWide is set to
    ``{"enabled": False}``.
    """
    new_doc = dict(doc)
    dropped: list = []

    # fleetWide
    fw = new_doc.get("fleetWide")
    if isinstance(fw, dict) and fw.get("enabled"):
        exp = fw.get("expiresAt")
        if isinstance(exp, str):
            try:
                dt = datetime.strptime(exp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
                if dt <= now:
                    new_doc["fleetWide"] = {"enabled": False}
                    dropped.append("fleetWide")
            except ValueError:
                pass

    # cars
    if "cars" in new_doc:
        keep: dict = {}
        for vin, entry in dict(new_doc["cars"]).items():
            if isinstance(entry, dict) and entry.get("enabled"):
                exp = entry.get("expiresAt")
                if isinstance(exp, str):
                    try:
                        dt = datetime.strptime(exp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
                        if dt <= now:
                            dropped.append(vin)
                            keep[vin] = {"enabled": False}  # exclude, never delete
                            continue
                    except ValueError:
                        pass
            keep[vin] = entry
        if keep:
            new_doc["cars"] = keep
        else:
            del new_doc["cars"]

    return new_doc, dropped


# ---------------------------------------------------------------------------
# Central write path
# ---------------------------------------------------------------------------

def _do_write(
    args: argparse.Namespace,
    clients: SimpleNamespace,
    new_doc_or_fn: object,
) -> None:
    """Read CURRENT, build who, validate, print diff, optionally transact_write.

    *new_doc_or_fn* is either:
    - a dict (the new settings) or None (clear), passed directly to change_items
    - a callable ``(old_doc) -> new_doc`` that derives new_doc from the current settings
    """
    now = datetime.now(UTC)
    current = _get_current(clients.settings)
    old_doc = _parse_current_settings(current)

    new_doc = new_doc_or_fn(old_doc) if callable(new_doc_or_fn) else new_doc_or_fn

    who = _make_who(clients.sts)

    try:
        items = change_items(
            table=TABLE_NAME_TEMPLATE.format(stage=args.stage),
            current=current,
            new_doc=new_doc,
            who=who,
            note=args.note,
            now=now,
        )
    except SettingsError as e:
        print(e.code)
        sys.exit(2)

    old_version = int(current["version"]) if current is not None else 0
    new_version = old_version + 1

    print(f"version: {old_version} -> {new_version}")
    print(f"old settings: {_fmt_settings(old_doc)}")
    print(f"new settings: {_fmt_settings(new_doc)}")

    vehicle_rows = _get_vehicle_rows(clients.vehicles)
    roster_vids = _get_roster_vids(clients.roster)
    _print_coverage_diff(old_doc, new_doc, vehicle_rows, roster_vids, now)

    if not args.apply:
        print("dry run, nothing written")
        return

    try:
        clients.dynamo.transact_write_items(TransactItems=items)
    except Exception as e:  # noqa: BLE001
        resp = getattr(e, "response", None) or {}
        err_code = resp.get("Error", {}).get("Code", "")
        if err_code == "TransactionCanceledException":
            reasons = resp.get("CancellationReasons", [])
            if any(r.get("Code") == "ConditionalCheckFailed" for r in reasons):
                current2 = _get_current(clients.settings)
                ver2 = int(current2["version"]) if current2 else 0
                print(f"version conflict: current version is {ver2}")
                sys.exit(3)
        raise

    print(f"written (version {new_version})")


# ---------------------------------------------------------------------------
# Subcommand handlers
# ---------------------------------------------------------------------------

def _cmd_show(args: argparse.Namespace, clients: SimpleNamespace) -> None:
    from _shared.sim_realistic_bus import resolve as _resolve  # noqa: PLC0415

    current = _get_current(clients.settings)
    doc = _parse_current_settings(current)
    version = int(current["version"]) if current else 0
    updated_at = current.get("updatedAt", "-") if current else "-"
    updated_by = current.get("updatedBy", {}) if current else {}

    print(f"version: {version}")
    print(f"updatedAt: {updated_at}")
    print(f"updatedBy: {json.dumps(dict(updated_by), sort_keys=True)}")
    print(f"settings: {_fmt_settings(doc)}")

    now = datetime.now(UTC)
    vehicle_rows = _get_vehicle_rows(clients.vehicles)
    roster_vids = _get_roster_vids(clients.roster)

    if args.vin:
        cars = car_set(vehicle_rows, roster_vids, {args.vin})
        on_roster = cars.get(args.vin, False)
        dec = _resolve(doc, args.vin, on_roster=on_roster, now=now)
        print(
            f"  {args.vin}: on={dec.on} source={dec.source} "
            f"reason={dec.reason} until_ms={dec.until_ms}"
        )
    else:
        entry_vins: set = set(doc["cars"].keys()) if doc and "cars" in doc else set()
        cars = car_set(vehicle_rows, roster_vids, entry_vins)
        covd = covered(doc, cars, now=now)
        exp = expiries(doc)
        print(f"expiries: {json.dumps(exp, sort_keys=True)}")
        for vin, dec in sorted(covd.items()):
            suffix = " (not covered: live tier)" if cars.get(vin) and not dec.on else ""
            print(
                f"  {vin}: on={dec.on} source={dec.source} "
                f"reason={dec.reason}{suffix}"
            )


def _cmd_history(args: argparse.Namespace, clients: SimpleNamespace) -> None:
    from boto3.dynamodb.conditions import Key as K  # noqa: PLC0415

    limit = getattr(args, "limit", 20)
    kw: dict = {
        "KeyConditionExpression": K("settingId").eq(SETTING_ID) & K("sk").begins_with("AUDIT#"),
        "ScanIndexForward": False,
        "Limit": limit,
    }
    resp = clients.settings.query(**kw)
    for item in resp.get("Items", []):
        version = item.get("version", "?")
        when = item.get("when", "-")
        who = item.get("who", {})
        note = item.get("note", "")
        old_s = item.get("old", "null")
        new_s = item.get("new", "null")
        print(
            f"v{version} {when} by {who.get('name', '?')} "
            f"({who.get('source', '?')}) note={note!r}"
        )
        print(f"  {old_s} -> {new_s}")


def _cmd_restore(args: argparse.Namespace, clients: SimpleNamespace) -> None:
    sk = "AUDIT#%010d" % args.version
    resp = clients.settings.get_item(Key={"settingId": SETTING_ID, "sk": sk})
    item = resp.get("Item")
    if not item:
        print(f"no audit entry for version {args.version}")
        sys.exit(1)
    new_str = item.get("new")
    if new_str:
        try:
            new_doc: Union[dict, None] = json.loads(str(new_str))
        except (json.JSONDecodeError, TypeError, ValueError):
            print(f"corrupt audit entry for version {args.version}")
            sys.exit(1)
    else:
        new_doc = None

    drop_expired = getattr(args, "drop_expired", False)

    if new_doc is not None:
        now_dt = datetime.now(UTC)
        current = _get_current(clients.settings)
        current_doc = _parse_current_settings(current)
        if drop_expired:
            # Drop ALL expired enabled scopes (turn cars to excluded; disable fleet-wide)
            all_expired = _get_expired_scopes(new_doc, now_dt)
            if all_expired:
                new_doc, dropped = _drop_expired_scopes(new_doc, now_dt)
                for scope_label in dropped:
                    print(f"dropped expired: {scope_label}")
        else:
            # Pre-check: only flag scopes that are new-or-changed vs CURRENT
            changed_expired = _get_expired_scopes(new_doc, now_dt, previous_doc=current_doc)
            if changed_expired:
                # If the doc is structurally valid, failure will be only from expired scopes
                try:
                    validate(new_doc)  # structural check only (no write_time)
                    # Passes structural check → expires_in_past is the only refusal
                    print("expires_in_past:")
                    for scope_label in changed_expired:
                        print(f"  {scope_label}")
                    sys.exit(2)
                except SettingsError:
                    pass  # structural failure — let _do_write handle it normally

    _do_write(args, clients, new_doc)


def _cmd_car_on(args: argparse.Namespace, clients: SimpleNamespace) -> None:
    now_dt = datetime.now(UTC)
    if args.for_duration is not None:
        until_iso = (now_dt + args.for_duration).strftime("%Y-%m-%dT%H:%M:%SZ")
    else:
        until_iso = args.until  # caller-supplied ISO string

    windows = getattr(args, "windows", None) or []
    scope: dict = {"enabled": True, "expiresAt": until_iso}
    if windows:
        scope["windows"] = windows

    vin = args.vin

    def _modify(old_doc: Union[dict, None]) -> dict:
        base = dict(old_doc) if old_doc else {"schemaVersion": 1}
        cars = dict(base.get("cars", {}))
        cars[vin] = scope
        base["cars"] = cars
        return base

    _do_write(args, clients, _modify)


def _cmd_car_off(args: argparse.Namespace, clients: SimpleNamespace) -> None:
    vin = args.vin

    def _modify(old_doc: Union[dict, None]) -> dict:
        base = dict(old_doc) if old_doc else {"schemaVersion": 1}
        cars = dict(base.get("cars", {}))
        cars.pop(vin, None)
        if cars:
            base["cars"] = cars
        elif "cars" in base:
            del base["cars"]
        return base

    _do_write(args, clients, _modify)


def _cmd_car_exclude(args: argparse.Namespace, clients: SimpleNamespace) -> None:
    vin = args.vin

    def _modify(old_doc: Union[dict, None]) -> dict:
        base = dict(old_doc) if old_doc else {"schemaVersion": 1}
        cars = dict(base.get("cars", {}))
        cars[vin] = {"enabled": False}
        base["cars"] = cars
        return base

    _do_write(args, clients, _modify)


def _cmd_fleet_on(args: argparse.Namespace, clients: SimpleNamespace) -> None:
    windows = getattr(args, "windows", None) or []
    scope: dict = {"enabled": True, "expiresAt": args.until}
    if windows:
        scope["windows"] = windows

    def _modify(old_doc: Union[dict, None]) -> dict:
        base = dict(old_doc) if old_doc else {"schemaVersion": 1}
        base["fleetWide"] = scope
        return base

    _do_write(args, clients, _modify)


def _cmd_fleet_off(args: argparse.Namespace, clients: SimpleNamespace) -> None:
    def _modify(old_doc: Union[dict, None]) -> dict:
        base = dict(old_doc) if old_doc else {"schemaVersion": 1}
        base["fleetWide"] = {"enabled": False}
        return base

    _do_write(args, clients, _modify)


def _cmd_cap(args: argparse.Namespace, clients: SimpleNamespace) -> None:
    n = args.n

    def _modify(old_doc: Union[dict, None]) -> dict:
        base = dict(old_doc) if old_doc else {"schemaVersion": 1}
        base["maxConcurrentCars"] = n
        return base

    _do_write(args, clients, _modify)


def _cmd_clear(args: argparse.Namespace, clients: SimpleNamespace) -> None:
    _do_write(args, clients, None)


# ---------------------------------------------------------------------------
# Argument parser
# ---------------------------------------------------------------------------

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sim_realistic_bus.py",
        description="Operator script for the realistic-bus switch (§ D11).",
    )
    parser.add_argument("--stage", required=True, help="deployment stage e.g. staging")
    parser.add_argument("--region", required=True, help="AWS region e.g. us-west-2")
    parser.add_argument("--profile", default=None, help="AWS CLI profile")
    parser.add_argument("--apply", action="store_true", help="write (default: dry run)")
    parser.add_argument("--note", default=None, help="change note ≤200 chars")

    sub = parser.add_subparsers(dest="command", required=True)

    # show
    p_show = sub.add_parser("show", help="show current settings")
    p_show.add_argument("--vin", default=None, help="show decision for one VIN")

    # car <VIN> on|off|exclude
    p_car = sub.add_parser("car", help="per-car subcommands")
    p_car.add_argument("vin", help="17-char VIN")
    car_sub = p_car.add_subparsers(dest="car_cmd", required=True)

    p_car_on = car_sub.add_parser("on", help="enable realistic bus for a car")
    _grp = p_car_on.add_mutually_exclusive_group(required=True)
    _grp.add_argument(
        "--for", dest="for_duration", type=_parse_duration,
        metavar="DURATION", help="duration: 2h, 90m, 1d",
    )
    _grp.add_argument(
        "--until", dest="until", metavar="ISO",
        help="ISO timestamp YYYY-MM-DDTHH:MM:SSZ",
    )
    p_car_on.add_argument(
        "--window", dest="windows", action="append", type=_parse_window_arg,
        metavar="HH:MM-HH:MM[@days]", help="active window (may repeat)",
    )

    car_sub.add_parser("off", help="remove car's entry")
    car_sub.add_parser("exclude", help="set car to excluded")

    # fleet on|off
    p_fleet = sub.add_parser("fleet", help="fleet-wide subcommands")
    fleet_sub = p_fleet.add_subparsers(dest="fleet_cmd", required=True)

    p_fleet_on = fleet_sub.add_parser("on", help="enable fleet-wide")
    p_fleet_on.add_argument(
        "--until", required=True, metavar="ISO", help="ISO timestamp",
    )
    p_fleet_on.add_argument(
        "--window", dest="windows", action="append", type=_parse_window_arg,
        metavar="HH:MM-HH:MM[@days]", help="active window (may repeat)",
    )

    fleet_sub.add_parser("off", help="set fleet-wide to disabled")

    # cap N
    p_cap = sub.add_parser("cap", help="set maxConcurrentCars")
    p_cap.add_argument("n", type=int, help="1-5")

    # clear
    sub.add_parser("clear", help="write null (turn everything off)")

    # history
    p_hist = sub.add_parser("history", help="show audit history")
    p_hist.add_argument("--limit", type=int, default=20, metavar="N")

    # restore
    p_rest = sub.add_parser("restore", help="restore a previous version")
    p_rest.add_argument("--version", type=int, required=True, metavar="N")
    p_rest.add_argument(
        "--drop-expired", action="store_true", dest="drop_expired",
        help="remove expired enabled scopes before writing",
    )

    return parser


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main(argv=None) -> None:
    parser = _build_parser()
    args = parser.parse_args(argv)

    clients = _clients(args)

    cmd = args.command
    if cmd == "show":
        _cmd_show(args, clients)
    elif cmd == "car":
        cc = args.car_cmd
        if cc == "on":
            _cmd_car_on(args, clients)
        elif cc == "off":
            _cmd_car_off(args, clients)
        elif cc == "exclude":
            _cmd_car_exclude(args, clients)
    elif cmd == "fleet":
        fc = args.fleet_cmd
        if fc == "on":
            _cmd_fleet_on(args, clients)
        elif fc == "off":
            _cmd_fleet_off(args, clients)
    elif cmd == "cap":
        _cmd_cap(args, clients)
    elif cmd == "clear":
        _cmd_clear(args, clients)
    elif cmd == "history":
        _cmd_history(args, clients)
    elif cmd == "restore":
        _cmd_restore(args, clients)

    sys.exit(0)


if __name__ == "__main__":
    main()
