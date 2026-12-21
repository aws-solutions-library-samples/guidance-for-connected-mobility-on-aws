"""Command Center live check (spec 2026-12-11-command-center, tasks.md T4.2).

Opt-in: does nothing unless ``LIVE_TESTS=1``. Strictly read-only against the stage: HTTPS
GETs as two demo users, DynamoDB Scans/DescribeTable, S3 GetObject on the FI caches through
the copied readers, CloudWatch Logs/metrics reads, Lambda GetFunctionConfiguration and
``iam:SimulatePrincipalPolicy``, ``iam:ListRolePolicies`` / ``GetRolePolicy`` / ``ListAttachedRolePolicies`` on the
refresher role, plus ``secretsmanager:GetSecretValue`` (demo-user passwords) and
``cognito-idp:InitiateAuth`` (their ID tokens). Nothing is written to AWS.

    LIVE_TESTS=1 .venv/bin/python services/command_center/tests/live_check.py --stage staging

Checks:
  tiles             ten tiles, the contract's ids
  freshness         every live tile has computed_at within contract.stale_limit_s, not stale
  parity_*          each live tile's headline against the number the owning screen shows
                    (connectivity, data_collection, quality, safety) or the FI cache in S3
                    (recall, warranty; read through the copied lifecycle readers)
  data_collection_campaign_count  the tile's "Active campaigns" vs the campaigns the
                    ``?health=behind`` screen reads (the headline's list is only a check
                    if the screen reads the same campaigns)
  not_in_role       kevin.dispatch (fleet-viewer + dispatcher) gets Quality not_in_role
  latency_client    p95 of 50 GETs <= 600 ms
  latency_lambda    API Lambda Duration p95 <= 250 ms (REPORT lines for those calls; the
                    AWS/Lambda metric p95 is recorded alongside)
  sec_refresher_logs  refresher ran in the last 30 min, no AccessDenied
  sec_iam_*         simulate GetItem on the cache table: non-command_center key denied,
                    command_center key allowed
  sec_episodes_maker  FleetManager (connected-services) gets 200 on the episodes route
  parity_ota        (T5.1) headline and "Halted waves" against the OTA campaigns table read
                    independently (Scan, RUNNING/HALTED, bench runs excluded), and against the
                    OTA API's campaign list (what the Rollout Monitor's picker reads) when the
                    maker user may read it; SKIPPED "no OTA campaigns on staging" when both are 0
  sec_iam_ota_*     simulate the refresher role on the three OTA reads: each with the provider's
                    projection allowed; ``signLog``, no projection, ``ALL_*`` selects and an extra
                    attribute denied (simulations, not reads as the role)
  sec_iam_ota_policy_shape  (security t51 c3 S2) the refresher role's deployed policy read back with
                    ``iam:GetRolePolicy``: the three OTA statements equal the expected shape exactly
                    (action, resource, every condition key and attribute), no other Allow statement
                    reaches an OTA table, and no managed policy but AWSLambdaBasicExecutionRole

Mutation hook (test-only): ``CC_LIVE_OVERRIDE=<route>:<path.json>`` replaces that route's
response with the file's JSON; ``<route>`` is one of ``connectivity``, ``quality``,
``episodes``, ``dc_campaigns``, ``ota_campaigns``. The matching parity check must FAIL.

Appends one JSON line per run to
``.kiro/specs/2026-12-11-command-center/run/live_check_record.jsonl``: no tokens, passwords,
ARNs or account ids (the line is checked before it is written).

Exit: 0 every check PASS; 3 no FAIL but at least one SKIPPED (a skip is not a pass); 1 any FAIL.
"""
from __future__ import annotations

import argparse
import base64
import datetime
import json
import logging
import math
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

_HERE = os.path.dirname(os.path.abspath(__file__))
_PKG = os.path.dirname(_HERE)
_REPO = os.path.abspath(os.path.join(_PKG, "..", ".."))
for _p in (os.path.join(_PKG, "_shared"), _PKG):
    if _p not in sys.path:
        sys.path.insert(0, _p)

RECORD = os.path.join(_REPO, ".kiro", "specs", "2026-12-11-command-center", "run", "live_check_record.jsonl")
REGION = "us-west-2"
MAKER_USER = "FleetManager@example.com"
SCOPED_USER = "kevin.dispatch@example.com"
LIVE_TILES = ("safety", "ota", "connectivity", "data_collection", "quality", "recall", "warranty")
LATENCY_CALLS = 50
CLIENT_P95_MS = 600
LAMBDA_P95_MS = 250
OVERRIDE_ROUTES = ("connectivity", "quality", "episodes", "dc_campaigns", "ota_campaigns")
OTA_IN_FLIGHT = ("RUNNING", "HALTED")

PASS, FAIL, SKIPPED = "PASS", "FAIL", "SKIPPED"


# ── helpers ──────────────────────────────────────────────────────────────────

def utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def parse_iso(s: Any) -> datetime.datetime | None:
    import contract
    return contract.parse_iso(s)


def same_second(a: Any, b: Any) -> bool:
    """Two ISO stamps name the same second (the snapshot stores whole seconds, caches keep microseconds)."""
    x, y = parse_iso(a), parse_iso(b)
    return x is not None and y is not None and int(x.timestamp()) == int(y.timestamp())


def p95(values: list[float]) -> float | None:
    if not values:
        return None
    s = sorted(values)
    return s[max(0, math.ceil(0.95 * len(s)) - 1)]


def result(status: str, **numbers: Any) -> dict:
    return {"status": status, **numbers}


def runtime_config(boto: Any, stage: str) -> dict:
    """``window.runtimeConfig`` from the CS portal's served runtime-config.js.

    The portal origin is the ``CallbackOrigin`` output of ``cms-<stage>-connected-services-ui``
    (DescribeStacks), so no hostname is written here.
    """
    stack = boto.client("cloudformation", region_name=REGION).describe_stacks(
        StackName=f"cms-{stage}-connected-services-ui")["Stacks"][0]
    origin = next(o["OutputValue"] for o in stack.get("Outputs", []) if o["OutputKey"] == "CallbackOrigin")
    with urllib.request.urlopen(origin.rstrip("/") + "/runtime-config.js", timeout=15) as r:
        text = r.read().decode()
    body = text[text.index("{"): text.rindex("}") + 1]
    return json.loads(body)


