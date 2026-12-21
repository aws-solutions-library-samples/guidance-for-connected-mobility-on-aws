"""OTA tile: active SDV OTA v1a campaigns, halted waves, stalled cars (figures.md § ota).

``OTA_CAMPAIGNS_TABLE`` unset or empty → not connected (no table is touched, and the run's
vehicles Scan is not needed). Set → this reader, against the OTA tables on ``main``
(``deployment/stacks/ota_stack.py``):

* ``cms-<stage>-ota-campaigns`` (pk ``campaignId``): ``status`` (``RUNNING`` / ``HALTED`` are
  in flight), ``haltHistory`` (``[{wave, kind, decidedAtMs, ...}]``, appended on every halt),
  ``thresholds`` (``maxFailureRate``, ``minTerminal``), ``silRun`` (bench runs, hidden on the
  Rollout Monitor and here). Its ``status-index`` GSI (pk ``status``, KEYS_ONLY) lists the
  in-flight campaign ids; the rows are then read by ``BatchGetItem`` with a projection (the
  index can lag the table, so the row's own ``status`` decides).
* ``cms-<stage>-storage-ota-vehicle-status`` (pk ``vin``, sk ``campaignId``), written by the
  Flink OtaStatusProcessor: ``state`` (proto state name), ``wave``, ``updatedAtMs`` (cloud
  write time). Read per campaign through ``campaignId-index``, every page.

Rules (the Rollout Monitor's, ``RolloutMonitorView.tsx``, and the status job's):

* a car is **admitted** to a wave when it has a status row for it (the job drops statuses from
  cars outside the wave's signed members); **completed** = ``INSTALLED``;
* **terminal** = ``INSTALLED``/``FAILED``/``ROLLED_BACK``, **failed** = ``FAILED``/``ROLLED_BACK``,
  failure rate = failed / terminal;
* **stalled** = a progressing state (``OtaStatusProcessor.PROGRESSING``) with no write for the
  status job's stall window (``OTA_STALL_MS``, the stack's ``ota.status.stall.ms``);
* the halt threshold is the campaign's ``thresholds.maxFailureRate`` (else the job's default,
  ``OTA_DEFAULT_MAX_FAILURE_RATE``), judged once ``minTerminal`` cars are terminal (else
  ``OTA_DEFAULT_MIN_TERMINAL``);
* a ``HALTED`` campaign has one halted wave: the latest ``haltHistory`` entry's.

Scoping (spec § D4): ``all`` holds every in-flight campaign. A fleet's item holds only the
status rows of its own cars (VIN → fleet from the run's vehicles Scan), and a campaign (with
its halted wave) appears for a fleet only when one of that fleet's cars has a status row in
it. A car assigned to a wave but not yet reporting is not visible to its fleet (the
assignments live in S3, which this reader does not read).
"""
from __future__ import annotations

import datetime
import math
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import Any

import contract
from providers import Clients
from providers import _common as c

TILE_ID = "ota"
INTEGRATION_POINT = "OTA campaigns (SDV OTA v1a tables) are not deployed on this stage"

CAMPAIGNS_ENV = "OTA_CAMPAIGNS_TABLE"
STATUS_ENV = "OTA_VEHICLE_STATUS_TABLE"
STALL_ENV = "OTA_STALL_MS"
MAX_FAILURE_RATE_ENV = "OTA_DEFAULT_MAX_FAILURE_RATE"
MIN_TERMINAL_ENV = "OTA_DEFAULT_MIN_TERMINAL"

CAMPAIGN_STATUS_INDEX = "status-index"         # ota_stack.CAMPAIGN_STATUS_INDEX
VEHICLE_STATUS_INDEX = "campaignId-index"      # ota_stack vehicle-status GSI

IN_FLIGHT = ("RUNNING", "HALTED")
HALTED = "HALTED"

# The only attributes this reader names; the IAM grants allow exactly these (ui_stack).
CAMPAIGN_INDEX_ATTRIBUTES = ("campaignId", "status")
CAMPAIGN_ROW_ATTRIBUTES = ("campaignId", "status", "haltHistory", "thresholds", "silRun")
STATUS_ROW_ATTRIBUTES = ("vin", "campaignId", "state", "wave", "updatedAtMs")

TERMINAL = frozenset({"INSTALLED", "FAILED", "ROLLED_BACK"})
FAILED = frozenset({"FAILED", "ROLLED_BACK"})
# OtaStatusProcessor.PROGRESSING: states a car moves through on its own. Waiting states
# (STAGED, AWAITING_SAFE_POINT, DEFERRED_RULES, HELD) can last hours and never stall.
PROGRESSING = frozenset({"OFFERED", "DOWNLOADING", "VERIFIED", "STAGING", "ACTIVATING", "CONFIRMING",
                         "ROLLING_BACK"})

MAX_PAGES = 100          # per Query (campaign index, one campaign's status rows)
MAX_CAMPAIGNS = 100      # in-flight campaigns read in one run; past it the read fails (keeps the
                         # scope item, which carries every tile, far below DynamoDB's 400 KB)