class Api:
    """GETs with a Cognito ID token (``Bearer``, as the CS clients send it). Never logs the token."""

    def __init__(self, cfg: dict, boto: Any):
        self.cfg = cfg
        self.cs = cfg["connectedServicesApiEndpoint"].rstrip("/")
        self.dp = (cfg.get("dataProcessingApiEndpoint") or "").rstrip("/")
        self.boto = boto
        self._tokens: dict[str, str] = {}
        override = os.environ.get("CC_LIVE_OVERRIDE", "")
        self.override: tuple[str, str] | None = None
        if override:
            key, _, path = override.partition(":")
            if key not in OVERRIDE_ROUTES or not path:
                raise SystemExit(f"CC_LIVE_OVERRIDE must be <route>:<path>, route in {OVERRIDE_ROUTES}")
            self.override = (key, path)

    def _password(self, user: str) -> str:
        sm = self.boto.client("secretsmanager", region_name=REGION)
        if user == MAKER_USER:
            return sm.get_secret_value(SecretId="cms-staging-demo-user-password")["SecretString"].strip()
        return json.loads(sm.get_secret_value(SecretId="cms-staging-demo-persona-passwords")["SecretString"])[user]

    def token(self, user: str) -> str:
        if user not in self._tokens:
            r = self.boto.client("cognito-idp", region_name=self.cfg.get("cognitoRegion") or REGION).initiate_auth(
                ClientId=self.cfg["cognitoClientId"], AuthFlow="USER_PASSWORD_AUTH",
                AuthParameters={"USERNAME": user, "PASSWORD": self._password(user)})
            self._tokens[user] = r["AuthenticationResult"]["IdToken"]
        return self._tokens[user]

    def claims(self, user: str) -> dict:
        payload = self.token(user).split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload))

    def get(self, user: str, url: str, route: str | None = None) -> tuple[int, Any, float]:
        """``(status, json body or error text, elapsed ms)``; ``route`` names the override slot."""
        if self.override and route == self.override[0]:
            with open(self.override[1], encoding="utf-8") as fh:
                return 200, json.load(fh), 0.0
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {self.token(user)}",
                                                   "Accept": "application/json"})
        t0 = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                body = json.loads(r.read())
                return r.status, body, (time.monotonic() - t0) * 1000
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode(errors="replace")[:200], (time.monotonic() - t0) * 1000

    def cs_get(self, user: str, path: str, route: str | None = None) -> tuple[int, Any, float]:
        return self.get(user, self.cs + path, route)


def command_center(api: Api, user: str) -> dict:
    status, body, _ = api.cs_get(user, "/api/v1/command-center")
    if status != 200 or not isinstance(body, dict):
        raise RuntimeError(f"command-center GET returned {status}")
    return body


def tiles_by_id(body: dict) -> dict[str, dict]:
    return {t["id"]: t for t in body.get("tiles") or []}


def supporting(tile: dict, label: str) -> Any:
    for s in tile.get("supporting") or []:
        if s.get("label") == label:
            return s.get("value")
    return None


def wait_for_new_generation(api: Api, after: str | None, limit_s: int = 420) -> dict:
    """The command-center body once its generation differs from ``after`` (refresher runs every 5 min)."""
    deadline = time.monotonic() + limit_s
    body = command_center(api, MAKER_USER)
    while body.get("generation_id") == after and time.monotonic() < deadline:
        time.sleep(10)
        body = command_center(api, MAKER_USER)
    return body


# ── checks ───────────────────────────────────────────────────────────────────

def check_tiles(body: dict) -> dict:
    import contract
    ids = [t.get("id") for t in body.get("tiles") or []]
    ok = len(ids) == 10 and set(ids) == set(contract.TILE_IDS)
    return result(PASS if ok else FAIL, count=len(ids),
                  states={t["id"]: t.get("state") for t in body.get("tiles") or []})


def check_freshness(body: dict, doc: dict, now: datetime.datetime) -> dict:
    import contract
    tiles = tiles_by_id(body)
    per: dict[str, dict] = {}
    ok = True
    for tid in LIVE_TILES:
        t = tiles.get(tid) or {}
        limit = contract.stale_limit_s(doc["tiles"][tid])
        at = parse_iso(t.get("computed_at"))
        age = None if at is None else int((now - at).total_seconds())
        good = (at is not None and age <= limit and t.get("stale") is False
                and t.get("state") in ("ok", "attention", "action"))
        ok = ok and good
        per[tid] = {"age_s": age, "limit_s": limit, "state": t.get("state"), "stale": t.get("stale"),
                    "ok": good}
    return result(PASS if ok else FAIL, tiles=per)


def check_connectivity(api: Api, body: dict, boto: Any, env: dict) -> dict:
    """Headline vs ``/population/vehicles?connection=silent_24h`` total.

    The tile is computed at ``snapshot_at``; the list is computed now. Cars cross the 24 h and
    30 d boundaries in between, so the band is the number of listed cars whose silent_24h
    classification differs between the two instants (vehicles-table Scan, read-only, the
    provider's own rules). PASS when ``|route - tile| <= band``.
    """
    import contract
    from providers import Clients
    from providers import connectivity as conn
    tile = tiles_by_id(body)["connectivity"]
    headline = tile["headline"]["value"]
    snap_at = parse_iso(tile.get("computed_at"))
    status, resp, _ = api.cs_get(MAKER_USER, "/api/v1/fleet-intelligence/population/vehicles?"
                                 + urllib.parse.urlencode({"connection": "silent_24h", "limit": 1}),
                                 route="connectivity")
    route_at = utcnow()
    if status != 200 or not isinstance(resp, dict):
        return result(FAIL, reason=f"vehicles route {status}", tile=headline)
    route_total = resp.get("total")
    # Band: re-classify the current table at both instants.
    from providers import _common as c
    rows = c.scan_vehicles(boto.resource("dynamodb", region_name=REGION), env["VEHICLES_TABLE_NAME"])
    listed = conn.listed_rows(rows)
    import connection_status as cs

    def silent_set(at: datetime.datetime) -> set[str]:
        n_ms = int(at.timestamp() * 1000)
        out = set()
        for r in listed:
            connected = cs.resolve_connection_status(r, n_ms) == cs.CONNECTED
            last = cs.resolve_last_seen_ms(r, n_ms)
            if last is None or connected:
                continue
            age = (n_ms - last) / 1000
            if conn.SILENT_AFTER_S < age <= conn.ACTIVE_WITHIN_S:
                out.add(r["vin"])
        return out

    at_snap, at_route = silent_set(snap_at), silent_set(route_at)
    band = len(at_snap ^ at_route)
    figures = conn.read({}, Clients(ddb=None, s3=None), snap_at, vehicles=rows)["all"]
    ok = isinstance(route_total, int) and isinstance(headline, int) and abs(route_total - headline) <= band
    return result(PASS if ok else FAIL, tile=headline, route_total=route_total,
                  diff=None if not isinstance(route_total, int) else route_total - headline,
                  band=band, scan_at_snapshot=len(at_snap), scan_at_route=len(at_route),
                  scan_provider_at_snapshot=figures.get("counts", {}).get("silent_24h"),
                  elapsed_s=int((route_at - snap_at).total_seconds()),
                  note="band = listed cars whose silent_24h status differs between snapshot and route time")


def _group_campaigns(rows: list[dict]) -> list[dict]:
    """``campaignGrouping.ts::groupCampaigns`` + ``filterOemOwnedGroups`` + ``isRunning``."""
    by: dict[str, dict] = {}
    for r in rows:
        name = r.get("campaignName")
        if not name:
            continue
        e = by.setdefault(name, {"name": name, "template": None, "vehicles": [], "other": []})
        target = r.get("targetArn") or ""
        if target == "template":
            e["template"] = r
        elif target.startswith("vehicle:"):
            e["vehicles"].append(r)
        else:
            e["other"].append(r)
    out = []
    for e in by.values():
        if e["template"] is not None:
            visible = e["template"].get("owner") == "oem"
        else:
            visible = any(r.get("owner") == "oem" for r in e["vehicles"] + e["other"])
        # Templates are stored ACTIVE; a campaign runs when a per-car row is RUNNING (issue
        # 2026-12-12-command-center-data-collection-campaign-count).
        running = any(r.get("status") == "RUNNING" for r in e["vehicles"])
        if visible:
            out.append({**e, "running": running})
    return sorted(out, key=lambda g: g["name"])


def check_data_collection(api: Api, body: dict) -> dict:
    """Headline vs the campaigns screen's ``?health=behind`` car total (OUTDATED/MISSING/NOT_SENT).

    Decisions "Click-through filters aligned": the tile also counts PENDING cars past the 1 h
    grace, which the screen cannot see, so PASS when ``list <= tile <= list + PENDING``.
    """
    tile = tiles_by_id(body)["data_collection"]
    headline = tile["headline"]["value"]
    if not api.dp:
        return result(FAIL, reason="dataProcessingApiEndpoint not in runtime config")
    status, resp, _ = api.get(MAKER_USER, api.dp + "/campaigns", route="dc_campaigns")
    if status != 200 or not isinstance(resp, dict):
        return result(FAIL, reason=f"campaigns route {status}", tile=headline)
    groups = [g for g in _group_campaigns(resp.get("campaigns") or []) if g["running"]]
    behind = pending = 0
    unknown: list[str] = []
    for g in groups:
        s, r, _ = api.get(MAKER_USER, api.dp + "/campaigns?" + urllib.parse.urlencode({"name": g["name"]}))
        if s != 200 or not isinstance(r, dict):
            unknown.append(g["name"])
            continue
        for entry in r.get("carCountsByModel") or []:
            for st, n in (entry.get("byStatus") or {}).items():
                if not isinstance(n, int) or n <= 0:
                    continue
                if st in ("OUTDATED", "MISSING", "NOT_SENT"):
                    behind += n
                elif st == "PENDING":
                    pending += n
    ok = not unknown and isinstance(headline, int) and behind <= headline <= behind + pending
    rows = resp.get("campaigns") or []
    # Independent of `_group_campaigns`: names with a RUNNING `vehicle:` row, less names the
    # screen hides (template not oem-owned, or no template and no oem-owned row).
    templ_owner = {r.get("campaignName"): r.get("owner") for r in rows if r.get("targetArn") == "template"}
    oem_named = {r.get("campaignName") for r in rows if r.get("owner") == "oem"}
    running_names = {r.get("campaignName") for r in rows
                     if r.get("status") == "RUNNING" and r.get("campaignName")
                     and str(r.get("targetArn") or "").startswith("vehicle:")
                     and (templ_owner.get(r.get("campaignName")) == "oem"
                          if r.get("campaignName") in templ_owner else r.get("campaignName") in oem_named)}
    running_rows = sum(1 for r in rows if r.get("status") == "RUNNING")
    return (
        result(PASS if ok else FAIL, tile=headline, list_behind=behind, list_pending=pending,
               band=[behind, behind + pending], screen_running_campaigns=len(groups),
               unknown_campaigns=len(unknown), vacuous=(headline == 0 and behind == 0 and not groups)),
        _dc_campaign_count(tile, len(groups), running_names, running_rows),
    )


def _dc_campaign_count(tile: dict, screen_running: int, running_names: set, running_rows: int) -> dict:
    """Supporting "Active campaigns" vs what the ``?health=behind`` screen reads.

    The headline's list is only meaningful if the screen reads the campaigns the tile counts.
    figures.md: ``active_campaigns`` is a count of campaigns (distinct).
    """
    shown = supporting(tile, "Active campaigns")
    ok = shown == screen_running == len(running_names)
    return result(PASS if ok else FAIL, tile_active_campaigns=shown, screen_running_campaigns=screen_running,
                  distinct_running_campaign_names=len(running_names), running_rows=running_rows)


def check_quality(api: Api, body: dict, doc: dict) -> dict:
    """Headline vs ``/population/signals`` filtered by the attention rule (QualitySignalsView ?minRise&minAffected)."""
    tile = tiles_by_id(body)["quality"]
    headline = tile["headline"]["value"]
    att = doc["tiles"]["quality"]["attention"]
    min_rise, min_aff = att["min_rise_ratio"], att["min_vehicles_affected_30d"]
    items: list[dict] = []
    token = None
    computed_at = None
    for _ in range(20):
        qs = {"limit": 500, **({"pageToken": token} if token else {})}
        s, r, _ = api.cs_get(MAKER_USER, "/api/v1/fleet-intelligence/population/signals?" + urllib.parse.urlencode(qs),
                             route="quality")
        if s != 200 or not isinstance(r, dict):
            return result(FAIL, reason=f"signals route {s}", tile=headline)
        items.extend(r.get("data") or [])
        computed_at = r.get("computedAt", computed_at)
        token = r.get("nextPageToken")
        if not token:
            break
    else:
        return result(FAIL, reason="signals route did not finish in 20 pages", tile=headline)
    matched = [i for i in items
               if i.get("riseRatio") is not None and i["riseRatio"] >= min_rise
               and i.get("vehiclesAffected30d") is not None and i["vehiclesAffected30d"] >= min_aff]
    same_cache = same_second(computed_at, tile.get("computed_at"))
    ok = headline == len(matched) and same_cache
    return result(PASS if ok else FAIL, tile=headline, route_matching=len(matched), route_signals=len(items),
                  filter={"minRise": min_rise, "minAffected": min_aff}, same_cache_computed_at=same_cache,
                  tile_vehicles_affected=supporting(tile, "Vehicles affected"),
                  route_vehicles_affected=sum(i["vehiclesAffected30d"] for i in matched))