MAX_BATCH_ROUNDS = 5     # BatchGetItem UnprocessedKeys retries per chunk


def configured(env: Mapping[str, str]) -> bool:
    return bool((env.get(CAMPAIGNS_ENV) or "").strip())


def needs_vehicles(env: Mapping[str, str]) -> bool:
    """The refresher passes its vehicles rows only when the tile reads them (see ``refresh``)."""
    return configured(env)


def tile_source(env: Mapping[str, str]) -> dict:
    return c.source_for("ddb", env, CAMPAIGNS_ENV)


# ── value parsing ─────────────────────────────────────────────────────────────

def _int(v: Any) -> int | None:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, Decimal)) or (isinstance(v, float) and math.isfinite(v)):
        try:
            i = int(v)
        except (ValueError, OverflowError):
            return None
        return i if i == v else None
    if isinstance(v, str) and v.strip().lstrip("-").isdigit():
        return int(v.strip())
    return None


def _rate(v: Any) -> float | None:
    """A failure rate in [0, 1], else None."""
    if isinstance(v, bool) or v is None:
        return None
    try:
        d = Decimal(str(v))
    except (InvalidOperation, ValueError):
        return None
    if not d.is_finite() or d < 0 or d > 1:
        return None
    return float(d)


def _env_settings(env: Mapping[str, str]) -> tuple[int, float, int]:
    stall = _int(c.require(env, STALL_ENV))
    rate = _rate(c.require(env, MAX_FAILURE_RATE_ENV))
    min_terminal = _int(c.require(env, MIN_TERMINAL_ENV))
    if stall is None or stall <= 0 or rate is None or min_terminal is None or min_terminal < 0:
        raise c.NotConfigured(STALL_ENV)
    return stall, rate, min_terminal


# ── reads ─────────────────────────────────────────────────────────────────────

def _query_all(table: Any, **kwargs: Any) -> list[dict]:
    items: list[dict] = []
    for _ in range(MAX_PAGES):
        resp = table.query(**kwargs)
        items.extend(resp.get("Items", []))
        lek = resp.get("LastEvaluatedKey")
        if not lek:
            return items
        kwargs["ExclusiveStartKey"] = lek
    raise c.Truncated()


def _in_flight_ids(table: Any) -> list[str]:
    ids: set[str] = set()
    for status in IN_FLIGHT:
        for r in _query_all(table, IndexName=CAMPAIGN_STATUS_INDEX,
                            KeyConditionExpression="#st = :st",
                            ProjectionExpression="campaignId, #st",
                            ExpressionAttributeNames={"#st": "status"},
                            ExpressionAttributeValues={":st": status}):
            cid = r.get("campaignId")
            if isinstance(cid, str) and cid:
                ids.add(cid)
    if len(ids) > MAX_CAMPAIGNS:
        raise c.Truncated()
    return sorted(ids)


def _batch_rows(ddb: Any, table_name: str, ids: list[str]) -> list[dict]:
    rows: list[dict] = []
    for i in range(0, len(ids), 100):
        pending: list[dict] = [{"campaignId": cid} for cid in ids[i:i + 100]]
        for _ in range(MAX_BATCH_ROUNDS):
            resp = ddb.batch_get_item(RequestItems={table_name: {
                "Keys": pending,
                "ProjectionExpression": "campaignId, #st, haltHistory, thresholds, silRun",
                "ExpressionAttributeNames": {"#st": "status"},
                "ConsistentRead": True,  # the row's status decides over the lagging index
            }})
            rows.extend((resp.get("Responses") or {}).get(table_name) or [])
            pending = ((resp.get("UnprocessedKeys") or {}).get(table_name) or {}).get("Keys") or []
            if not pending:
                break
        else:
            raise c.Truncated()
    return rows


def _status_rows(table: Any, campaign_id: str) -> list[dict]:
    return _query_all(table, IndexName=VEHICLE_STATUS_INDEX,
                      KeyConditionExpression="#cid = :cid",
                      ProjectionExpression="vin, #cid, #state, wave, updatedAtMs",
                      ExpressionAttributeNames={"#cid": "campaignId", "#state": "state"},
                      ExpressionAttributeValues={":cid": campaign_id})


def vin_fleets(rows: list[dict]) -> dict[str, str]:
    """VIN → fleetId from the vehicles rows. OTA status rows key on the car's ``vin`` attribute (the
    cohort reads it, ``services/ota/cohort.py``), which need not equal ``vehicleId``; a row without a
    string ``vin`` falls back to its ``vehicleId`` (the registry's key is the VIN).

    A VIN that resolves to two different fleets is dropped (fail closed: that car counts in ``all``
    only), so a duplicate row can never hand one car's OTA state to the wrong fleet."""
    out: dict[str, str] = {}
    ambiguous: set[str] = set()
    for r in rows:
        fid = r.get("fleetId")
        if not (isinstance(fid, str) and fid):
            continue
        vin = r.get("vin") if isinstance(r.get("vin"), str) and r.get("vin") else r.get("vehicleId")
        if not (isinstance(vin, str) and vin):
            continue
        if vin in out and out[vin] != fid:
            ambiguous.add(vin)
        out[vin] = fid
    for vin in ambiguous:
        del out[vin]
    return out