def check_safety(api: Api, body: dict, boto: Any, env: dict) -> dict:
    """Headline (opened_24h) vs ``/critical-events/episodes?window=24h&status=all`` count.

    The tile counts geofence episodes on their own "Geofence" line, open only, never in the
    headline or "Open now" (spec 2026-12-12-geofencing D12); the route lists both kinds and marks
    fence episodes ``family: "geofence"``. So the headline is compared with the route's non-fence
    episodes, "Open now" with the non-fence ``status=open`` episodes, and the "Geofence" line with
    the fence ``status=open`` episodes (prompt 290: comparing the headline with the route's whole
    count FAILED 11 vs 17 once fence episodes existed on staging).

    SKIPPED "no episodes on staging" when every compared number is 0 on both sides (critical
    events stage 2 not deployed, or nothing fired): 0 == 0 then proves nothing. The table's
    EP# count at any age is recorded so the reader can tell "none ever" from "none today".
    """
    from boto3.dynamodb.conditions import Attr
    tile = tiles_by_id(body)["safety"]
    headline = tile["headline"]["value"]
    s, r, _ = api.cs_get(MAKER_USER, "/api/v1/critical-events/episodes?window=24h&status=all", route="episodes")
    if s != 200 or not isinstance(r, dict):
        return result(FAIL, reason=f"episodes route {s}", tile=headline)
    truncated = r.get("truncated")
    all_p0, all_fence = _split_fence(r)
    table = boto.resource("dynamodb", region_name=REGION).Table(env["CRITICAL_EVENTS_TABLE_NAME"])
    ep_total, kwargs = 0, {"FilterExpression": Attr("episodeKey").begins_with("EP#"), "Select": "COUNT"}
    for _ in range(50):
        page = table.scan(**kwargs)
        ep_total += page.get("Count", 0)
        if not page.get("LastEvaluatedKey"):
            break
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
    s2, r2, _ = api.cs_get(MAKER_USER, "/api/v1/critical-events/episodes?window=24h&status=open")
    open_p0 = open_fence = None
    open_truncated = None
    if s2 == 200 and isinstance(r2, dict):
        open_p0, open_fence = _split_fence(r2)
        open_truncated = r2.get("truncated")
    numbers = {"tile": headline, "route_count": all_p0, "route_fence_count": all_fence,
               "route_truncated": truncated, "route_open_truncated": open_truncated,
               "tile_open_now": supporting(tile, "Open now"), "route_open_count": open_p0,
               "tile_geofence_open": supporting(tile, "Geofence"), "route_fence_open_count": open_fence,
               "table_episode_items_any_age": ep_total}
    overridden = bool(api.override and api.override[0] == "episodes")
    compared = (headline, all_p0, numbers["tile_open_now"], open_p0, numbers["tile_geofence_open"], open_fence)
    if all(v == 0 for v in compared) and not overridden:
        # 0 == 0 proves nothing about the count; a skip is not a pass.
        return result(SKIPPED, reason="no episodes on staging", detail="none opened in the last 24 h", **numbers)
    ok = (truncated is False and open_truncated is False and headline == all_p0
          and numbers["tile_open_now"] == open_p0 and numbers["tile_geofence_open"] == open_fence)
    return result(PASS if ok else FAIL, **numbers)


def _split_fence(route_body: dict) -> tuple[int | None, int | None]:
    """(non-fence, fence) episode counts of an episodes-route body; (None, None) if unreadable.

    Fence = the route's emitted ``family == "geofence"``. The route sets it on any episode with a
    ``geofenceId`` or a stored ``family: geofence``; the Safety provider tests only the stored
    ``family`` (spec 2026-12-12-geofencing D12). The Flink store always writes ``family`` on fence
    episodes, and if the two ever differed this check would FAIL, not pass (review p290 c1).
    """
    eps = route_body.get("episodes")
    if not isinstance(eps, list) or route_body.get("count") != len(eps):
        return None, None
    fence = sum(1 for e in eps if isinstance(e, dict) and e.get("family") == "geofence")
    return len(eps) - fence, fence


def _fi_env(env: dict) -> None:
    """The copied FI readers resolve their S3 roots from these (values never recorded)."""
    os.environ["ATHENA_OUTPUT_LOC"] = env["ATHENA_OUTPUT_LOC"]
    os.environ["ADP_REGION"] = env["ADP_REGION"]


def _load_view(kind: str, boto: Any, env: dict) -> tuple[dict, str | None]:
    import lifecycle_cache
    import recall_source
    _fi_env(env)
    s3 = boto.client("s3", region_name=env["ADP_REGION"])
    root = (lifecycle_cache.recall_views_root() if kind == lifecycle_cache.KIND_RECALL
            else lifecycle_cache.warranty_views_root())
    manifest = lifecycle_cache.load_manifest(0, kind=kind, root=root,
                                             max_age_seconds=recall_source.RECALL_MAX_AGE_SECONDS, s3_client=s3)
    view = lifecycle_cache.load_view(manifest, kind, lifecycle_cache.scope_name(None),
                                     scope={"fleetId": None}, s3_client=s3)
    return view, manifest.get("computedAt")


def check_recall(body: dict, boto: Any, env: dict) -> dict:
    """Headline (open campaigns) and supporting figures vs the FI recall views cache in S3."""
    import lifecycle_cache
    import recall_source
    tile = tiles_by_id(body)["recall"]
    try:
        view, cache_at = _load_view(lifecycle_cache.KIND_RECALL, boto, env)
    except lifecycle_cache.ViewUnavailable as exc:
        return result(FAIL, reason=f"recall cache {exc.reason}")
    summary = recall_source.get_fleet_summary(None, view)
    open_c = unrem = dnd = po = 0
    for camp in summary.get("campaigns") or []:
        conf, pop, rem = (camp.get(k) if isinstance(camp.get(k), int) else 0
                          for k in ("confirmed", "population", "remedied"))
        unrem += conf + pop
        total = conf + pop + rem
        if total > 0 and rem < total:
            open_c += 1
            dnd += camp.get("do_not_drive") is True
            po += camp.get("park_outside") is True
    cache = {"campaigns_open": open_c, "unremedied": unrem, "dnd": dnd, "po": po}
    shown = {"campaigns_open": tile["headline"]["value"], "unremedied": supporting(tile, "Unremedied cars"),
             "dnd": supporting(tile, "Do-not-drive campaigns"), "po": supporting(tile, "Park-outside campaigns")}
    same = same_second(cache_at, tile.get("computed_at"))
    ok = summary.get("available") is True and cache == shown and same
    return result(PASS if ok else FAIL, tile=shown, cache=cache, same_cache_computed_at=same)


def check_warranty(body: dict, boto: Any, env: dict) -> dict:
    """Headline (recovered YTD) and supporting figures vs the FI warranty views cache in S3."""
    import lifecycle_cache
    import recall_source
    tile = tiles_by_id(body)["warranty"]
    try:
        view, cache_at = _load_view(lifecycle_cache.KIND_WARRANTY, boto, env)
    except lifecycle_cache.ViewUnavailable as exc:
        return result(FAIL, reason=f"warranty cache {exc.reason}")
    today = utcnow().date()
    summary = recall_source.get_warranty_summary(None, view, today=today)
    claims = recall_source.get_warranty_claims(None, view)
    year = str(today.year)
    cache = {
        "recovered_ytd_usd": summary.get("recovered_ytd_usd") or 0,
        "candidates": len(claims.get("candidates") or []),
        "coverage_expiring_30d": summary.get("coverage_expiring_30d_vehicles"),
        "paid_claims_ytd": sum(1 for cl in claims.get("claims") or []
                               if cl.get("status") == "Paid" and str(cl.get("paid_at") or "").startswith(year)),
    }
    shown = {"recovered_ytd_usd": tile["headline"]["value"], "candidates": supporting(tile, "Claim candidates"),
             "coverage_expiring_30d": supporting(tile, "Coverage expiring in 30 days"),
             "paid_claims_ytd": supporting(tile, "Paid claims this year")}
    same = same_second(cache_at, tile.get("computed_at"))
    ok = summary.get("available") is True and claims.get("available") is True and cache == shown and same
    return result(PASS if ok else FAIL, tile=shown, cache=cache, same_cache_computed_at=same)