def halted_wave(row: dict) -> int | None:
    """The open halt's wave: the latest ``haltHistory`` entry's (None when unreadable)."""
    history = row.get("haltHistory")
    if not isinstance(history, list) or not history:
        return None
    last = history[-1]
    return _int(last.get("wave")) if isinstance(last, dict) else None


# ── figures ───────────────────────────────────────────────────────────────────

def _zero() -> dict:
    return {"admitted": 0, "installed": 0, "stalled": 0}


def _campaign_group(row: dict) -> dict:
    halted = row.get("status") == HALTED
    return {"counts": _zero(), "attrs": {"campaign_id": row["campaignId"], "halted": halted,
                                         "halted_wave": halted_wave(row) if halted else None}}


def _wave_group(cid: str, wave: int, max_rate: float, min_terminal: int) -> dict:
    return {"counts": {"admitted": 0, "stalled": 0, "terminal": 0, "failed": 0},
            "attrs": {"campaign_id": cid, "wave": wave, "max_failure_rate": max_rate,
                      "min_terminal": min_terminal}}


def campaign_key(cid: str) -> str:
    return f"c:{cid}"


def wave_key(cid: str, wave: int) -> str:
    return f"w:{cid}#{wave}"


def read(env: Mapping[str, str], clients: Clients, now: datetime.datetime, *,
         vehicles: list[dict] | None = None) -> dict[str, dict]:
    if not configured(env):
        return {"all": contract.figures_not_connected(TILE_ID, INTEGRATION_POINT)}
    source = tile_source(env)

    def body(scopes: list[str]) -> dict[str, dict]:
        campaigns_name = c.require(env, CAMPAIGNS_ENV)
        status_table = clients.ddb.Table(c.require(env, STATUS_ENV))
        stall_ms, default_rate, default_min_terminal = _env_settings(env)
        vehicle_rows = c.vehicles_or_scan(clients.ddb, env, vehicles)
        fleets = vin_fleets(vehicle_rows)
        # Every fleet in the registry gets an item (as the other vehicle tiles), even one whose
        # only cars were dropped as ambiguous by ``vin_fleets``.
        scopes.extend(sorted({r["fleetId"] for r in vehicle_rows
                              if isinstance(r.get("fleetId"), str) and r["fleetId"]}))

        ids = _in_flight_ids(clients.ddb.Table(campaigns_name))
        rows = [r for r in _batch_rows(clients.ddb, campaigns_name, ids)
                if isinstance(r.get("campaignId"), str) and r.get("status") in IN_FLIGHT
                and r.get("silRun") is not True]
        n_ms = c.now_ms(now)
        counts = {s: _zero() for s in ["all", *scopes]}
        groups: dict[str, dict[str, dict]] = {s: {} for s in counts}

        for row in sorted(rows, key=lambda r: r["campaignId"]):
            cid = row["campaignId"]
            th = row.get("thresholds") if isinstance(row.get("thresholds"), dict) else {}
            max_rate = _rate(th.get("maxFailureRate"))
            min_terminal = _int(th.get("minTerminal"))
            max_rate = default_rate if max_rate is None else max_rate
            min_terminal = default_min_terminal if min_terminal is None or min_terminal < 0 else min_terminal
            # `all` holds every in-flight campaign, with or without status rows yet.
            groups["all"][campaign_key(cid)] = _campaign_group(row)
            for sr in _status_rows(status_table, cid):
                state = sr.get("state")
                wave = _int(sr.get("wave"))
                updated = c.to_ms(sr.get("updatedAtMs"))
                stalled = state in PROGRESSING and (updated is None or n_ms - updated >= stall_ms)
                scope_keys = ["all"]
                fid = fleets.get(sr.get("vin"))
                if fid in counts:
                    scope_keys.append(fid)
                for s in scope_keys:
                    t = counts[s]
                    cg = groups[s].setdefault(campaign_key(cid), _campaign_group(row))
                    t["admitted"] += 1
                    cg["counts"]["admitted"] += 1
                    if state == "INSTALLED":
                        t["installed"] += 1
                        cg["counts"]["installed"] += 1
                    if stalled:
                        t["stalled"] += 1
                        cg["counts"]["stalled"] += 1
                    if wave is None or wave < 1:
                        continue
                    wg = groups[s].setdefault(wave_key(cid, wave), _wave_group(cid, wave, max_rate, min_terminal))
                    wg["counts"]["admitted"] += 1
                    if stalled:
                        wg["counts"]["stalled"] += 1
                    if state in TERMINAL:
                        wg["counts"]["terminal"] += 1
                    if state in FAILED:
                        wg["counts"]["failed"] += 1
        stamp = contract.iso(now)
        return {s: contract.figures_ok(TILE_ID, source=source, computed_at=stamp, counts=v, groups=groups[s])
                for s, v in counts.items()}

    return c.guarded(TILE_ID, source, body)