def check_not_in_role(api: Api) -> dict:
    import _auth
    claims = api.claims(SCOPED_USER)
    groups = _auth.parse_groups(claims)
    fleets = _auth.parse_fleet_ids(claims)
    body = command_center(api, SCOPED_USER)
    tiles = tiles_by_id(body)
    q = tiles.get("quality") or {}
    ok = q.get("state") == "not_in_role" and q.get("headline", {}).get("value") is None and len(tiles) == 10
    return result(PASS if ok else FAIL, user=SCOPED_USER, groups=sorted(groups),
                  fleet_claim_count=len(fleets), quality_state=q.get("state"),
                  states={t: v.get("state") for t, v in tiles.items()})


def check_latency(api: Api, boto: Any, api_fn: str) -> tuple[dict, dict]:
    api.token(MAKER_USER)
    command_center(api, MAKER_USER)  # warm
    t_start = utcnow()  # after the warm call: REPORT lines are stamped at invocation end
    times: list[float] = []
    codes: list[int] = []
    for _ in range(LATENCY_CALLS):
        s, _, ms = api.cs_get(MAKER_USER, "/api/v1/command-center")
        codes.append(s)
        times.append(ms)
    t_end = utcnow() + datetime.timedelta(seconds=2)
    client_p95 = p95(times)
    client = result(PASS if client_p95 is not None and client_p95 <= CLIENT_P95_MS and set(codes) == {200} else FAIL,
                    calls=len(times), p95_ms=round(client_p95, 1), p50_ms=round(sorted(times)[len(times) // 2], 1),
                    max_ms=round(max(times), 1), non_200=sum(1 for c in codes if c != 200))

    logs = boto.client("logs", region_name=REGION)
    group = f"/aws/lambda/{api_fn}"
    durations: list[float] = []
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        durations = []
        kwargs = {"logGroupName": group, "startTime": int(t_start.timestamp() * 1000),
                  "endTime": int(t_end.timestamp() * 1000), "filterPattern": '"REPORT RequestId"'}
        while True:
            page = logs.filter_log_events(**kwargs)
            for ev in page.get("events", []):
                m = re.search(r"\tDuration: ([\d.]+) ms", ev["message"])
                if m:
                    durations.append(float(m.group(1)))
            if not page.get("nextToken"):
                break
            kwargs["nextToken"] = page["nextToken"]
        if len(durations) >= LATENCY_CALLS:
            break
        time.sleep(15)
    lam_p95 = p95(durations)

    cw = boto.client("cloudwatch", region_name=REGION)
    m_start = t_start.replace(second=0, microsecond=0)
    period = 60 * (math.ceil((t_end - m_start).total_seconds() / 60))
    metric_p95 = None
    for _ in range(12):
        dp = cw.get_metric_statistics(
            Namespace="AWS/Lambda", MetricName="Duration", Dimensions=[{"Name": "FunctionName", "Value": api_fn}],
            StartTime=m_start, EndTime=m_start + datetime.timedelta(seconds=period), Period=period,
            ExtendedStatistics=["p95"]).get("Datapoints", [])
        if dp and dp[0].get("ExtendedStatistics", {}).get("p95") is not None:
            metric_p95 = round(dp[0]["ExtendedStatistics"]["p95"], 1)
            # Metric data lands in stages; wait until its sample covers our calls.
            if dp[0].get("SampleCount", 0) >= LATENCY_CALLS or len(durations) < LATENCY_CALLS:
                break
        time.sleep(15)
    ok = lam_p95 is not None and len(durations) >= LATENCY_CALLS and lam_p95 <= LAMBDA_P95_MS
    lam = result(PASS if ok else FAIL, invocations_in_window=len(durations),
                 p95_ms=None if lam_p95 is None else round(lam_p95, 1),
                 max_ms=round(max(durations), 1) if durations else None,
                 metric_p95_ms=metric_p95, metric_period_s=period,
                 source="REPORT lines in the API Lambda's log group for the call window")
    return client, lam


def check_refresher_logs(boto: Any, refresh_fn: str) -> dict:
    logs = boto.client("logs", region_name=REGION)
    group = f"/aws/lambda/{refresh_fn}"
    start = int((time.time() - 1800) * 1000)

    def count(pattern: str) -> int:
        n, kwargs = 0, {"logGroupName": group, "startTime": start, "filterPattern": pattern}
        while True:
            page = logs.filter_log_events(**kwargs)
            n += len(page.get("events", []))
            if not page.get("nextToken"):
                return n
            kwargs["nextToken"] = page["nextToken"]

    runs = count('"REPORT RequestId"')
    denied = count("AccessDenied")
    errors = count("?ERROR ?Traceback")
    failed = count('"read failed"')
    ok = runs >= 1 and denied == 0
    return result(PASS if ok else FAIL, window_min=30, runs=runs, access_denied=denied,
                  error_lines=errors, provider_read_failed_lines=failed)


def check_iam(boto: Any, role_arn: str, table_name: str) -> tuple[dict, dict]:
    iam = boto.client("iam")
    table_arn = boto.client("dynamodb", region_name=REGION).describe_table(TableName=table_name)["Table"]["TableArn"]

    def sim(key: str) -> str:
        r = iam.simulate_principal_policy(
            PolicySourceArn=role_arn, ActionNames=["dynamodb:GetItem"], ResourceArns=[table_arn],
            ContextEntries=[{"ContextKeyName": "dynamodb:LeadingKeys", "ContextKeyType": "stringList",
                             "ContextKeyValues": [key]}])
        return r["EvaluationResults"][0]["EvalDecision"]

    other, own = "dashboard_metrics_manifest", "command_center_manifest"
    d_other, d_own = sim(other), sim(own)
    return (result(PASS if d_other != "allowed" else FAIL, action="dynamodb:GetItem", table=table_name,
                   leading_key=other, decision=d_other),
            result(PASS if d_own == "allowed" else FAIL, action="dynamodb:GetItem", table=table_name,
                   leading_key=own, decision=d_own))


def _ota_active(rows: list[dict]) -> tuple[int, int]:
    """``(in-flight campaigns, halted)`` over campaign rows, bench (``silRun``) runs excluded."""
    live = [r for r in rows if r.get("status") in OTA_IN_FLIGHT and r.get("silRun") is not True]
    return len(live), sum(1 for r in live if r.get("status") == "HALTED")


def check_ota(api: Api, body: dict, boto: Any, env: dict) -> dict:
    """OTA headline and halted waves vs the OTA campaigns table and the OTA API's list (T5.1)."""
    tile = tiles_by_id(body)["ota"]
    if tile.get("state") == "not_connected":
        return result(FAIL, reason="OTA tile not connected (OTA_CAMPAIGNS_TABLE unset on the refresher)")
    headline, halted = tile["headline"]["value"], supporting(tile, "Halted waves")
    table = env.get("OTA_CAMPAIGNS_TABLE") or ""
    ddb = boto.client("dynamodb", region_name=REGION)
    rows: list[dict] = []
    kwargs: dict = {"TableName": table, "ProjectionExpression": "campaignId, #st, silRun",
                    "ExpressionAttributeNames": {"#st": "status"}}
    while True:
        page = ddb.scan(**kwargs)
        rows += [{"status": (i.get("status") or {}).get("S"), "silRun": (i.get("silRun") or {}).get("BOOL")}
                 for i in page.get("Items", [])]
        if not page.get("LastEvaluatedKey"):
            break
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
    table_active, table_halted = _ota_active(rows)
    screen_active = screen_halted = None
    screen_status = None
    ota_url = (api.cfg.get("otaApiEndpoint") or "").rstrip("/")
    if ota_url:
        screen_status, resp, _ = api.get(MAKER_USER, ota_url + "/campaigns", route="ota_campaigns")
        if screen_status == 200 and isinstance(resp, dict):
            screen_active, screen_halted = _ota_active(resp.get("items") or [])
    numbers = dict(tile=headline, tile_halted_waves=halted, table_active=table_active, table_halted=table_halted,
                   screen_http_status=screen_status, screen_active=screen_active, screen_halted=screen_halted,
                   tile_stalled_cars=supporting(tile, "Stalled cars"))
    if headline == 0 and table_active == 0 and not screen_active:
        return result(SKIPPED, reason="no OTA campaigns on staging", **numbers)
    ok = (headline == table_active and halted == table_halted
          and (screen_active is None or (screen_active, screen_halted) == (table_active, table_halted)))
    return result(PASS if ok else FAIL, **numbers)


def check_iam_ota(boto: Any, role_arn: str, env: dict) -> tuple[dict, dict]:
    """The refresher reads OTA campaign rows only through the provider's projection."""
    from providers import ota as ota_provider  # _PKG is on sys.path (module top)
    iam = boto.client("iam")
    table = env.get("OTA_CAMPAIGNS_TABLE") or ""
    table_arn = boto.client("dynamodb", region_name=REGION).describe_table(TableName=table)["Table"]["TableArn"]

    status_table = env.get("OTA_VEHICLE_STATUS_TABLE") or ""
    status_arn = boto.client("dynamodb", region_name=REGION).describe_table(
        TableName=status_table)["Table"]["TableArn"]
    campaign_index = f"{table_arn}/index/{ota_provider.CAMPAIGN_STATUS_INDEX}"
    status_index = f"{status_arn}/index/{ota_provider.VEHICLE_STATUS_INDEX}"

    def sim(action: str, arn: str, attrs: list[str] | None, select: str | None = "SPECIFIC_ATTRIBUTES") -> str:
        ctx = [] if select is None else [
            {"ContextKeyName": "dynamodb:Select", "ContextKeyType": "string", "ContextKeyValues": [select]}]
        if attrs is not None:
            ctx.append({"ContextKeyName": "dynamodb:Attributes", "ContextKeyType": "stringList",
                        "ContextKeyValues": attrs})
        kw = {"ContextEntries": ctx} if ctx else {}
        r = iam.simulate_principal_policy(PolicySourceArn=role_arn, ActionNames=[action], ResourceArns=[arn], **kw)
        return r["EvaluationResults"][0]["EvalDecision"]

    allowed = {
        # A real BatchGetItem carries Attributes but never Select (review t51 c4 S1).
        "batch_projection": sim("dynamodb:BatchGetItem", table_arn, list(ota_provider.CAMPAIGN_ROW_ATTRIBUTES),
                                None),
        "campaign_index_projection": sim("dynamodb:Query", campaign_index,
                                         list(ota_provider.CAMPAIGN_INDEX_ATTRIBUTES)),
        "status_index_projection": sim("dynamodb:Query", status_index, list(ota_provider.STATUS_ROW_ATTRIBUTES)),
    }
    denied = {
        "batch_signLog": sim("dynamodb:BatchGetItem", table_arn, ["campaignId", "signLog"], None),
        # BatchGetItem has no Select parameter: a request with no projection reaches IAM with neither
        # key, so only the grant's `Null: {"dynamodb:Attributes": "false"}` refuses it (security t51 c2).
        "batch_no_projection": sim("dynamodb:BatchGetItem", table_arn, None, None),
        "campaign_index_extra_attribute": sim("dynamodb:Query", campaign_index,
                                              [*ota_provider.CAMPAIGN_INDEX_ATTRIBUTES, "haltHistory"]),
        # A Query with no projection and no Select carries neither key: only Null refuses it (security t51 c3 S1).
        "campaign_index_no_projection": sim("dynamodb:Query", campaign_index, None, None),
        "status_index_no_projection": sim("dynamodb:Query", status_index, None, None),
        "campaign_index_all_projected": sim("dynamodb:Query", campaign_index, None, "ALL_PROJECTED_ATTRIBUTES"),
        "status_index_extra_attribute": sim("dynamodb:Query", status_index,
                                            [*ota_provider.STATUS_ROW_ATTRIBUTES, "offerId"]),
        "status_index_all_attributes": sim("dynamodb:Query", status_index, None, "ALL_ATTRIBUTES"),
    }
    return (result(PASS if all(d == "allowed" for d in allowed.values()) else FAIL, decisions=allowed),
            result(PASS if all(d != "allowed" for d in denied.values()) else FAIL, decisions=denied))


OTA_POLICY_SIDS = ("CommandCenterOtaCampaignIndex", "CommandCenterOtaCampaignRows", "CommandCenterOtaVehicleStatus")
LAMBDA_BASIC_POLICY = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"


def _strs(v: Any) -> list[str]:
    """An IAM policy value as a sorted list of strings (IAM returns a one-item list as a bare string)."""
    return sorted(str(x) for x in (v if isinstance(v, list) else [v]))


def _norm_condition(cond: Any) -> dict:
    if cond is None:
        return {}
    if not isinstance(cond, dict):
        return {"<not an object>": [str(cond)]}
    return {op: {k: _strs(v) for k, v in (keys or {}).items()} if isinstance(keys, dict) else {"<bad>": _strs(keys)}
            for op, keys in cond.items()}


def expected_ota_statements(campaigns_arn: str, status_arn: str) -> dict[str, dict]:
    """The refresher role's three OTA read statements as ``ui_stack.py`` builds them (T5.1): one action, one exact
    table or index ARN, and the provider's projection (``Attributes`` only these, ``Attributes`` present, ``Select``
    ``SPECIFIC_ATTRIBUTES`` if sent)."""
    from providers import ota as ota_provider  # _PKG is on sys.path (module top)

    def projected(attrs) -> dict:
        return {"ForAllValues:StringEquals": {"dynamodb:Attributes": sorted(attrs)},
                "Null": {"dynamodb:Attributes": ["false"]},
                "StringEqualsIfExists": {"dynamodb:Select": ["SPECIFIC_ATTRIBUTES"]}}

    return {
        "CommandCenterOtaCampaignIndex": {
            "Effect": "Allow", "Action": ["dynamodb:Query"],
            "Resource": [f"{campaigns_arn}/index/{ota_provider.CAMPAIGN_STATUS_INDEX}"],
            "Condition": projected(ota_provider.CAMPAIGN_INDEX_ATTRIBUTES)},
        "CommandCenterOtaCampaignRows": {
            "Effect": "Allow", "Action": ["dynamodb:BatchGetItem"], "Resource": [campaigns_arn],
            "Condition": projected(ota_provider.CAMPAIGN_ROW_ATTRIBUTES)},
        "CommandCenterOtaVehicleStatus": {
            "Effect": "Allow", "Action": ["dynamodb:Query"],
            "Resource": [f"{status_arn}/index/{ota_provider.VEHICLE_STATUS_INDEX}"],
            "Condition": projected(ota_provider.STATUS_ROW_ATTRIBUTES)},
    }


def compare_ota_policy(inline: dict[str, Any], attached: list[str], campaigns_arn: str, status_arn: str,
                       sub_arns: tuple[str, ...] = ()) -> dict:
    """Security t51 c3 S2: compare the deployed refresher role's policy with the expected OTA shape.

    *inline* maps each inline policy name to its document (``iam:GetRolePolicy``); *attached* lists the managed policy
    ARNs (``iam:ListAttachedRolePolicies``); *sub_arns* are the tables' real index and stream ARNs (``DescribeTable``),
    so a pattern with a wildcard before the table name that names a real index or stream is caught too. PASS needs all
    of:

    * each of ``OTA_POLICY_SIDS`` appears exactly once, and equals ``expected_ota_statements`` key for key: no extra
      action, resource, condition operator, condition key or attribute, and none missing;
    * no other Allow statement reaches an OTA table: none whose ``Resource`` is either table's ARN or anything under it
      (an exact index or stream ARN included), or a wildcard pattern matching the table, an index or a stream, and
      none using ``NotResource`` or ``NotAction``;
    * the only managed policy is ``AWSLambdaBasicExecutionRole`` (a hand-attached policy could grant the tables).

    The result names Sids, fields and policy names only, never an ARN (the record line refuses ARNs).

    IAM policy variables in ``Resource`` are matched as ``*``, and an unparsable one counts as reaching. Not covered:
    DynamoDB resource-based policies on the OTA tables (Deny-only on staging, security p255 c3). Any future Allow statement with ``Resource: "*"`` on this role FAILs the check, whatever
    its action: fail closed, update the check with the grant."""
    import fnmatch
    expected = expected_ota_statements(campaigns_arn, status_arn)
    found: dict[str, list[dict]] = {sid: [] for sid in expected}
    others: list[str] = []
    tables = (campaigns_arn, status_arn)
    probes = [p for t in tables for p in (t, f"{t}/index/x", f"{t}/stream/x", f"{t}/backup/x", f"{t}/export/x")]
    probes += [a for a in sub_arns if isinstance(a, str) and a]

    def reaches(pattern: str) -> bool:
        # An IAM policy variable (``${aws:PrincipalAccount}``) matches whatever it resolves to: treat it as ``*``
        # (over-matches, fails closed). ``${*}``, ``${?}``, ``${$}`` are escapes for literal characters (security p255
        # c3 S1).
        # Quote-aware, so a '}' inside a default value (``${aws:x, '}'}``) stays inside the variable (c4 S1).
        pattern = re.sub(r"\$\{(?![*?$]\})(?:[^}']|'[^']*')*\}", "*", pattern)
        pattern = pattern.replace("${*}", "[*]").replace("${?}", "[?]").replace("${$}", "$")
        if "${" in pattern:  # anything still unparsed counts as reaching (fail closed)
            return True
        # A pattern that matches a probe (wildcards anywhere, real index and stream ARNs included), or names a table or
        # anything under it literally (security p255 c1 W1, c2 W1).
        return (any(fnmatch.fnmatchcase(p, pattern) for p in probes)
                or any(pattern == t or pattern.startswith(f"{t}/") for t in tables))
    for name, doc in sorted(inline.items()):
        stmts = (doc or {}).get("Statement") if isinstance(doc, dict) else None
        stmts = stmts if isinstance(stmts, list) else [stmts] if isinstance(stmts, dict) else []
        for i, st in enumerate(stmts):
            if not isinstance(st, dict):
                others.append(f"{name}#{i}:not-an-object")
                continue
            sid = st.get("Sid")
            if sid in found:
                found[sid].append(st)
                continue
            if st.get("Effect") != "Allow":
                continue
            label = f"{name}#{i}:{sid or '-'}"
            if "NotResource" in st or "NotAction" in st:
                others.append(f"{label}:not-resource-or-not-action")
            elif any(reaches(pat) for pat in _strs(st.get("Resource"))):
                others.append(f"{label}:reaches-an-ota-table")
    mismatches: dict[str, list[str]] = {}
    for sid, want in expected.items():
        got = found[sid]
        if len(got) != 1:
            mismatches[sid] = [f"count={len(got)}"]
            continue
        st, bad = got[0], []
        if set(st) - {"Sid", "Effect", "Action", "Resource", "Condition"}:
            bad.append("extra-fields:" + ",".join(sorted(set(st) - {"Sid", "Effect", "Action", "Resource",
                                                                      "Condition"})))
        if st.get("Effect") != want["Effect"]:
            bad.append("Effect")
        if _strs(st.get("Action")) != want["Action"]:
            bad.append("Action")
        if _strs(st.get("Resource")) != want["Resource"]:
            bad.append("Resource")
        got_cond, want_cond = _norm_condition(st.get("Condition")), want["Condition"]
        for op in sorted(set(got_cond) | set(want_cond)):
            if got_cond.get(op) != want_cond.get(op):
                bad.append(f"Condition.{op}")
        if bad:
            mismatches[sid] = bad
    unexpected_managed = sorted(a.rsplit("/", 1)[-1] for a in attached if a != LAMBDA_BASIC_POLICY)
    ok = not mismatches and not others and not unexpected_managed
    return result(PASS if ok else FAIL, inline_policies=sorted(inline), sids_checked=list(OTA_POLICY_SIDS),
                  mismatches=mismatches, other_statements_on_ota_tables=others,
                  unexpected_managed_policies=unexpected_managed)


def check_iam_ota_policy(boto: Any, role_arn: str, env: dict) -> dict:
    """Read the refresher role's policies (``iam:ListRolePolicies``, ``iam:GetRolePolicy``,
    ``iam:ListAttachedRolePolicies``) and run ``compare_ota_policy``. Read-only."""
    import urllib.parse as _up
    iam = boto.client("iam")
    ddb = boto.client("dynamodb", region_name=REGION)
    described = [ddb.describe_table(TableName=env.get(k) or "")["Table"]
                 for k in ("OTA_CAMPAIGNS_TABLE", "OTA_VEHICLE_STATUS_TABLE")]
    campaigns_arn, status_arn = (t["TableArn"] for t in described)
    sub_arns = tuple(a for t in described for a in (
        [i.get("IndexArn") for i in t.get("GlobalSecondaryIndexes") or []]
        + [i.get("IndexArn") for i in t.get("LocalSecondaryIndexes") or []] + [t.get("LatestStreamArn")]) if a)
    role_name = role_arn.rsplit("/", 1)[-1]
    inline: dict[str, Any] = {}
    for page in iam.get_paginator("list_role_policies").paginate(RoleName=role_name):
        for name in page.get("PolicyNames", []):
            doc = iam.get_role_policy(RoleName=role_name, PolicyName=name)["PolicyDocument"]
            inline[name] = json.loads(_up.unquote(doc)) if isinstance(doc, str) else doc
    attached = [p["PolicyArn"] for page in iam.get_paginator("list_attached_role_policies").paginate(
        RoleName=role_name) for p in page.get("AttachedPolicies", [])]
    return compare_ota_policy(inline, attached, campaigns_arn, status_arn, sub_arns)


def check_episodes_maker(api: Api) -> dict:
    s, _, _ = api.cs_get(MAKER_USER, "/api/v1/critical-events/episodes?window=24h&status=all")
    import _auth
    groups = sorted(_auth.parse_groups(api.claims(MAKER_USER)))
    return result(PASS if s == 200 else FAIL, user=MAKER_USER, groups=groups, http_status=s)


# ── run ──────────────────────────────────────────────────────────────────────

def find_function(boto: Any, prefix: str) -> dict:
    lam = boto.client("lambda", region_name=REGION)
    for page in lam.get_paginator("list_functions").paginate():
        for fn in page["Functions"]:
            if fn["FunctionName"].startswith(prefix):
                return fn
    raise RuntimeError(f"no Lambda named {prefix}*")


def git_head() -> str | None:
    try:
        return subprocess.run(["git", "-C", _REPO, "rev-parse", "--short=9", "HEAD"], capture_output=True,
                              text=True, check=True).stdout.strip()
    except Exception:  # noqa: BLE001
        return None


def script_hash() -> str:
    import hashlib
    with open(os.path.abspath(__file__), "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()[:12]


def redact(text: str) -> str:
    """An error text without ARNs or account ids (a boto AccessDenied names the caller), so a failed check still
    writes its record (security p255 c1 S3)."""
    text = re.sub(r"arn:aws[\w-]*:[^\s'\",)]*", "<arn>", text)
    return re.sub(r"(?<!\d)\d{12}(?!\d)", "<acct>", text)


def safe_line(record: dict) -> str:
    line = json.dumps(record, default=str, sort_keys=True)
    if re.search(r"(?<!\d)\d{12}(?!\d)", line) or "eyJ" in line or "arn:aws" in line:
        raise RuntimeError("record line carries an account id, token or ARN; not written")
    return line


def run(stage: str) -> int:
    import boto3
    import thresholds
    # The copied readers warn per malformed vehicle row; the counts are what this check reports.
    logging.disable(logging.WARNING)
    doc = thresholds.load()
    boto = boto3.session.Session(region_name=REGION)
    cfg = runtime_config(boto, stage)
    api = Api(cfg, boto)
    api_fn = find_function(boto, f"cms-{stage}-ui-CommandCenterApiFunction")
    refresh_fn = find_function(boto, f"cms-{stage}-ui-CommandCenterRefreshFunction")
    env = boto.client("lambda", region_name=REGION).get_function_configuration(
        FunctionName=refresh_fn["FunctionName"])["Environment"]["Variables"]

    started = utcnow()
    checks: dict[str, dict] = {}

    def guarded(name: str, fn, *a) -> None:
        try:
            out = fn(*a)
        except Exception as exc:  # noqa: BLE001 - a check error is a FAIL, recorded by class name
            out = result(FAIL, error=type(exc).__name__, detail=redact(str(exc))[:160])
        names = name.split("|")
        outs = list(out) if isinstance(out, tuple) else [out] * len(names)
        for n, o in zip(names, outs):
            checks[n] = o
        print(f"{name:28s} {json.dumps(out if len(names) == 1 else outs, default=str)}",
              flush=True)

    first = command_center(api, MAKER_USER)
    # Parity runs right after a fresh generation so the snapshot-to-route gap is seconds.
    body = wait_for_new_generation(api, first.get("generation_id"))
    now = utcnow()
    guarded("tiles", check_tiles, body)
    guarded("freshness", check_freshness, body, doc, now)
    guarded("parity_connectivity", check_connectivity, api, body, boto, env)
    guarded("parity_data_collection|data_collection_campaign_count", check_data_collection, api, body)
    guarded("parity_quality", check_quality, api, body, doc)
    guarded("parity_safety", check_safety, api, body, boto, env)
    guarded("parity_recall", check_recall, body, boto, env)
    guarded("parity_warranty", check_warranty, body, boto, env)
    guarded("parity_ota", check_ota, api, body, boto, env)
    guarded("not_in_role", check_not_in_role, api)
    guarded("latency_client|latency_lambda", check_latency, api, boto, api_fn["FunctionName"])
    guarded("sec_refresher_logs", check_refresher_logs, boto, refresh_fn["FunctionName"])
    guarded("sec_iam_other_key_denied|sec_iam_cc_key_allowed", check_iam, boto, api_fn["Role"],
            env["DASHBOARD_METRICS_CACHE_TABLE"])
    guarded("sec_episodes_maker_200", check_episodes_maker, api)
    guarded("sec_iam_ota_projection_allowed|sec_iam_ota_other_attribute_denied", check_iam_ota, boto,
            refresh_fn["Role"], env)
    guarded("sec_iam_ota_policy_shape", check_iam_ota_policy, boto, refresh_fn["Role"], env)

    statuses = [c["status"] for c in checks.values()]
    verdict = FAIL if FAIL in statuses else ("INCOMPLETE" if SKIPPED in statuses else PASS)
    record = {
        "run_at": contract_iso(started), "finished_at": contract_iso(utcnow()), "stage": stage,
        "git_head": git_head(), "script_sha256_12": script_hash(), "generation_id": body.get("generation_id"), "snapshot_at": body.get("snapshot_at"),
        "mutation": ({"route": api.override[0], "file": os.path.basename(api.override[1])}
                     if api.override else None),
        "verdict": verdict, "checks": checks,
    }
    os.makedirs(os.path.dirname(RECORD), exist_ok=True)
    with open(RECORD, "a", encoding="utf-8") as fh:
        fh.write(safe_line(record) + "\n")
    print(f"verdict: {verdict} ({statuses.count(PASS)} pass, {statuses.count(FAIL)} fail, "
          f"{statuses.count(SKIPPED)} skipped); recorded to {os.path.relpath(RECORD, _REPO)}")
    return 1 if verdict == FAIL else (3 if verdict == "INCOMPLETE" else 0)


def contract_iso(dt: datetime.datetime) -> str:
    import contract
    return contract.iso(dt)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--stage", required=True, choices=["staging"])
    args = ap.parse_args()
    if os.environ.get("LIVE_TESTS") != "1":
        print("SKIPPED: live check runs only with LIVE_TESTS=1")
        return 0
    return run(args.stage)


if __name__ == "__main__":
    sys.exit(main())
