"""Fleet Intelligence Action Queue: CMS reads and writes over AVX.

AVX spec `2026-10-02-fi-action-queue-stage-a`, Group 5. The contract CMS codes
against is AVX `docs/fi-action-queue-contract.md` (v2.5); section numbers below
refer to it.

Routes (all behind CMS's Cognito authorizer, via the root `/{proxy+}`):

  GET    /api/v1/fleet-intelligence/actions
             ?fleetId=&feature=&status=&location=&view=
             &limit=&cursor=&vin=    (view=page only)
         The queue, its summary, the activity feed and each agent's last run,
         read directly from AVX's tables (spec D7). `view` (full, summary,
         activity, top, page) chooses which lists the answer carries; the counts
         are complete in every view (issue 2026-10-24-fi-queue-incomplete-carshare,
         overview follow-up). `view=page` returns a paginated view with `limit`
         items per page, navigated by `cursor`; `vin` filters to items whose vin
         contains the query (case-insensitive); `status` mirrors the panel's
         Status select buckets (all/pending/executed/rejected).
  POST   /api/v1/fleet-intelligence/actions/{findingId}/approve
  POST   /api/v1/fleet-intelligence/actions/{findingId}/decline
         CMS checks the caller's fleet (check 1), then forwards the caller's own
         ID token to AVX, which checks again and records the approver (spec D6).
  GET    /api/v1/fleet-intelligence/approval-rules?fleetId=
         A fleet's auto-approval rules, read directly (spec D7).
  PUT    /api/v1/fleet-intelligence/approval-rules/{fleetId}/{ruleId}
  DELETE /api/v1/fleet-intelligence/approval-rules/{fleetId}/{ruleId}
         Forwarded to AVX with the caller's token, after CMS's fleet check.

Two properties this module exists to keep:

* **CMS's fleet scope is the only gate on the reads** (spec D7). `read_scope()`
  decides which fleets' partitions are queried, and every row is re-checked
  against the partition it came from. A scoped caller never causes a query on a
  fleet they do not hold.
* **Nothing reaches the browser that the contract's § 7 allowlist does not
  name.** Every response body is built field by field (`_public_*`), never by
  copying a stored item. `decided_by.id`, `created_by`, audit `note` and `by`,
  the rest of `scope`, and every storage-only attribute stay server-side. A
  VIN-scoped Finding's `scope.vin` is returned as `vin` (Agent 2's evidence entries
  carry none, so the operator could not otherwise tell which vehicle an item is
  about), and `agent_version` as `agentVersion`; § 7 lists both since 2026-10-04.

An empty queue is never presented as "nothing to do" (PRD Must Have 6):
`queueState` says whether the queue is `data`, `empty` (the agents ran and
produced nothing that matches), `agent_never_ran`, `no_fleets` or
`unavailable` (with a `reason`).

A queue is read in full or not shown (issue 2026-10-24-fi-queue-incomplete-carshare):
the reads page to the end inside one time budget, and an answer that would not fit in
one Lambda response is withheld; either case is `unavailable` / `queue_incomplete`.
"""

from __future__ import annotations

import base64
import concurrent.futures
import json
import os
import re
import time
import unicodedata
import hashlib
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Callable, Iterable, Optional



def _ground_book() -> Any:
    """`fi_ground_book` (pairing rule, spec 2026-11-02-fi-ground-book-return D1), imported at call
    time: the vehicle snapshot Lambda bundles this file alone (vehicle_snapshot_stack.py, pinned by
    test_bundle_has_exactly_four_source_files), so a top-level import would stop it loading."""
    import fi_ground_book  # noqa: PLC0415

    return fi_ground_book

ACTIONS_PATH = "/api/v1/fleet-intelligence/actions"
RULES_PATH = "/api/v1/fleet-intelligence/approval-rules"
PATH_PREFIXES = (ACTIONS_PATH, RULES_PATH)

# ── Storage contract (§ 7). Pinned against AVX's vsa-tier2-stack.ts by
# test_fi_action_queue_storage_pin.py, and against the real tables by the live
# test. Nothing in AVX reads the actions `by_fleet` index, so this is its only
# reader-side pin (Group 3 review Cycle 10 S5).
FINDINGS_BY_FLEET_INDEX = "by_fleet"
FINDINGS_BY_FLEET_PK = "fleet_id"
ACTIONS_BY_FLEET_INDEX = "by_fleet"
ACTIONS_BY_FLEET_PK = "fleet_id"
ACTIONS_BY_FLEET_SK = "updated_at"
RUNS_PK = "agent_component"
RUNS_SK = "started_at"
RULES_PK = "fleet_id"
RULES_SK = "rule_id"

# A queue read pages until DynamoDB has nothing more, inside one time budget for all of
# the request's AVX reads (issue 2026-10-24-fi-queue-incomplete-carshare). A page that
# returns 1 MB takes ~0.73 s inside the 1,024 MB Lambda (measured 2026-10-24), so 18 s plus
# one page in flight, a cold start, the run-record reads and building the answer stay
# inside API Gateway's 29 s. MAX_PAGES is only a backstop against a store that never stops
# answering LastEvaluatedKey. Spent budget or backstop: `queue_incomplete`, never a cut list.
# The Cognito phase (G7) adds COGNITO_DEADLINE_S (2 s) + at most one call in flight
# (index._COGNITO_CONFIG: connect_timeout=1 + read_timeout=1 → ~2 s).
# Full accounting: 18 s DynamoDB + 2 s deadline + ~2 s one call + cold start + build < 29 s.
READ_BUDGET_SECONDS = 18.0
MAX_PAGES = 200
# Parallel fleet reads: cap the pool so a large fleet list does not spawn hundreds of
# threads; each worker uses its own Table resource (boto3 resources are not thread-safe).
_PARALLEL_POOL_SIZE = 8
# Lambda's synchronous response limit (6 MB) counts the whole proxy response, in which the
# body is a JSON-escaped string. An answer over MAX_RESPONSE_BYTES that way is withheld as
# `queue_incomplete`: an over-limit answer would reach the browser as API Gateway's 502.
# The upper side is pinned by unit tests; the lower side only by the live test
# (test_fi_action_queue_carshare_live.py, which prints each answer's payload). The largest
# screen answer on 2026-10-24 was a 4.45 MB payload (admin all-fleets Service panel), from the
# snapshot analysis in the issue report, not yet from a deployed run.
LAMBDA_RESPONSE_LIMIT_BYTES = 6_291_556
MAX_RESPONSE_BYTES = 5_500_000
MAX_EVIDENCE = 10
MAX_ACTIVITY = 100
# What a queue answer carries (the overview follow-up of issue
# 2026-10-24-fi-queue-incomplete-carshare): `full` is every matching item and the
# activity feed; `summary` neither; `activity` the feed only; `top` the TOP_ITEMS
# highest-priority items awaiting a decision. The summary and totals cover every
# matching item in every view, so a screen that needs counts never needs the list.
VIEWS = ("full", "summary", "activity", "top", "page")

# ── view=page constants ────────────────────────────────────────────────────
PAGE_STATUS_BUCKETS = ("all", "pending", "executed", "rejected")
PAGE_DEFAULT_LIMIT = 100
PAGE_MAX_LIMIT = 200
_PAGE_EXECUTED_STATUSES = frozenset({"approved", "overridden", "auto_approved", "executed"})
_PAGE_REJECTED_STATUSES = frozenset({"rejected", "refused", "cancelled", "expired"})
TOP_ITEMS = 25
# The overview's priority for an AVX severity (fiApiSources.ts `severityToPriority`):
# anything not listed, or no severity, is "low".
PRIORITIES = ("critical", "high", "medium", "low")
_PRIORITY_OF_SEVERITY = {"p0": "critical", "attention": "high", "soon": "medium"}
MAX_FLEETS = 200
STALLED_AFTER = timedelta(minutes=15)
# Under API Gateway's 29 s integration limit, with room for the cold start and
# the Finding read that come before the AVX call.
AVX_TIMEOUT_SECONDS = 22
# Ground-and-book (spec 2026-11-02-fi-ground-book-return D3) makes a second AVX call after
# the grounding's: it gets only the time left before this mark, so the whole request still
# answers inside API Gateway's 29 s even when the grounding call used its full 22 s.
BOOKING_DEADLINE_S = 26.0
_clock = time.monotonic
MAX_AVX_RESPONSE_BYTES = 1_000_000
MAX_DECLINE_REASON = 500
MAX_PARAMETERS_BYTES = 10_000

# ── view=activity constants (spec D1, D2) ────────────────────────────────────
# D1: projection for the findings read in view=activity.  Aliases #pa0 … #pa10
# avoid any clash with key (#pk) or filter (#fq*) placeholders.
# `location` and `severity` are reserved words in DynamoDB, so all 11 must be
# aliased.  The set is checked by a set-equality test in test_fi_activity_page.py.
_ACTIVITY_PROJ_ATTRS = (
    "finding_id", "headline", "computed_at", "agent_id", "agent_version",
    "finding_kind", "fleet_id", "recommended_action", "expires_at", "location",
    "severity",
)
_ACTIVITY_PROJECTION: tuple = (
    ", ".join(f"#pa{i}" for i in range(len(_ACTIVITY_PROJ_ATTRS))),
    {f"#pa{i}": attr for i, attr in enumerate(_ACTIVITY_PROJ_ATTRS)},
)  # (ProjectionExpression, ExpressionAttributeNames)

ACTIVITY_EVENT_TYPES = ("recommended", "decided", "status")
_ACTIVITY_TYPE_ORDER = {t: i for i, t in enumerate(ACTIVITY_EVENT_TYPES)}
ACTIVITY_DEFAULT_LIMIT = 100     # MAX_ACTIVITY: same default as today's answer
ACTIVITY_MAX_LIMIT = 200

# Identifiers that go into a DynamoDB key or an AVX URL path segment.
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_ERROR_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})$")
# Cognito `sub` is always a RFC-4122 UUID; only a validated UUID goes into the
# ListUsers filter string (Group 7, mutation M-d).
_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)

READ_GROUPS = frozenset({"platform-admin", "fleet-operator", "fleet-viewer", "fleet-guest"})
WRITE_GROUPS = frozenset({"platform-admin", "fleet-operator"})

# ── G7: Decider name resolution ─────────────────────────────────────────────
# Distinct subs per read request; per-container cache (sub → name).
MAX_DECIDER_SUBS = 20
_NAME_CACHE_MAX = 500          # entries
_NAME_CACHE_TTL_S = 300.0      # seconds
# Exceptions are cached for a much shorter window (S2 fix): a throttling burst
# should not blank names for the full 5-minute TTL.
_NAME_CACHE_EXCEPTION_TTL_S = 30.0
# Per-request deadline for name lookups (FG7.2 / FG7.9): no new lookup starts
# after clock() + COGNITO_DEADLINE_S.  A call already in flight can extend by
# up to one call's worst-case duration (index._COGNITO_CONFIG: connect_timeout=1
# + read_timeout=1, total_max_attempts=1 → at most ~2 s extra beyond the
# deadline).  DynamoDB reads consume up to READ_BUDGET_SECONDS; the Cognito
# phase adds at most COGNITO_DEADLINE_S + one call's latency on top of that.
# READ_BUDGET_SECONDS accounting: 18 s DynamoDB + 2 s deadline + ~2 s one
# call in flight + cold start + answer build < API Gateway's 29 s.
COGNITO_DEADLINE_S = 2.0
_NAME_CACHE: dict = {}         # sub → (Optional[str], expiry_float)


def _display_name_from_attrs(attrs: dict) -> Optional[str]:
    """Derive display name from Cognito user attributes.

    Priority: ``name`` > ``given_name`` + ``family_name`` > None.
    Email, ``username``, and ``sub`` are never returned (spec G7).
    """
    name = (attrs.get("name") or "").strip()
    if name:
        return name
    given = (attrs.get("given_name") or "").strip()
    family = (attrs.get("family_name") or "").strip()
    full = f"{given} {family}".strip()
    return full if full else None


def _resolve_decider_names(
    subs: Iterable[str], cognito: Any, user_pool_id: str,
    deadline: Optional[float] = None,
    clock: Callable[[], float] = time.monotonic,
) -> dict:
    """Return sub → display_name for each valid UUID sub in *subs*.

    Uses a per-container in-memory cache (bounded size, short TTL).  A lookup
    failure or a sub with no Cognito user gives ``None``; the request still
    answers 200.  Names are looked up only after scoping (spec G7 disclosure
    property): callers must pass only the subs that appear on already-scoped
    items.

    ``deadline`` is a value from *clock*; if set, the function stops looking up
    further names once ``clock() >= deadline``, leaving the remaining subs
    absent from the result (the caller treats a missing key the same as
    ``None``).  This bounds the total time this function can add to a request
    (FG7.2 / FG7.8 / W2).  Pass the same *clock* used to compute the deadline
    so the comparison uses the same time source (FG7.8).
    """
    if not cognito or not user_pool_id:
        return {}
    now = clock()
    result: dict = {}
    to_fetch: list = []
    for sub in subs:
        # FG7.6/S4: fullmatch rejects a trailing newline that match + $ accepts.
        if not sub or not isinstance(sub, str) or not _UUID_RE.fullmatch(sub):
            continue                 # M-d: non-UUID subs are skipped
        cached_val, expiry = _NAME_CACHE.get(sub, (None, 0.0))
        if expiry > now:
            result[sub] = cached_val
        else:
            to_fetch.append(sub)

    for sub in to_fetch[:MAX_DECIDER_SUBS]:
        # FG7.2/W2: stop if the per-request deadline has passed.
        if deadline is not None and clock() >= deadline:
            break
        try:
            resp = cognito.list_users(
                UserPoolId=user_pool_id,
                Filter=f'sub = "{sub}"',
                Limit=1,
            )
            users = resp.get("Users") or []
            if users:
                attrs = {a["Name"]: a["Value"] for a in (users[0].get("Attributes") or [])}
                name: Optional[str] = _display_name_from_attrs(attrs)
            else:
                name = None
            cache_ttl = _NAME_CACHE_TTL_S
        except Exception as exc:
            print(f"fi_action_queue: Cognito ListUsers failed ({type(exc).__name__})")
            name = None
            # FG7.6/S2: cache exceptions briefly; a throttling burst should not
            # blank names for the full 5-minute window.
            cache_ttl = _NAME_CACHE_EXCEPTION_TTL_S
        result[sub] = name
        # FG7.6/S3: purge stale entries first; pop key before re-inserting so an
        # expiring entry is refreshed at the tail, not kept at its original slot.
        cache_now = clock()
        if len(_NAME_CACHE) >= _NAME_CACHE_MAX:
            # Remove all expired entries first.
            expired_keys = [k for k, (_, exp) in _NAME_CACHE.items() if exp <= cache_now]
            for k in expired_keys:
                del _NAME_CACHE[k]
            # If still full, evict the oldest entry.
            if len(_NAME_CACHE) >= _NAME_CACHE_MAX:
                try:
                    del _NAME_CACHE[next(iter(_NAME_CACHE))]
                except StopIteration:
                    pass
        # Pop before re-inserting so the key moves to the insertion-order tail
        # (refreshed entries are treated as new, not left in their original slot).
        _NAME_CACHE.pop(sub, None)
        _NAME_CACHE[sub] = (name, cache_now + cache_ttl)

    return result


# ── § 3 queue statuses and their fixed sentences ────────────────────────────
NO_REASON = "AVX did not record a reason."
UNRECOGNISED_REASON = "AVX recorded a reason this screen cannot show."
STALLED_REASON = ("AVX recorded this approval, but the system it was sent to never "
                  "reported back.")
QUEUE_STATUSES = ("pending", "expired", "rejected", "blocked", "refused", "failed",
                  "executed", "stalled", "approved", "overridden", "auto_approved",
                  "cancelled", "unknown")
_DECISIONS = ("approved", "overridden", "auto_approved", "declined")
# Booking is "booked" when AVX returns 2xx with any of these statuses (pinned D3).
# The grounding answer statuses that mean the car was grounded (AVX action.schema.json); only
# then does ground-and-book book (spec D3 step 2, amended 2026-11-03).
GROUNDING_MADE_STATUSES = frozenset({"in_progress", "executed", "completed"})
_BOOKED_STATUSES = frozenset({"in_progress", "executed", "completed"})

# § 10a's vocabulary, copied from AVX `action.schema.json`'s `failure_reason`
# pattern (pinned by test_fi_action_queue_storage_pin.py). A stored reason that
# does not match is never rendered: the schema is the only thing that stops a
# writer putting an exception message, a hostname or a driver's text there.
_TARGETS_CAP = r"(?:DMS|CMS|ADP|The retail system|The vehicle|The owner's app)"
_TARGETS_LOW = r"(?:DMS|CMS|ADP|the retail system|the vehicle|the owner's app)"
_ATTEMPTS = r"(?:1 attempt|(?:[2-9]|[1-9][0-9]+) attempts)"
FAILURE_REASON_RE = re.compile(
    r"^(?:Blocked: exempting a safety recall needs a fleet operator\."
    r"|Blocked: grounding a vehicle needs a fleet operator\."
    r"|Blocked: sending a warranty claim needs a fleet operator\."
    r"|Blocked: completing a recall needs a (?:fleet operator|service record)\."
    r"|Blocked: the service record could not be (?:checked|found)\."
    r"|Blocked: the service record is for a different vehicle\."
    r"|Blocked: the service record is not complete \(status "
    r"(?:Draft|InProgress|AwaitingParts|Ready|Delivered|Closed|Invoiced|unknown)\)\."
    r"|Blocked: engineering decisions need a product engineer\."
    r"|AVX could not complete this action\."
    r"|CMS cannot carry out this action yet\."
    r"|" + _TARGETS_CAP + r" refused the request(?: \(HTTP [1-5][0-9]{2}\))?\."
    r"|" + _TARGETS_CAP + r" was unavailable \(HTTP [1-5][0-9]{2}\) after " + _ATTEMPTS + r"\."
    r"|" + _TARGETS_CAP + r" did not respond after " + _ATTEMPTS + r"\."
    r"|AVX ran out of time before it could contact " + _TARGETS_LOW + r"\."
    r"|" + _TARGETS_CAP + r" did not accept the request \(HTTP [1-5][0-9]{2}\)\."
    r"|AVX could not complete the request to " + _TARGETS_LOW + r"\.)$"
)
_GUARDRAILS = ("G1", "G2", "G3", "G4")

# The target's own refusal sentence (AVX contract § 10b, v2.8): CMS's own "Vehicle <vin>
# is grounded and can't be moved." rather than AVX's "CMS refused the request (HTTP 409).",
# or DMS's warranty verdict. AVX writes it only after cleaning it; CMS shows it only when
# the stored text is exactly what that cleaning produces (same rules as AVX
# `agents/executors/target_reason.py`, pinned by test_fi_action_queue_storage_pin.py), so a
# writer that bypassed AVX's builder can't put markup, controls or bidi text on the screen.
TARGET_REASON_MAX = 200
TARGET_REASON_MAX_INPUT = 4096  # AVX MAX_BODY_BYTES: longer input is dropped before cleaning
_TARGET_REASON_DROPPED = frozenset({"Cc", "Cf", "Cs", "Co", "Cn"})
_TARGET_REASON_MARKUP = frozenset("<>")
# § 10b's target/status table (AVX target_reason.ALLOWED_STATUSES): `cms` on any 4xx AVX
# calls a refusal (None), `dms` on a 422 only. Any other target shows no target text.
TARGET_REASON_STATUSES = {"cms": None, "dms": frozenset({422})}
# The 4xx AVX never calls a refusal (base.CLIENT_ERROR_4XX | base._NON_REFUSAL_4XX).
TARGET_REASON_NOT_REFUSALS = frozenset({401, 403, 404, 405, 415, 408, 425, 429})
_FAILURE_KINDS = ("target_refused", "executor_exhausted_retries", "executor_terminal_error")

# ── Features and agents (§ 8, spec D10) ─────────────────────────────────────
FEATURES = ("cost", "recall", "warranty", "rebalancing", "health", "fleet-health")

# agent_id -> (label, ((component, cadence), ...)). Cadence decides staleness:
# "daily" after 27 h and "frequent" after 2 h, the same windows as AVX's
# run-staleness alarms (vsa-tier2-stack.ts `runStalenessWindows`); "event" never
# goes stale, because the evaluator writes a record only when an FI Finding
# arrives (§ 8). Run records are keyed <agent_id>#<component> (RUNS_PK) and
# queried by agent_runs(); each FI agent's components are added here when its
# stage's CMS group ships (spec 2026-10-27-fi-sweep-sm T1.1 added stages B, C and E).
AGENTS: dict[str, tuple[str, tuple[tuple[str, str], ...]]] = {
    "agent-2-vehicle-health": ("Vehicle health agent", (
        ("battery", "daily"), ("tires", "daily"), ("brakes", "daily"),
        ("diagnostics", "frequent"),
    )),
    "agent-fi-cost": ("Cost agent", (("cost", "daily"),)),
    "agent-fi-recall-warranty": ("Recall and warranty agent", (
        ("recall", "daily"), ("warranty", "daily"),
    )),
    "agent-fi-rebalancing": ("Rebalancing agent", (("rebalance", "daily"),)),
    # Stage D (spec 2026-10-05-fi-fleet-health-stage-d D8, D17): component `service`,
    # daily at 05:40 UTC. Its schedule stays disabled until the stage's fleet-track deploy,
    # so until then the screen says it has not run yet.
    "agent-fi-fleet-health": ("Fleet health agent", (("service", "daily"),)),
    "agent-fi-evaluator": ("Auto-approval evaluator", (("evaluator", "event"),)),
}
_STALE_AFTER = {"daily": timedelta(hours=27), "frequent": timedelta(hours=2)}
FEATURE_AGENTS = {
    "cost": ("agent-fi-cost",),
    "recall": ("agent-fi-recall-warranty",),
    "warranty": ("agent-fi-recall-warranty",),
    "rebalancing": ("agent-fi-rebalancing",),
    "health": ("agent-2-vehicle-health",),
    "fleet-health": ("agent-fi-fleet-health",),
}

# ── Rule kinds (contract § 6, AVX `agents/executors/policy.py`). Pinned against
# policy.py by test_fi_action_queue_storage_pin.py. The rules screen shows the
# second list as "never auto-approved"; the four guarded kinds carry their
# guardrail.
AUTO_APPROVABLE_KINDS = ("acknowledge_only", "book_fleet_service")
NEVER_AUTO_APPROVED = (
    ("exempt_recall", "G1", "A safety recall is never auto-exempted."),
    ("ground_vehicle", "G2", "Grounding a vehicle needs a fleet operator."),
    ("submit_warranty_claim", "G3", "Sending a warranty claim needs a fleet operator."),
    ("complete_recall", "G4", "A recall is never marked complete without a service record."),
    ("book_recall_service", None, "Booking recall service needs a fleet operator."),
    # book_fleet_service moved to AUTO_APPROVABLE_KINDS (stage E G8 rebook rule,
    # spec 2026-11-02-fi-ground-book-return D7).
    ("move_vehicles", None, "Moving vehicles needs a fleet operator."),
    ("apply_cost_action", None, "Cost actions need a fleet operator."),
)
_OPERATOR_REQUIRED = {kind: reason for kind, _, reason in NEVER_AUTO_APPROVED}


# ── Caller ──────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Caller:
    """What main_api already decided about the caller.

    `unscoped` is main_api's `has_unscoped_access` (platform-admin, or
    fleet-viewer without fleet-operator). `read_only` is `is_read_only`
    (fleet-viewer or fleet-guest). `fleet_ids` is the parsed `custom:fleetIds`.
    """
    groups: frozenset
    fleet_ids: tuple
    unscoped: bool
    read_only: bool
    sub: str = ""


def _resp(status: int, body: Any = None) -> dict:
    return {"statusCode": status, "body": "" if body is None else json.dumps(body)}


def _err(status: int, code: str, **extra: Any) -> dict:
    return _resp(status, {"error": code, **extra})


def _valid_id(value: Any) -> bool:
    return isinstance(value, str) and bool(_ID_RE.match(value))


# ── The read gate (spec D7: the only gate on these reads) ───────────────────

def read_scope(caller: Caller, requested: Any,
               list_all_fleets: Callable[[], list]) -> tuple[Optional[list], Optional[dict]]:
    """The fleets this caller may read, or an error response.

    A scoped caller gets exactly the fleets in their token, or the one fleet they
    asked for if they hold it. An unscoped caller with no filter gets every CMS
    fleet; `list_all_fleets` raises _ReadFailed when that list cannot be read.
    """
    if not (caller.groups & READ_GROUPS):
        return None, _err(403, "not_a_fleet_user")
    req = requested.strip() if isinstance(requested, str) else ""
    if req and req != "all":
        if not _valid_id(req):
            return None, _err(400, "invalid_fleet_id")
        if caller.unscoped or req in caller.fleet_ids:
            return [req], None
        return None, _err(403, "fleet_not_in_scope")
    if not caller.unscoped:
        return list(dict.fromkeys(f for f in caller.fleet_ids if _valid_id(f))), None
    return list_all_fleets(), None


def _write_fleet_check(caller: Caller, fleet_id: Any, membership_required: bool = False) -> Optional[dict]:
    """CMS's check 1 before any AVX write (spec D6, contract § 11).

    `membership_required` is for rule writes: a rule is standing approval for one
    fleet, and AVX gives platform-admin no bypass of fleet membership there
    (contract § 6), so neither does CMS.
    """
    if caller.read_only or not (caller.groups & WRITE_GROUPS):
        return _err(403, "read_only")
    if not _valid_id(fleet_id):
        return _err(403, "fleet_not_in_scope")
    if fleet_id in caller.fleet_ids or (caller.unscoped and not membership_required):
        return None
    return _err(403, "fleet_not_in_scope")


# ── Table access ────────────────────────────────────────────────────────────

def table_names(environ: Any) -> Optional[dict]:
    """AVX's four tables for this stage, or None when the stage is not configured."""
    stage = (environ.get("DEPLOYMENT_STAGE") or "").strip()
    names = {}
    for key, env, suffix in (
        ("findings", "AVX_FINDINGS_TABLE_NAME", "avx-findings"),
        ("actions", "AVX_ACTIONS_TABLE_NAME", "avx-actions"),
        ("runs", "AVX_AGENT_RUNS_TABLE_NAME", "avx-agent-runs"),
        ("rules", "AVX_APPROVAL_RULES_TABLE_NAME", "avx-approval-rules"),
    ):
        override = (environ.get(env) or "").strip()
        if override:
            names[key] = override
        elif stage:
            names[key] = f"vsa-{stage}-{suffix}"
        else:
            return None
    return names


class _ReadFailed(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class _Budget:
    """The time left for one request's AVX reads. `check()` before each page."""

    def __init__(self, clock: Callable[[], float], seconds: Optional[float] = None):
        self._clock = clock
        self._deadline = clock() + (READ_BUDGET_SECONDS if seconds is None else seconds)

    def check(self) -> None:
        if self._clock() >= self._deadline:
            print("fi_action_queue: read budget spent; answer withheld")
            raise _ReadFailed("queue_incomplete")


def _query_all(table: Any, budget: _Budget, **kwargs: Any) -> list:
    items: list = []
    for _ in range(MAX_PAGES):
        budget.check()
        try:
            response = table.query(**kwargs)
        except Exception as exc:  # noqa: BLE001 - any read failure is "unavailable"
            print(f"fi_action_queue: query failed ({type(exc).__name__})")
            raise _ReadFailed("queue_unreadable") from None
        items.extend(response.get("Items") or [])
        last_key = response.get("LastEvaluatedKey")
        if not last_key:
            return items
        kwargs["ExclusiveStartKey"] = last_key
    print("fi_action_queue: page backstop reached; answer withheld")
    raise _ReadFailed("queue_incomplete")


def _fleet_findings(table: Any, fleet_id: str, budget: _Budget,
                    row_filter: Optional[tuple] = None,
                    projection: Optional[tuple] = None) -> list:
    """Query findings for one fleet.  `projection` is (ProjectionExpression, names_dict)."""
    kwargs: dict = {
        "IndexName": FINDINGS_BY_FLEET_INDEX,
        "KeyConditionExpression": "#pk = :pk",
        "ExpressionAttributeNames": {"#pk": FINDINGS_BY_FLEET_PK},
        "ExpressionAttributeValues": {":pk": fleet_id},
    }
    if row_filter is not None:
        expression, names, values = row_filter
        kwargs["FilterExpression"] = expression
        kwargs["ExpressionAttributeNames"].update(names)
        kwargs["ExpressionAttributeValues"].update(values)
    if projection is not None:
        proj_expr, proj_names = projection
        kwargs["ProjectionExpression"] = proj_expr
        kwargs["ExpressionAttributeNames"].update(proj_names)
    rows = _query_all(table, budget, **kwargs)
    # Re-checked in code: the index's partition is the query, but a row is only
    # shown if it says it belongs to the fleet it was read for.
    return [r for r in rows if isinstance(r, dict) and r.get(FINDINGS_BY_FLEET_PK) == fleet_id]


def _fleet_actions(table: Any, fleet_id: str, budget: _Budget) -> list:
    rows = _query_all(
        table, budget,
        IndexName=ACTIONS_BY_FLEET_INDEX,
        KeyConditionExpression="#pk = :pk",
        ExpressionAttributeNames={"#pk": ACTIONS_BY_FLEET_PK},
        ExpressionAttributeValues={":pk": fleet_id},
        ScanIndexForward=False,
    )
    return [r for r in rows if isinstance(r, dict) and r.get(ACTIONS_BY_FLEET_PK) == fleet_id]


def _resource_table_factory(dynamodb: Any, findings_name: str, actions_name: str) -> Callable[[], tuple]:
    """Return a callable that creates a fresh Table resource pair per call.

    Calls ``dynamodb.Table(name)`` on each invocation. ``_parallel_fleet_reads`` calls it
    once per fleet in the request thread, so each fleet's reads use their own Table
    objects; the boto3 low-level client they share is thread-safe. In tests ``dynamodb``
    is a FakeDynamo whose ``.Table()`` returns the matching FakeTable.
    """
    def make() -> tuple:
        return dynamodb.Table(findings_name), dynamodb.Table(actions_name)
    return make


def _parallel_fleet_reads(
    fleets: list,
    make_tables: Callable[[], tuple],
    budget: _Budget,
    row_filter: Optional[tuple],
    *,
    _pool_size_override: Optional[int] = None,
    _projection: Optional[tuple] = None,
) -> tuple:
    """Read findings and actions for every fleet in a bounded thread pool.

    ``make_tables()`` is called once per fleet, in the calling thread, so no two threads
    ever touch one Table resource or the service resource that makes them (boto3
    resources are not thread-safe; the low-level client underneath is). Results are
    merged in fleet-list order. The first ``_ReadFailed`` (in fleet order) cancels the
    reads not yet started and is re-raised once the running ones finish.

    ``_pool_size_override`` overrides the normal ``min(_PARALLEL_POOL_SIZE, ...)`` cap.
    Pass 1 when ``make_tables`` returns shared Table objects (the no-factory fallback)
    so reads are sequential and safe by construction.

    ``_projection`` is forwarded to ``_fleet_findings`` as the ``projection`` argument.
    """
    if _pool_size_override is not None:
        pool_size = _pool_size_override
    else:
        pool_size = min(_PARALLEL_POOL_SIZE, max(len(fleets), 1))
    work = [(fleet_id, make_tables()) for fleet_id in fleets]

    def _read_one(fleet_id: str, ft: Any, at: Any) -> tuple:
        return _fleet_findings(ft, fleet_id, budget, row_filter, _projection), _fleet_actions(at, fleet_id, budget)

    findings_all: list = []
    actions_all: list = []
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=pool_size)
    try:
        futures = [executor.submit(_read_one, fid, ft, at) for fid, (ft, at) in work]
        for fut in futures:  # submission order = fleet-list order
            fleet_findings, fleet_actions = fut.result()  # re-raises a worker's _ReadFailed
            findings_all.extend(fleet_findings)
            actions_all.extend(fleet_actions)
    finally:
        executor.shutdown(wait=True, cancel_futures=True)
    return findings_all, actions_all


def _list_all_fleets(fleets_table: Any, budget: _Budget) -> list:
    """Every CMS fleet id, for an unscoped caller with no fleet filter.

    Raises _ReadFailed when the list cannot be read in full, or holds more than
    MAX_FLEETS fleets: a cut list would present a partial queue as complete.
    """
    if fleets_table is None:
        raise _ReadFailed("queue_unreadable")
    kwargs: dict = {"ProjectionExpression": "fleetId"}
    ids: set = set()
    for _ in range(MAX_PAGES):
        budget.check()
        try:
            response = fleets_table.scan(**kwargs)
        except Exception as exc:  # noqa: BLE001
            print(f"fi_action_queue: fleets scan failed ({type(exc).__name__})")
            raise _ReadFailed("queue_unreadable") from None
        ids.update(i["fleetId"] for i in response.get("Items") or []
                   if isinstance(i, dict) and _valid_id(i.get("fleetId")))
        if len(ids) > MAX_FLEETS:
            print("fi_action_queue: more fleets than MAX_FLEETS; answer withheld")
            raise _ReadFailed("queue_incomplete")
        last_key = response.get("LastEvaluatedKey")
        if not last_key:
            return sorted(ids)
        kwargs["ExclusiveStartKey"] = last_key
    raise _ReadFailed("queue_incomplete")


# ── Small helpers ───────────────────────────────────────────────────────────

def _plain(value: Any) -> Any:
    if isinstance(value, Decimal):
        return int(value) if value % 1 == 0 else float(value)
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_plain(v) for v in value]
    return value


def _str(value: Any) -> Optional[str]:
    return value if isinstance(value, str) and value else None


def _iso(now: datetime) -> str:
    return now.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _parse_iso(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not _ISO_RE.match(value):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else None


def _expired(finding: dict, now_iso: str) -> bool:
    """AVX's `_not_expired`, inverted: expired only when `expires_at` is a non-empty string <= now."""
    expires_at = finding.get("expires_at")
    return isinstance(expires_at, str) and bool(expires_at) and expires_at <= now_iso


def decision_id(finding_id: str) -> str:
    """Contract § 4: the per-Finding decision `action_id` (pinned by literal in tests)."""
    h = hashlib.sha256(f"{finding_id}|fi-decision".encode()).hexdigest()[:32]
    return f"AVX-ACT-{h[0:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:32]}"


# (feature, finding_kind prefix, agent_id or None), first match wins. feature_of() and
# findings_filter() both read this table, so the server-side filter can't drift from it.
_FEATURE_RULES = (
    ("cost", "fleet.cost.", "agent-fi-cost"),
    ("warranty", "fleet.warranty.", None),
    ("recall", "fleet.recall.", "agent-fi-recall-warranty"),
    ("rebalancing", "fleet.rebalance.", "agent-fi-rebalancing"),
    ("fleet-health", "fleet.health.", "agent-fi-fleet-health"),
    ("health", "health.", "agent-2-vehicle-health"),
)


def feature_of(finding: dict) -> str:
    kind = finding.get("finding_kind") if isinstance(finding.get("finding_kind"), str) else ""
    agent = finding.get("agent_id") if isinstance(finding.get("agent_id"), str) else ""
    for feature, prefix, agent_id in _FEATURE_RULES:
        if kind.startswith(prefix) or (agent_id is not None and agent == agent_id):
            return feature
    return "other"


def findings_filter(features: Optional[list], now_iso: str, decisions_only: bool = False) -> tuple:
    """A DynamoDB FilterExpression keeping every findings row read_queue might show.

    It only removes rows read_queue drops anyway, so the route's own checks still decide:
    a well-formed informational Finding that has expired, and, when `features` is given, a
    well-formed row whose kind and agent match none of them (a superset of feature_of():
    any row feature_of() puts in a requested feature matches that feature's clause). With
    `decisions_only` (the `top` view) it also removes a well-formed row whose
    `recommended_action` is not a map, which read_queue skips in that view. A row
    read_queue can't render (no non-empty string finding_id or headline) is always kept, so
    it still makes every view of its fleet unavailable. DynamoDB's 1 MB page limit applies
    before the filter, so this saves the bytes each page returns, not pages.

    Returns (expression, ExpressionAttributeNames, ExpressionAttributeValues). DynamoDB
    semantics relied on (checked against staging 2026-10-24): size() and comparisons on an
    attribute of another type, or a missing one, are false, not errors.
    """
    names = {"#fqid": "finding_id", "#fqhl": "headline", "#fqra": "recommended_action",
             "#fqex": "expires_at"}
    values: dict = {":fqS": "S", ":fqM": "M", ":fq0": 0, ":fqnow": now_iso}

    def non_empty_string(name: str) -> str:
        return f"(attribute_type({name}, :fqS) AND size({name}) > :fq0)"

    unrenderable = f"(NOT {non_empty_string('#fqid')} OR NOT {non_empty_string('#fqhl')})"
    expired_informational = (f"(NOT attribute_type(#fqra, :fqM) AND {non_empty_string('#fqex')}"
                             f" AND #fqex <= :fqnow)")
    keep = f"NOT {expired_informational}"
    if decisions_only:
        keep = f"({keep}) AND attribute_type(#fqra, :fqM)"
    if features:
        # DynamoDB rejects a Query whose ExpressionAttributeNames or ExpressionAttributeValues
        # hold a placeholder the expressions don't use, so each is added only with its clause
        # (warranty's rule has no agent: `feature=warranty` alone uses no #fqagent).
        names["#fqkind"] = "finding_kind"
        clauses = []
        for i, (feature, prefix, agent_id) in enumerate(_FEATURE_RULES):
            if feature not in features:
                continue
            values[f":fqp{i}"] = prefix
            clause = f"begins_with(#fqkind, :fqp{i})"
            if agent_id is not None:
                names["#fqagent"] = "agent_id"
                values[f":fqa{i}"] = agent_id
                clause += f" OR #fqagent = :fqa{i}"
            clauses.append(clause)
        keep = f"({keep}) AND ({' OR '.join(clauses)})"
    return f"{unrenderable} OR ({keep})", names, values


def _location(value: Any) -> Optional[dict]:
    if not isinstance(value, dict):
        return None
    if _str(value.get("location_id")):
        return {"locationId": value["location_id"]}
    if _str(value.get("from_location_id")) and _str(value.get("to_location_id")):
        return {"fromLocationId": value["from_location_id"], "toLocationId": value["to_location_id"]}
    return None


def _location_ids(finding: dict) -> set:
    loc = finding.get("location") if isinstance(finding.get("location"), dict) else {}
    return {v for k, v in loc.items()
            if k in ("location_id", "from_location_id", "to_location_id") and _str(v)}


# ── Browser allowlist (§ 7) ─────────────────────────────────────────────────

def _public_recommended_action(value: Any) -> Optional[dict]:
    if not isinstance(value, dict) or not _str(value.get("action_kind")):
        return None
    params = value.get("parameters")
    return {
        "actionKind": value["action_kind"],
        "targetSystem": _str(value.get("target_system")),
        "parameters": _plain(params) if isinstance(params, dict) else {},
        "estimatedValueUsd": _plain(value["estimated_value_usd"])
        if isinstance(value.get("estimated_value_usd"), (int, float, Decimal))
        and not isinstance(value.get("estimated_value_usd"), bool) else None,
        "estimatedValueBasis": _str(value.get("estimated_value_basis")),
    }


def _public_evidence(entry: dict) -> dict:
    return {
        "kind": _str(entry.get("kind")),
        "source": _str(entry.get("source")),
        "value": _plain(entry.get("value")),
        "computedAt": _str(entry.get("computed_at")),
        "provenance": _str(entry.get("provenance")),
        "vin": _str(entry.get("vin")),
    }


def _public_audit(entry: Any, target_system: Any = None) -> Optional[dict]:
    if not isinstance(entry, dict):
        return None
    status = entry.get("error_status")
    return {
        "at": _str(entry.get("at")),
        "fromStatus": _str(entry.get("from_status")),
        "toStatus": _str(entry.get("to_status")),
        "failureKind": entry["failure_kind"] if entry.get("failure_kind") in _FAILURE_KINDS else None,
        "failureReason": _shown_reason(entry.get("failure_reason")),
        "errorStatus": _http_status(status),
        "guardrail": entry["guardrail"] if entry.get("guardrail") in _GUARDRAILS else None,
        "targetReason": _shown_target_reason(entry, target_system),
    }


def _http_status(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, Decimal) and value % 1 == 0:
        value = int(value)
    return value if isinstance(value, int) and 100 <= value <= 599 else None


def clean_target_reason(raw: Any) -> Optional[str]:
    """AVX's cleaning of a target's sentence (contract § 10b), or None when it can't pass.

    Over TARGET_REASON_MAX_INPUT characters -> None. Whitespace becomes single spaces;
    control, format, surrogate, private-use and unassigned characters are removed; ends
    are trimmed. Empty, over TARGET_REASON_MAX, or containing '<' or '>' -> None. Never
    raises.
    """
    try:
        if not isinstance(raw, str) or len(raw) > TARGET_REASON_MAX_INPUT:
            return None
        out = []
        for ch in raw:
            if ch.isspace():
                out.append(" ")
            elif unicodedata.category(ch) in _TARGET_REASON_DROPPED:
                continue
            else:
                out.append(ch)
        text = " ".join(part for part in "".join(out).split(" ") if part)
        if not text or len(text) > TARGET_REASON_MAX:
            return None
        if any(ch in _TARGET_REASON_MARKUP for ch in text):
            return None
        return text
    except Exception:  # noqa: BLE001 - an optional sentence never fails the read
        return None


def _shown_target_reason(entry: Any, target_system: Any) -> Optional[str]:
    """A stored `target_reason` the screen may show (§ 10b), or None.

    Only on a target refusal (`declined`, `target_refused`, no guardrail) from a target
    and 4xx status in TARGET_REASON_STATUSES, and only when the text is already exactly
    AVX's cleaned form.
    """
    if not isinstance(entry, dict):
        return None
    value = entry.get("target_reason")
    # A value equal to its cleaned form is at most TARGET_REASON_MAX: check that first.
    if not isinstance(value, str) or not value or len(value) > TARGET_REASON_MAX:
        return None
    if entry.get("to_status") != "declined" or entry.get("failure_kind") != "target_refused":
        return None
    if entry.get("guardrail") is not None:
        return None
    if not isinstance(target_system, str) or target_system not in TARGET_REASON_STATUSES:
        return None
    status = _http_status(entry.get("error_status"))
    if status is None or not 400 <= status <= 499:
        return None
    allowed = TARGET_REASON_STATUSES[target_system]
    if allowed is None:
        if status in TARGET_REASON_NOT_REFUSALS:
            return None
    elif status not in allowed:
        return None
    return value if clean_target_reason(value) == value else None


def _shown_reason(value: Any) -> Optional[str]:
    """A stored `failure_reason` the screen may show, or None when absent."""
    if value is None or value == "":
        return None
    if isinstance(value, str) and FAILURE_REASON_RE.match(value):
        return value
    return UNRECOGNISED_REASON


def public_action(action: dict, caller_sub: str = "") -> dict:
    """An Action as the browser may see it (§ 7). `parameters` only on decision Actions."""
    decided_by = action.get("decided_by") if isinstance(action.get("decided_by"), dict) else {}
    is_decision = action.get("decision") in _DECISIONS
    trail = action.get("audit_trail") if isinstance(action.get("audit_trail"), list) else []
    out = {
        "actionId": _str(action.get("action_id")),
        "findingId": _str(action.get("finding_id")),
        "actionKind": _str(action.get("action_kind")),
        "targetSystem": _str(action.get("target_system")),
        "status": _str(action.get("status")),
        "decision": action["decision"] if is_decision else None,
        "decidedByKind": decided_by.get("kind") if decided_by.get("kind") in ("operator", "user", "rule", "simulated_fleet_operator") else None,
        # Whether the caller made the decision. decided_by.id itself never leaves CMS.
        "decidedByYou": bool(caller_sub) and decided_by.get("id") == caller_sub,
        # Resolved display name for operator/user deciders (G7). Patched by
        # read_queue after name resolution post-scoping; None until then.
        "decidedByName": None,
        "createdAt": _str(action.get("created_at")),
        "updatedAt": _str(action.get("updated_at")),
        "targetRef": _str(action.get("target_ref")),
        "auditTrail": [e for e in (_public_audit(x, action.get("target_system")) for x in trail)
                       if e is not None],
    }
    if is_decision:
        params = action.get("parameters")
        out["parameters"] = _plain(params) if isinstance(params, dict) else {}
    return out


def public_rule(rule: dict) -> dict:
    """An approval rule as the browser may see it (§ 7): no `created_by`."""
    limit = rule.get("limit")
    return {
        "fleetId": _str(rule.get("fleet_id")),
        "ruleId": _str(rule.get("rule_id")),
        "actionKind": _str(rule.get("action_kind")),
        "enabled": rule.get("enabled") is True,
        "limit": _plain(limit) if isinstance(limit, (int, float, Decimal)) and not isinstance(limit, bool) else None,
        "updatedAt": _str(rule.get("updated_at")),
    }


# ── § 3 queue status ────────────────────────────────────────────────────────

def queue_status(finding: dict, action: Optional[dict], now: datetime) -> tuple[str, Optional[str], Optional[int]]:
    """(queue status, reason sentence or None, error_status or None), per § 3, top to bottom."""
    now_iso = _iso(now)
    if not isinstance(finding.get("recommended_action"), dict) or action is None:
        return ("expired" if _expired(finding, now_iso) else "pending"), None, None
    status = action.get("status")
    trail = action.get("audit_trail") if isinstance(action.get("audit_trail"), list) else []
    last = trail[-1] if trail and isinstance(trail[-1], dict) else {}

    def reason(own_words: bool = False) -> tuple[Optional[str], Optional[int]]:
        # A refusal shows the target's own sentence when AVX recorded one (§ 10b).
        target = _shown_target_reason(last, action.get("target_system")) if own_words else None
        return (target or _shown_reason(last.get("failure_reason")) or NO_REASON,
                _http_status(last.get("error_status")))

    if status == "declined":
        if action.get("decision") == "declined":
            return "rejected", None, None
        if last.get("guardrail") in _GUARDRAILS:
            return ("blocked", *reason())
        # Row 5, and the uncovered case of a `declined` with no target_refused,
        # which no writer produces on a decision Action (§ 3): "did not go through".
        return ("refused", *reason(own_words=True))
    if status == "failed":
        return ("failed", *reason())
    if status in ("completed", "executed"):
        return "executed", None, None
    decision = action.get("decision") if action.get("decision") in _DECISIONS else "unknown"
    if status == "pending_execution":
        changed = _parse_iso(action.get("updated_at")) or _parse_iso(action.get("created_at"))
        if changed is not None and now - changed > STALLED_AFTER:
            return "stalled", STALLED_REASON, None
        return decision, None, None
    if status == "in_progress":
        return decision, None, None
    if status in ("cancelled", "dismissed"):
        return "cancelled", None, None
    return "unknown", None, None


# ── Rebooking eligibility (stage E G8) ──────────────────────────────────────
# book_fleet_service is auto-approvable only for rebookings: the Finding's
# subject_key must fullmatch service/<n> where n ≥ 2.  The first booking
# (service/1) is always operator-only.  AVX encodes the sequence number in
# subject_key via its ground/book loop (2026-11-02-fi-ground-book-return D7).
_BFS_REBOOK_RE = re.compile(r"service/([1-9]\d*)")


def _bfs_rebook_eligible(finding: dict, rec: dict) -> bool:
    """True iff the Finding qualifies for the rebook rule.

    For kinds other than book_fleet_service this is always True (no extra gate).
    For book_fleet_service, the subject_key must encode a sequence number ≥ 2.
    """
    if rec["actionKind"] != "book_fleet_service":
        return True
    m = _BFS_REBOOK_RE.fullmatch(finding.get("subject_key") or "")
    return bool(m) and int(m.group(1)) >= 2


# Reason shown when a first booking (subject_key service/1 or missing) reaches the queue.
_BFS_FIRST_BOOKING_REASON = "A first booking needs a fleet operator."


def _bfs_operator_reason(finding: dict, rec: dict) -> Optional[str]:
    """Operator-required reason for a queue item, accounting for the rebook rule.

    For most kinds: the static lookup in _OPERATOR_REQUIRED.
    For book_fleet_service: None when the item is rebook-eligible (service/n≥2);
    otherwise the first-booking reason, because a first booking never qualifies for
    a rule and always requires a fleet operator (spec D7).
    """
    if rec["actionKind"] == "book_fleet_service":
        return None if _bfs_rebook_eligible(finding, rec) else _BFS_FIRST_BOOKING_REASON
    return _OPERATOR_REQUIRED.get(rec["actionKind"])


def queue_item(finding: dict, action: Optional[dict], now: datetime, caller_sub: str = "") -> dict:
    evidence = finding.get("evidence") if isinstance(finding.get("evidence"), list) else []
    scope = finding.get("scope") if isinstance(finding.get("scope"), dict) else {}
    rec = _public_recommended_action(finding.get("recommended_action"))
    status, reason, error_status = queue_status(finding, action, now)
    return {
        "findingId": finding["finding_id"],
        "agentId": _str(finding.get("agent_id")),
        "findingKind": _str(finding.get("finding_kind")),
        "feature": feature_of(finding),
        "severity": _str(finding.get("severity")),
        "confidence": _str(finding.get("confidence")),
        "headline": _str(finding.get("headline")) or "",
        "detail": _str(finding.get("detail")),
        "computedAt": _str(finding.get("computed_at")),
        "expiresAt": _str(finding.get("expires_at")),
        # Tier 2 artifact field the overview tile contract carries (overview PRD
        # Must Have 5, Group 5 T5.4). Contract § 7 lists it (added 2026-10-04); the
        # vehicle page (avx_findings.py) already returns it from the same table,
        # and it holds a release string only.
        "agentVersion": _str(finding.get("agent_version")),
        # scope.vin for a VIN-scoped Finding; see the module docstring.
        "vin": _str(scope.get("vin")),
        # The Findings partition the row was read from (by_fleet's key), not scope.fleet_id
        # and not the request: under "All fleets" the overview tile names each item's
        # fleet from it (spec 2026-10-30-fi-queue-tile-approve D5). The caller can already
        # see this fleet, because only the caller's fleets are queried.
        "fleetId": _str(finding.get(FINDINGS_BY_FLEET_PK)),
        "location": _location(finding.get("location")),
        "recommendedAction": rec,
        "informational": rec is None,
        # From CMS's pinned copy of AVX's policy table: whether a rule could ever
        # decide this item, and if not, why a fleet operator must.
        "autoApprovable": bool(rec) and rec["actionKind"] in AUTO_APPROVABLE_KINDS and _bfs_rebook_eligible(finding, rec),
        "operatorRequiredReason": _bfs_operator_reason(finding, rec) if rec else None,
        "disclosureTxt": _str(finding.get("disclosure_txt")),
        "evidence": [_public_evidence(e) for e in evidence[:MAX_EVIDENCE] if isinstance(e, dict)],
        "evidenceTotal": len(evidence),
        "queueStatus": status,
        "statusReason": reason,
        "errorStatus": error_status,
        "decision": public_action(action, caller_sub) if action is not None and rec is not None else None,
    }


# ── Run records (§ 8) ───────────────────────────────────────────────────────

def _latest_run(runs_table: Any, agent_id: str, component: str) -> Optional[dict]:
    """The newest run record, None when there is none; raises _ReadFailed on error."""
    try:
        response = runs_table.query(
            KeyConditionExpression="#pk = :pk",
            ExpressionAttributeNames={"#pk": RUNS_PK},
            ExpressionAttributeValues={":pk": f"{agent_id}#{component}"},
            ScanIndexForward=False,
            Limit=1,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"fi_action_queue: run-record query failed ({type(exc).__name__})")
        raise _ReadFailed("runs_unreadable") from None
    items = [i for i in response.get("Items") or []
             if isinstance(i, dict) and i.get(RUNS_PK) == f"{agent_id}#{component}"]
    return items[0] if items else None


def agent_runs(runs_table: Any, agent_ids: Iterable[str], now: datetime) -> list:
    """Each agent's last run per component (§ 8). Only the times and status leave CMS."""
    out = []
    for agent_id in agent_ids:
        label, components = AGENTS[agent_id]
        rows = []
        for component, cadence in components:
            entry: dict = {"component": component, "cadence": cadence}
            try:
                if runs_table is None:
                    raise _ReadFailed("runs_unreadable")
                record = _latest_run(runs_table, agent_id, component)
            except _ReadFailed:
                entry.update(state="unavailable", status=None, startedAt=None, finishedAt=None, stale=False)
                rows.append(entry)
                continue
            if record is None:
                entry.update(state="never_ran", status=None, startedAt=None, finishedAt=None, stale=False)
            else:
                started = _str(record.get("started_at"))
                finished = _str(record.get("finished_at"))
                last = _parse_iso(finished) or _parse_iso(started)
                window = _STALE_AFTER.get(cadence)
                entry.update(
                    state="ran",
                    status=record["status"] if record.get("status") in ("completed", "aborted") else None,
                    startedAt=started, finishedAt=finished,
                    stale=bool(window and (last is None or now - last > window)),
                )
            rows.append(entry)
        ran = [r for r in rows if r["state"] == "ran"]
        if any(r["state"] == "unavailable" for r in rows):
            state = "unavailable"
        elif ran:
            state = "ran"
        else:
            state = "never_ran"
        last_ran = max((r["finishedAt"] or r["startedAt"] for r in ran
                        if _parse_iso(r["finishedAt"] or r["startedAt"])), default=None,
                       key=lambda s: _parse_iso(s))
        out.append({
            "agentId": agent_id, "label": label, "state": state, "lastRanAt": last_ran,
            "stale": any(r["stale"] for r in rows), "components": rows,
        })
    return out


# ── view=page helpers ────────────────────────────────────────────────────────

def _awaiting_for_page(item: dict) -> bool:
    """An item is 'awaiting' in the page sort: pending and not informational."""
    return item.get("queueStatus") == "pending" and not item.get("informational", True)


def _page_sort_key(item: dict) -> tuple:
    """Sort key: awaiting first (0), then computedAt newest first (inverted), then findingId asc.
    A missing or empty computedAt sorts LAST, matching view=full's reverse=True on ''.
    The b"\\xff" terminator ensures a timestamp that is a string prefix of a longer one
    sorts correctly: the shorter one maps to a larger inverted key (prefix + \\xff > prefix +
    inv(next_byte)) so it sorts AFTER the longer one, matching view=full's string comparison."""
    aw = 0 if _awaiting_for_page(item) else 1
    ct = item.get("computedAt") or ""
    fid = item.get("findingId") or ""
    if ct:
        # Invert each byte of the ISO string so ascending comparison = temporal descending.
        # Append \xff so that a short timestamp is never a valid inverted prefix of a longer one:
        # inv(SHORT) + \xff > inv(LONG) when SHORT is a prefix of LONG (since \xff > any inv(Z)).
        ct_ord = (0, bytes(0xFF ^ b for b in ct.encode("ascii", "replace")) + b"\xff")
    else:
        # Empty computedAt: use (1, b"") which is greater than (0, <any bytes>),
        # so empty ct sorts LAST.
        ct_ord = (1, b"")
    return (aw, ct_ord, fid)


def _cursor_sort_key(c_aw: int, c_ct: str, c_fid: str) -> tuple:
    """Sort key from cursor fields, compatible with _page_sort_key."""
    if c_ct:
        ct_ord = (0, bytes(0xFF ^ b for b in c_ct.encode("ascii", "replace")) + b"\xff")
    else:
        ct_ord = (1, b"")
    return (c_aw, ct_ord, c_fid)


def _recall_dedup(items: list) -> list:
    """Keep only the newest recall attempt per (vin, campaign_id, item, slot)."""
    seen: dict = {}   # key -> (attempt, findingId)
    result: list = []
    for item in items:
        evidence = item.get("evidence") or []
        rev = next(
            (e for e in evidence if isinstance(e, dict) and e.get("kind") == "recall.item"
             and isinstance(e.get("value"), dict)),
            None,
        )
        if rev:
            v = rev["value"]
            cid = v.get("campaign_id")
            itm = v.get("item")
            if isinstance(cid, str) and isinstance(itm, str):
                vin = item.get("vin") or ""
                slot = str(v.get("slot")) if v.get("slot") is not None else ""
                key = f"{vin}\0{cid}\0{itm}\0{slot}"
                attempt = int(v["attempt"]) if isinstance(v.get("attempt"), (int, float, Decimal)) else 0
                prev = seen.get(key)
                if prev and prev[0] >= attempt:
                    continue
                if prev:
                    result = [r for r in result if r.get("findingId") != prev[1]]
                seen[key] = (attempt, item["findingId"])
        result.append(item)
    return result


def _page_status_matches(item: dict, page_status: str) -> bool:
    """Whether an item matches one of the panel's status buckets."""
    if page_status == "all":
        return True
    if page_status == "pending":
        return _awaiting_for_page(item)
    if page_status == "executed":
        return item.get("queueStatus") in _PAGE_EXECUTED_STATUSES
    if page_status == "rejected":
        if item.get("queueStatus") in _PAGE_REJECTED_STATUSES:
            return True
        dec = item.get("decision")
        return isinstance(dec, dict) and dec.get("decision") == "declined"
    return True


def _page_query_hash(fleets: list, feature_param: str, page_status: str, vin_query: str,
                     location: str = "") -> str:
    """16-hex hash that identifies this page query's context for cursor validation."""
    key = f"{'|'.join(sorted(fleets))}||{feature_param}||{page_status}||{vin_query}||{location}"
    return hashlib.sha256(key.encode()).hexdigest()[:16]


def _encode_cursor(aw: int, ct: str, fid: str, qhash: str) -> str:
    """Encode a page cursor as URL-safe base64."""
    data = json.dumps({"aw": aw, "ct": ct, "fid": fid, "qh": qhash}, separators=(",", ":"))
    return base64.urlsafe_b64encode(data.encode()).decode()


def _decode_cursor(cursor_str: str) -> Optional[dict]:
    """Decode and structurally validate a cursor, or return None."""
    try:
        raw = base64.urlsafe_b64decode(cursor_str.encode() + b"==")
        data = json.loads(raw)
        if not isinstance(data, dict):
            return None
        if not all(k in data for k in ("aw", "ct", "fid", "qh")):
            return None
        # aw must be exactly 0 or 1 (not a bool, which is also an int in Python)
        if isinstance(data["aw"], bool) or data["aw"] not in (0, 1):
            return None
        # ct and fid must be strings
        if not isinstance(data["ct"], str) or not isinstance(data["fid"], str):
            return None
        if not isinstance(data["qh"], str):
            return None
        return data
    except Exception:  # noqa: BLE001
        return None


def _item_after_cursor(item: dict, c_aw: int, c_ct: str, c_fid: str) -> bool:
    """True when item comes strictly after (c_aw, c_ct, c_fid) in page sort order.
    Uses _page_sort_key for consistent comparison, so empty computedAt sorts last
    in both the page and cursor positions."""
    return _page_sort_key(item) > _cursor_sort_key(c_aw, c_ct, c_fid)


#: A booking need's id for a fault (AVX `agents/fi_fleet_health/bands.py`: f"fault:{code}").
_FAULT_NEED_PREFIX = "fault:"


def _fleet_health_fault_codes(params: dict) -> list:
    """The sorted de-duped list of fault codes this fleet-health item names.

    Live AVX shape (AVX `agents/fi_fleet_health/loop.py` and live items, checked 2026-11-07):
      - ground_vehicle:      parameters.fault_codes = ["<DTC>", ...]
      - book_fleet_service:  parameters.needs = [{need_id, labor_op, description, pay_type}, ...],
                             need_id "fault:<DTC>" | "pm:<task>" | "a2:<kind>"; the code is
                             only in need_id. (`kind`/`code` exist on AVX's internal needs and
                             `health.need` evidence, never on the action's needs: the 2026-11-02
                             rule read them, so every booking group keyed on no codes, issue
                             2026-11-07-fi-booking-groups-mix-severities.)
    Legacy test shape (pre-live-shape fixtures):
      - parameters.fault_code / faultCode = "<DTC>" (singular)

    Returns [] when no fault codes are derivable (a booking for PM or Agent 2 needs only);
    such items group together per (location, action_kind, severity). The chain tries the
    live shapes first so a real item whose writer only sets `fault_codes` cannot fall
    through to the singular's absent value (the 2026-11-02 bug).

    Specs: .kiro/specs/2026-11-02-fi-group-fault-codes/spec.md § Design; issue above.
    """
    fcs = params.get("fault_codes")
    if isinstance(fcs, list) and fcs:
        out = [c for c in fcs if isinstance(c, str) and c]
        if out:
            return sorted(set(out))
    needs = params.get("needs")
    if isinstance(needs, list):
        out = [n["need_id"][len(_FAULT_NEED_PREFIX):] for n in needs
               if isinstance(n, dict) and isinstance(n.get("need_id"), str)
               and n["need_id"].startswith(_FAULT_NEED_PREFIX)
               and len(n["need_id"]) > len(_FAULT_NEED_PREFIX)]
        if out:
            return sorted(set(out))
    fc = params.get("fault_code") if params.get("fault_code") is not None \
        else params.get("faultCode")
    if isinstance(fc, str) and fc:
        return [fc]
    return []


def _compute_page_groups(items: list) -> list:
    """Fleet-health, recall booking, and move-pair groups over pending items.

    Fleet-health rule mirrors ActionQueuePanel.tsx `fleetHealthGroups`: every pending
    fleet-health item (feature == 'fleet-health') with a recommendedAction, keyed by
    (faultCodes, locationId, severity, actionKind), actionKind last (the panel takes the
    key's last NUL-separated segment as the group's action kind). Any actionKind is valid, not just
    book_fleet_service. `faultCodes` is the sorted deduped list derived from parameters by
    `_fleet_health_fault_codes`; the key joins them with "|" and separates segments
    with "\0". (Spec 2026-11-02-fi-group-fault-codes: live AVX items carry
    parameters.fault_codes (ground_vehicle) or parameters.needs[].need_id "fault:<code>"
    (book_fleet_service), never parameters.fault_code singular.) Severity is in the key so a
    group's members share one severity: a card titled from its first member can never put
    a stop-driving item under "Attention needed", or an attention item under a stop-driving
    directive (issue 2026-11-07-fi-booking-groups-mix-severities; the safety seam).

    Recall rule: pending book_recall_service items sharing (campaign_id, dealer_id).

    Move-pair rule mirrors ActionQueuePanel.tsx `movePairs`:
    - pending fleet.rebalance.move items sharing (fromLocationId, toLocationId); members carry
      computedAt, confidence, recommendedAction (incl. vehicle_vins), informational, location.
    - pending fleet.rebalance.gap items sharing locationId, with NO recommendedAction or
      informational check (panel's rule; AVX gap rows carry no recommendedAction, D10).

    All groups carry members and distinct disclosureTxt verbatim. Fleet-health groups
    also carry `faultCodes` (sorted ASC).
    Move/gap members also carry computedAt, confidence, recommendedAction, informational, location.
    Recall members also carry item (the recall.item evidence value's item field).
    Groups of ≥2 only.
    """
    fh_map: dict = {}       # key -> {"codes": [str], "items": [item, ...]}
    recall_map: dict = {}   # key -> {campaign_id, dealer_id, items: [item, ...]}
    move_map: dict = {}     # key -> [item, ...]   (fleet.rebalance.move: from+to pair)
    gap_map: dict = {}      # key -> [item, ...]   (fleet.rebalance.gap: locationId)

    for item in items:
        if item.get("queueStatus") != "pending":
            continue

        # Gap pairs: panel's rule — before the informational / recommendedAction skip.
        # AVX gap rows carry no recommended_action (informational=True, D10), so this branch
        # must come before the informational check.
        if (item.get("feature") == "rebalancing"
                and item.get("findingKind") == "fleet.rebalance.gap"):
            loc = item.get("location")
            if isinstance(loc, dict) and "locationId" in loc:
                gap_map.setdefault(loc["locationId"], []).append(item)
            continue  # do not fall through to the recommendedAction branches

        if item.get("informational"):
            continue
        rec = item.get("recommendedAction")
        if not isinstance(rec, dict):
            continue
        action_kind = rec.get("actionKind", "")
        params = rec.get("parameters") or {}

        # Fleet-health: panel rule — any fleet-health item with recommendedAction.
        # Key on the item's fault codes (sorted deduped list derived from the
        # live AVX shape; see `_fleet_health_fault_codes`) and its severity, so
        # members share one title and one directive.
        if item.get("feature") == "fleet-health":
            codes = _fleet_health_fault_codes(params)
            codes_str = "|".join(codes)
            li_v = (params.get("locationId") if params.get("locationId") is not None
                    else params.get("location_id") if params.get("location_id") is not None
                    else params.get("dealer_id"))
            loc_id = str(li_v) if li_v is not None else ""
            sev = item.get("severity")
            sev_str = sev if isinstance(sev, str) else ""
            # actionKind stays the LAST segment: ActionQueuePanel takes the key's last
            # NUL-separated segment to tell a grounding group from a booking group.
            key = f"{codes_str}\0{loc_id}\0{sev_str}\0{action_kind}"
            bucket = fh_map.setdefault(key, {"codes": codes, "items": []})
            bucket["items"].append(item)

        elif action_kind == "book_recall_service":
            evidence = item.get("evidence") or []
            rev = next(
                (e for e in evidence if isinstance(e, dict) and e.get("kind") == "recall.item"
                 and isinstance(e.get("value"), dict)),
                None,
            )
            if rev:
                v = rev["value"]
                campaign_id = v.get("campaign_id")
                if isinstance(campaign_id, str):
                    dealer_id = params.get("dealer_id")
                    key = f"{campaign_id}\0{'' if dealer_id is None else str(dealer_id)}"
                    if key not in recall_map:
                        recall_map[key] = {"campaign_id": campaign_id, "dealer_id": dealer_id,
                                           "items": []}
                    recall_map[key]["items"].append(item)

        # Move pairs: panel rule — fleet.rebalance.move by (from, to).
        # Gap pairs are handled by the dedicated branch above (they have no recommendedAction).
        elif action_kind == "move_vehicles":
            loc = item.get("location")
            if isinstance(loc, dict):
                fkind = item.get("findingKind") or ""
                if fkind == "fleet.rebalance.move" and "fromLocationId" in loc and "toLocationId" in loc:
                    key = f"{loc['fromLocationId']}\0{loc['toLocationId']}"
                    move_map.setdefault(key, []).append(item)

    groups: list = []

    # Fleet-health groups
    for key, bucket in fh_map.items():
        member_items = bucket["items"]
        if len(member_items) < 2:
            continue
        distinct_disc: dict = {}
        for mi in member_items:
            d = mi.get("disclosureTxt")
            if d is not None:
                distinct_disc[d] = True
        groups.append({
            "groupType": "fleet_health",
            "key": key,
            "faultCodes": list(bucket["codes"]),   # sorted ASC; [] when none derivable
            "count": len(member_items),
            "memberIds": [mi["findingId"] for mi in member_items],
            "members": [
                {
                    "findingId": mi["findingId"],
                    "vin": mi.get("vin"),
                    "headline": mi.get("headline") or "",
                    **({"actionKind": (mi.get("recommendedAction") or {}).get("actionKind"),
                        "pairedBooking": mi["pairedBooking"]}
                       if mi.get("pairedBooking") is not None else {}),
                }
                for mi in member_items
            ],
            "disclosureTxt": list(distinct_disc),
        })

    # Recall booking groups
    for _key, info in recall_map.items():
        member_items = info["items"]
        if len(member_items) < 2:
            continue
        seen_vins: dict = {}
        seen_disc: dict = {}
        members: list = []
        for mi in member_items:
            v = mi.get("vin")
            if v:
                seen_vins[v] = True
            d = mi.get("disclosureTxt")
            if d is not None:
                seen_disc[d] = True
            # Extract recall item name from evidence
            evidence = mi.get("evidence") or []
            rev = next(
                (e for e in evidence if isinstance(e, dict) and e.get("kind") == "recall.item"
                 and isinstance(e.get("value"), dict)),
                None,
            )
            recall_item = rev["value"].get("item") if rev else None
            members.append({
                "findingId": mi["findingId"],
                "vin": mi.get("vin"),
                "headline": mi.get("headline") or "",
                "item": recall_item,
            })
        groups.append({
            "groupType": "recall_booking",
            "campaignId": info["campaign_id"],
            "dealerId": info["dealer_id"],
            "vehicleCount": len(seen_vins),
            "vins": list(seen_vins),
            "memberIds": [mi["findingId"] for mi in member_items],
            "members": members,
            "disclosureTxt": list(seen_disc),
        })

    # Move-pair groups (move and gap together)
    for loc_map in (move_map, gap_map):
        for _key, member_items in loc_map.items():
            if len(member_items) < 2:
                continue
            distinct_disc_mp: dict = {}
            for mi in member_items:
                d = mi.get("disclosureTxt")
                if d is not None:
                    distinct_disc_mp[d] = True
            groups.append({
                "groupType": "move_pair",
                "key": _key,
                "count": len(member_items),
                "memberIds": [mi["findingId"] for mi in member_items],
                "members": [{"findingId": mi["findingId"], "vin": mi.get("vin"),
                              "headline": mi.get("headline") or "",
                              "computedAt": mi.get("computedAt"),
                              "confidence": mi.get("confidence"),
                              "recommendedAction": mi.get("recommendedAction"),
                              "informational": mi.get("informational"),
                              "location": mi.get("location")}
                             for mi in member_items],
                "disclosureTxt": list(distinct_disc_mp),
            })

    return groups


def _group_key(group: dict) -> str:
    """The key a page group is known by: its own `key`, or for a recall group the
    (campaign, dealer) key `_compute_page_groups` grouped it under."""
    if group["groupType"] == "recall_booking":
        dealer_id = group.get("dealerId")
        return f"{group['campaignId']}\0{'' if dealer_id is None else str(dealer_id)}"
    return group["key"]


def _attach_paired_bookings(items: list, findings: list, by_id: dict, now_iso: str) -> None:
    """`pairedBooking` on each pending fleet-health `ground_vehicle` item (spec
    2026-11-02-fi-ground-book-return D2), from the pairing rule the approve uses. view=page and
    view=top call this; no other view does.

    `findings` are the raw rows read (candidates); `by_id` the decisions by action id. Candidates
    are indexed by the top-level `vin` that `pair_booking` matches on and the approve's `by_vin`
    query keys on, so each grounding is checked against its own car's Findings only: the same
    answer as passing every Finding, without a groundings x findings scan on the overview's read.
    """
    raw_by_id = {f["finding_id"]: f for f in findings if isinstance(f, dict) and "finding_id" in f}
    by_vin: dict = {}
    for f in findings:
        if isinstance(f, dict) and isinstance(f.get("vin"), str) and f["vin"]:
            by_vin.setdefault(f["vin"], []).append(f)
    for item in items:
        if not (item.get("queueStatus") == "pending"
                and item.get("agentId") == "agent-fi-fleet-health"
                and (item.get("recommendedAction") or {}).get("actionKind") == "ground_vehicle"):
            continue
        raw = raw_by_id.get(item.get("findingId"))
        if raw is None:
            continue
        vin = raw.get("vin")
        candidates = by_vin.get(vin, []) if isinstance(vin, str) else []
        booking, reason = _ground_book().pair_booking(raw, candidates, by_id, now_iso)
        dealer_raw = None
        if isinstance(booking, dict):
            rec = booking.get("recommended_action") if isinstance(booking.get("recommended_action"), dict) else {}
            params = rec.get("parameters") if isinstance(rec.get("parameters"), dict) else {}
            dealer_raw = params.get("dealer_id")
        item["pairedBooking"] = {
            "findingId": booking.get("finding_id") if isinstance(booking, dict) else None,
            "dealerId": _str(dealer_raw),
            "willBook": reason is None,
            "reason": reason,
        }


def _top_group(group: dict, lead: dict, members: list) -> dict:
    """The `group` object a view=top group row carries (spec 2026-11-02-fi-tile-groups D3)."""
    values = [m["recommendedAction"]["estimatedValueUsd"] for m in members
              if isinstance(m.get("recommendedAction"), dict)
              and _numeric(m["recommendedAction"].get("estimatedValueUsd"))]
    gtype = group["groupType"]
    if gtype == "recall_booking":
        vehicle_count: Optional[int] = group["vehicleCount"]
    elif gtype == "fleet_health":
        vehicle_count = len(group["memberIds"])  # as FleetHealthGroupCard counts "(N vehicles)"
    else:
        vehicle_count = None
    rec = lead.get("recommendedAction") or {}
    return {
        "groupType": gtype,
        "key": _group_key(group),
        "count": len(group["memberIds"]),
        "vehicleCount": vehicle_count,
        # faultCodes: present on fleet_health rows; absent on recall/move/gap.
        **({"faultCodes": list(group.get("faultCodes") or [])}
           if gtype == "fleet_health" else {}),
        "memberIds": list(group["memberIds"]),
        # A member carries actionKind + pairedBooking only when its item does (pending fleet-health
        # groundings, spec 2026-11-02-fi-ground-book-return task 4.1a), as view=page members do.
        "members": [{"findingId": m["findingId"], "vin": m.get("vin"),
                     **({"actionKind": (m.get("recommendedAction") or {}).get("actionKind"),
                         "pairedBooking": m["pairedBooking"]}
                        if m.get("pairedBooking") is not None else {})}
                    for m in members],
        "fleetIds": sorted({m["fleetId"] for m in members if m.get("fleetId")}),
        "actionKind": rec.get("actionKind"),
        "dealerIds": list(dict.fromkeys(
            (m.get("recommendedAction") or {}).get("parameters", {}).get("dealer_id") for m in members)),
        "disclosureTxt": list(group["disclosureTxt"]),
        "estimatedValueUsd": sum(values) if values else None,
    }


def _top_rows(listed: list, groups: list, grouped_from: list) -> list:
    """view=top rows: `listed` (awaiting, in tile order) with each group collapsed to one row.

    A group's row is its first member in `listed` order (the lead) plus `group`; later
    members emit nothing. Items in no group stay single rows with no `group` key. Every
    `group` field is built from all the page group's members, looked up in `grouped_from`
    (the list the groups were computed over), so `dealerIds` covers every id an approval reaches.
    """
    by_id = {i["findingId"]: i for i in grouped_from}
    group_of: dict = {}
    for g in groups:
        for mid in g["memberIds"]:
            group_of[mid] = g
    rows: list = []
    emitted: set = set()
    for item in listed:
        g = group_of.get(item["findingId"])
        if g is None:
            rows.append(item)
            continue
        if id(g) in emitted:
            continue
        emitted.add(id(g))
        members = [by_id[mid] for mid in g["memberIds"] if mid in by_id]
        row = dict(item)
        row["group"] = _top_group(g, item, members)
        rows.append(row)
    return rows


# ── The queue read ──────────────────────────────────────────────────────────

def _csv(value: Any, allowed: Iterable[str]) -> Optional[list]:
    """A comma-separated filter, or None for "all". Unknown values are a 400."""
    if not isinstance(value, str) or not value.strip():
        return None
    parts = [p.strip() for p in value.split(",") if p.strip()]
    allowed = set(allowed)
    if not parts or any(p not in allowed for p in parts):
        raise ValueError
    return parts


# ── view=activity sort key and cursor ────────────────────────────────────────

def _act_sort_key(event: dict) -> tuple:
    """Total sort key for activity events.

    at newest first (inverted bytes, same technique as _page_sort_key),
    then type order (recommended < decided < status),
    then findingId ascending,
    then actionId ascending ("" when absent),
    then audit-trail position ascending (-1 for non-status events).

    The internal `_pos` field carries the position; it is stripped from the
    public answer before the response is sent.
    """
    at = event.get("at") or ""
    if at:
        inv_at = (0, bytes(0xFF ^ b for b in at.encode("ascii", "replace")) + b"\xff")
    else:
        inv_at = (1, b"")
    t = _ACTIVITY_TYPE_ORDER.get(event.get("type"), 99)
    fid = event.get("findingId") or ""
    aid = event.get("actionId") or ""
    pos = event.get("_pos", -1)
    return (inv_at, t, fid, aid, pos)


def _activity_query_hash(fleets: list, feature_param: str, status_param: str,
                          location: str, event_type_param: str) -> str:
    """16-hex hash that identifies this activity query's context for cursor validation."""
    key = (f"{'|'.join(sorted(fleets))}||{feature_param}||{status_param}"
           f"||{location}||{event_type_param}")
    return hashlib.sha256(key.encode()).hexdigest()[:16]


def _encode_activity_cursor(at: str, typ: str, fid: str, aid: str,
                             pos: int, qhash: str) -> str:
    """Encode an activity cursor as URL-safe base64."""
    data = json.dumps({"at": at, "typ": typ, "fid": fid, "aid": aid,
                       "pos": pos, "qh": qhash}, separators=(",", ":"))
    return base64.urlsafe_b64encode(data.encode()).decode()


def _decode_activity_cursor(cursor_str: str) -> Optional[dict]:
    """Decode and structurally validate an activity cursor, or return None."""
    try:
        raw = base64.urlsafe_b64decode(cursor_str.encode() + b"==")
        data = json.loads(raw)
        if not isinstance(data, dict):
            return None
        if not all(k in data for k in ("at", "typ", "fid", "aid", "pos", "qh")):
            return None
        if not isinstance(data["at"], str) or not isinstance(data["typ"], str):
            return None
        if not isinstance(data["fid"], str) or not isinstance(data["aid"], str):
            return None
        if isinstance(data["pos"], bool) or not isinstance(data["pos"], int):
            return None
        if not isinstance(data["qh"], str):
            return None
        return data
    except Exception:  # noqa: BLE001
        return None


def _act_cursor_sort_key(c_at: str, c_typ: str, c_fid: str,
                          c_aid: str, c_pos: int) -> tuple:
    """Sort key from cursor fields, compatible with _act_sort_key."""
    if c_at:
        inv_at = (0, bytes(0xFF ^ b for b in c_at.encode("ascii", "replace")) + b"\xff")
    else:
        inv_at = (1, b"")
    t = _ACTIVITY_TYPE_ORDER.get(c_typ, 99)
    return (inv_at, t, c_fid, c_aid, c_pos)


def _event_after_cursor(event: dict, c_at: str, c_typ: str, c_fid: str,
                         c_aid: str, c_pos: int) -> bool:
    """True when event comes strictly after the cursor position."""
    return _act_sort_key(event) > _act_cursor_sort_key(c_at, c_typ, c_fid, c_aid, c_pos)


def _activity(findings: list, decisions: dict, features: dict) -> list:
    """§ 9 + D2: one event per Finding, per decision and per audit transition.

    Each event carries an internal `_pos` field (audit-trail position, -1 for
    non-status events) used by the sort key and cursor; it is stripped before
    the event is sent to the browser.
    """
    events = []
    for f in findings:
        at = _str(f.get("computed_at"))
        if at:
            events.append({"at": at, "type": "recommended", "findingId": f["finding_id"],
                           "feature": features[f["finding_id"]], "agentId": _str(f.get("agent_id")),
                           "agentVersion": _str(f.get("agent_version")), "headline": f["headline"],
                           "_pos": -1})
    for fid, action in decisions.items():
        feature = features.get(fid, "other")
        created = _str(action.get("created_at"))
        decided_by = action.get("decided_by") if isinstance(action.get("decided_by"), dict) else {}
        if created:
            events.append({"at": created, "type": "decided", "findingId": fid,
                           "actionId": _str(action.get("action_id")), "feature": feature,
                           "decision": action.get("decision"),
                           "decidedByKind": decided_by.get("kind")
                           if decided_by.get("kind") in ("operator", "user", "rule", "simulated_fleet_operator") else None,
                           # Patched by read_queue after name resolution post-scoping (G7).
                           "decidedByName": None,
                           "_pos": -1})
        for pos, entry in enumerate(
            action.get("audit_trail") if isinstance(action.get("audit_trail"), list) else []
        ):
            pub = _public_audit(entry, action.get("target_system"))
            if pub and pub["at"]:
                events.append({**pub, "type": "status", "findingId": fid,
                               "actionId": _str(action.get("action_id")), "feature": feature,
                               "_pos": pos})
    events.sort(key=_act_sort_key)
    return events


def _strip_internal(events: list) -> list:
    """Remove _pos before sending events to the browser."""
    return [{k: v for k, v in e.items() if k != "_pos"} for e in events]


def read_queue(caller: Caller, query: dict, tables: Optional[dict], fleets_table: Any,
               now: Optional[datetime] = None, clock: Callable[[], float] = time.monotonic,
               make_fleet_tables: Optional[Callable[[], tuple]] = None,
               cognito: Any = None, user_pool_id: str = "") -> dict:
    """Build the `GET /api/v1/fleet-intelligence/actions` response."""
    now = now or datetime.now(timezone.utc)
    budget = _Budget(clock)
    query = query or {}

    # Parse view first — determines how `status` is validated.
    view = query.get("view") or "full"
    if view not in VIEWS:
        return _err(400, "invalid_filter")

    try:
        feature_filter = _csv(query.get("feature"), FEATURES)
    except ValueError:
        return _err(400, "invalid_filter")

    # view=page: separate status-bucket validation + page-specific params.
    _pp: dict = {}   # page params (non-empty only when view == "page" or "activity")
    _qhash: str = ""
    if view == "page":
        # limit
        _lr = query.get("limit")
        if _lr is None or (isinstance(_lr, str) and not str(_lr).strip()):
            _pp["limit"] = PAGE_DEFAULT_LIMIT
        else:
            try:
                _pp["limit"] = int(_lr)
            except (TypeError, ValueError):
                return _err(400, "invalid_limit")
            if not (1 <= _pp["limit"] <= PAGE_MAX_LIMIT):
                return _err(400, "invalid_limit")
        # status bucket
        _ps = str(query.get("status") or "all").strip()
        if _ps not in PAGE_STATUS_BUCKETS:
            return _err(400, "invalid_filter")
        _pp["page_status"] = _ps
        # VIN filter (normalised to lowercase)
        _pp["vin_query"] = str(query.get("vin") or "").strip().lower()
        # cursor (decoded after fleets are known)
        _pp["cursor_str"] = str(query.get("cursor") or "").strip()
        status_filter = None
    elif view == "activity":
        # D2: limit (1-200; absent → 100, the same default as today's answer)
        _alr = query.get("limit")
        if _alr is None or (isinstance(_alr, str) and not str(_alr).strip()):
            _pp["limit"] = ACTIVITY_DEFAULT_LIMIT
        else:
            try:
                _pp["limit"] = int(_alr)
            except (TypeError, ValueError):
                return _err(400, "invalid_limit")
            if not (1 <= _pp["limit"] <= ACTIVITY_MAX_LIMIT):
                return _err(400, "invalid_limit")
        # eventType filter (csv of ACTIVITY_EVENT_TYPES, or absent/empty = all)
        try:
            _pp["event_type_filter"] = _csv(query.get("eventType"), ACTIVITY_EVENT_TYPES)
        except ValueError:
            return _err(400, "invalid_filter")
        # cursor (decoded after fleets are known)
        _pp["cursor_str"] = str(query.get("cursor") or "").strip()
        try:
            status_filter = _csv(query.get("status"), QUEUE_STATUSES)
        except ValueError:
            return _err(400, "invalid_filter")
    else:
        try:
            status_filter = _csv(query.get("status"), QUEUE_STATUSES)
        except ValueError:
            return _err(400, "invalid_filter")

    location = query.get("location")
    if location is not None and location != "" and not _valid_id(location):
        return _err(400, "invalid_filter")

    try:
        fleets, denied = read_scope(caller, query.get("fleetId"),
                                    lambda: _list_all_fleets(fleets_table, budget))
    except _ReadFailed as failed:
        fleets, denied, list_failure = None, None, failed.reason
    else:
        list_failure = None
    if denied:
        return denied

    # view=page: compute query hash and validate cursor now that fleets are known.
    if view == "page" and fleets is not None:
        _qhash = _page_query_hash(
            fleets, query.get("feature") or "",
            _pp["page_status"], _pp["vin_query"],
            location or "",
        )
        if _pp["cursor_str"]:
            _cd = _decode_cursor(_pp["cursor_str"])
            if _cd is None or _cd.get("qh") != _qhash:
                return _err(400, "invalid_cursor")
            _pp["cursor_data"] = _cd
        else:
            _pp["cursor_data"] = None

    # view=activity: compute activity query hash and validate cursor.
    if view == "activity" and fleets is not None:
        _qhash = _activity_query_hash(
            fleets, query.get("feature") or "",
            query.get("status") or "",
            location or "",
            query.get("eventType") or "",
        )
        if _pp["cursor_str"]:
            _acd = _decode_activity_cursor(_pp["cursor_str"])
            if _acd is None or _acd.get("qh") != _qhash:
                return _err(400, "invalid_cursor")
            _pp["cursor_data"] = _acd
        else:
            _pp["cursor_data"] = None

    features = feature_filter or list(FEATURES)
    agent_ids = list(dict.fromkeys(a for f in features for a in FEATURE_AGENTS[f]))
    body: dict = {
        "checkedAt": _iso(now), "queueState": "data", "view": view, "fleetsChecked": 0,
        "asOf": None, "items": [], "itemsTotal": 0, "summary": _summary([]), "activity": [],
        "activityTotal": 0, "agents": [], "neverRan": [],
    }
    if view == "page":
        body["nextCursor"] = None
        body["groups"] = None
    if view == "activity":
        body["nextCursor"] = None

    def unavailable(reason: str) -> dict:
        update: dict = dict(queueState="unavailable", reason=reason, items=[], itemsTotal=0,
                            activity=[], activityTotal=0, summary=_summary([]))
        if view == "page":
            update["nextCursor"] = None
            update["groups"] = None
        if view == "activity":
            update["nextCursor"] = None
        body.update(update)
        return _resp(200, body)

    if list_failure or tables is None:
        return unavailable(list_failure or "queue_unreadable")
    if not fleets:
        body["queueState"] = "no_fleets"
        return _resp(200, body)

    try:
        row_filter = findings_filter(feature_filter, _iso(now), decisions_only=view == "top")
        # D1: pass the projection for view=activity to reduce bytes returned and parsed.
        _proj = _ACTIVITY_PROJECTION if view == "activity" else None
        if make_fleet_tables is None:
            # Default: return the shared Table objects already in `tables`.
            # Thread safety is the caller's responsibility; route() always passes a
            # proper factory (_resource_table_factory) so this fallback is only reached
            # in tests that omit make_fleet_tables on purpose.  pool_size=1 makes the
            # shared Tables safe by construction (single worker, no concurrent access).
            _ft = tables["findings_table"]
            _at = tables["actions_table"]
            make_fleet_tables = lambda: (_ft, _at)
            findings, actions = _parallel_fleet_reads(
                fleets, make_fleet_tables, budget, row_filter,
                _pool_size_override=1, _projection=_proj,
            )
        else:
            findings, actions = _parallel_fleet_reads(
                fleets, make_fleet_tables, budget, row_filter, _projection=_proj,
            )
    except _ReadFailed as failed:
        return unavailable(failed.reason)

    body["fleetsChecked"] = len(fleets)
    # One decision per Finding (§ 4): the Action whose id is derived from it.
    by_id = {a.get("action_id"): a for a in actions if a.get("decision") in _DECISIONS}
    shown, decisions, feature_by_id = [], {}, {}
    for f in findings:
        if not _str(f.get("finding_id")) or not _str(f.get("headline")):
            # Checked before the filters: a row on one of these fleets' partitions
            # that cannot be rendered might be the only item, and its feature or
            # location cannot be trusted either. Dropping it would make "nothing
            # to do" a false clear, so every view of the fleet is unavailable.
            return unavailable("queue_unreadable")
        if view == "top" and not isinstance(f.get("recommended_action"), dict):
            # The `top` view is about decisions: informational rows aren't read
            # (findings_filter) or counted. Same rule as the filter, so the answer
            # doesn't depend on it.
            continue
        feature = feature_of(f)
        if feature_filter and feature not in feature_filter:
            continue
        if location and location not in _location_ids(f):
            continue
        # An expired informational item is a conclusion that no longer holds; AVX's
        # own readers and the vehicle page hide it. An expired FI item stays, as
        # `expired` history.
        if not isinstance(f.get("recommended_action"), dict) and _expired(f, _iso(now)):
            continue
        action = by_id.get(decision_id(f["finding_id"])) if isinstance(f.get("recommended_action"), dict) else None
        item = queue_item(f, action, now, caller.sub)
        if status_filter and item["queueStatus"] not in status_filter:
            continue
        shown.append(item)
        feature_by_id[f["finding_id"]] = feature
        if action is not None:
            decisions[f["finding_id"]] = action

    shown.sort(key=lambda i: i["computedAt"] or "", reverse=True)
    body["agents"] = agent_runs(tables.get("runs_table"), agent_ids, now)
    # Agents relevant to this view with no run record. A queue is "nothing to do"
    # only when every one of them has run (contract § 8, PRD Must Have 6).
    #
    # Suppress neverRan for agents that actually produced an item on the queue:
    # if findings carry agentId X, the agent HAS run, even when its runs_table
    # record is missing (the system path that writes the run record failed, not
    # the agent itself). This closes the inconsistent "Cost agent has not run
    # yet" banner above 32 cost-agent items reported on 2026-10-09; see
    # issues/2026-10-09-fi-cost-queue-defects/.
    agent_ids_with_items = {i.get("agentId") for i in shown if i.get("agentId")}
    body["neverRan"] = [
        a["agentId"] for a in body["agents"]
        if a["state"] == "never_ran" and a["agentId"] not in agent_ids_with_items
    ]
    finished = [a["lastRanAt"] for a in body["agents"] if a["lastRanAt"]]
    if finished:
        body["asOf"] = max(finished, key=_parse_iso)
    else:
        # Fall back to the newest item's computedAt rather than reporting null —
        # if findings exist, SOMETHING computed them. "As of <when>" is more
        # honest than "As of unknown". issues/2026-10-09-fi-cost-queue-defects/.
        item_times = [i["computedAt"] for i in shown if i.get("computedAt")]
        body["asOf"] = max(item_times, key=_parse_iso) if item_times else None
    events = _activity([f for f in findings if f.get("finding_id") in feature_by_id],
                       decisions, feature_by_id)

    # ── View selection (before G7: only collect names for what the body carries) ──
    if view == "top":
        # The tile groups as Service > Recommendations does: the SAME rule view=page uses
        # (_recall_dedup, then _compute_page_groups), one row per group, then the cut (spec
        # 2026-11-02-fi-tile-groups D1-D2). Counts and summary stay over the items.
        # itemsTotal still counts every awaiting item over `shown` (Σ byFeature awaitingDecision),
        # superseded recall attempts included, as `summary` does (review cycle 1 W1).
        deduped = _recall_dedup(shown)
        # Ground-and-book on the tile (spec 2026-11-02-fi-ground-book-return D2, task 4.1a):
        # the same pairedBooking view=page carries, before grouping so members carry it too.
        _attach_paired_bookings(deduped, findings, by_id, _iso(now))
        listed = [i for i in deduped if awaiting_decision(i)]
        listed.sort(key=lambda i: PRIORITIES.index(priority_of(i["severity"])))  # stable: newest first within
        items = _top_rows(listed, _compute_page_groups(deduped), deduped)[:TOP_ITEMS]
        items_total = sum(1 for i in shown if awaiting_decision(i))
    elif view == "page":
        # Recall dedup (server-side mirror of the panel's client-side dedup).
        deduped = _recall_dedup(shown)
        # D2: pairedBooking on pending fleet-health ground_vehicle items.
        _attach_paired_bookings(deduped, findings, by_id, _iso(now))
        # Groups: computed over whole pending set, before status/VIN filter.
        page_groups = _compute_page_groups(deduped)
        grouped_ids = frozenset(mid for g in page_groups for mid in g["memberIds"])
        # Status + VIN filter (grouped items excluded from items list).
        _ps = _pp["page_status"]
        _vq = _pp["vin_query"]
        filtered = [i for i in deduped
                    if _page_status_matches(i, _ps)
                    and (not _vq or _vq in (i.get("vin") or "").lower())]
        page_items = [i for i in filtered if i["findingId"] not in grouped_ids]
        page_items.sort(key=_page_sort_key)
        # Cursor: find start position.
        _cursor_data = _pp.get("cursor_data")
        if _cursor_data:
            _c_aw = _cursor_data["aw"]
            _c_ct = _cursor_data["ct"]
            _c_fid = _cursor_data["fid"]
            start_idx = next(
                (idx for idx, it in enumerate(page_items)
                 if _item_after_cursor(it, _c_aw, _c_ct, _c_fid)),
                len(page_items),
            )
        else:
            start_idx = 0
        _limit = _pp["limit"]
        page = page_items[start_idx:start_idx + _limit]
        has_more = start_idx + _limit < len(page_items)
        if page and has_more:
            _last = page[-1]
            _aw = 0 if _awaiting_for_page(_last) else 1
            next_cursor = _encode_cursor(
                _aw, _last.get("computedAt") or "", _last.get("findingId") or "", _qhash,
            )
        else:
            next_cursor = None
        items = page
        items_total = len(page_items)
        body["nextCursor"] = next_cursor
        body["groups"] = page_groups if _cursor_data is None else None
        # events was computed before this branch; keep it so activityTotal is non-zero.
        # The activity list itself is withheld (view=page clients don't receive it).
    elif view == "activity":
        # D2: apply eventType filter, then page with a seek cursor.
        _etf = _pp.get("event_type_filter")
        filtered_events = [e for e in events if _etf is None or e.get("type") in _etf]
        # Cursor: find start position in the filtered, sorted list.
        _acd = _pp.get("cursor_data")
        if _acd:
            _c_at = _acd["at"]
            _c_typ = _acd["typ"]
            _c_fid = _acd["fid"]
            _c_aid = _acd["aid"]
            _c_pos = _acd["pos"]
            act_start = next(
                (idx for idx, ev in enumerate(filtered_events)
                 if _event_after_cursor(ev, _c_at, _c_typ, _c_fid, _c_aid, _c_pos)),
                len(filtered_events),
            )
        else:
            act_start = 0
        _act_limit = _pp["limit"]
        act_page = filtered_events[act_start:act_start + _act_limit]
        act_has_more = act_start + _act_limit < len(filtered_events)
        if act_page and act_has_more:
            _alast = act_page[-1]
            act_next_cursor = _encode_activity_cursor(
                _alast.get("at") or "",
                _alast.get("type") or "",
                _alast.get("findingId") or "",
                _alast.get("actionId") or "",
                _alast.get("_pos", -1),
                _qhash,
            )
        else:
            act_next_cursor = None
        items, items_total = [], len(shown)
        body["nextCursor"] = act_next_cursor
        # body_activity, activityTotal, G7, neverRan and size-guard use the shared
        # tail below; no early return.
    else:
        items, items_total = (shown if view == "full" else []), len(shown)

    if view == "activity":
        body_activity = _strip_internal(act_page)
    elif view == "full":
        body_activity = _strip_internal(events[:MAX_ACTIVITY])
    else:
        body_activity = []

    # ── G7: resolve decider names, inject into items and events ──────────────
    # Names are resolved ONLY AFTER scoping AND ONLY FOR WHAT THE BODY CARRIES.
    # - summary: items=[], body_activity=[] → zero lookups (W3 fix)
    # - top:     items=[pending only], body_activity=[] → zero lookups (W3 fix)
    # - full:    items=all shown, body_activity=events[:MAX_ACTIVITY]
    # - activity: items=[], body_activity=act_page (stripped); page's decided events named.
    #
    # Subs collected in body-item order (dict.fromkeys, S1 fix) so the top of
    # the displayed list is named first, consistently across container restarts.
    _g7_subs_seq = []
    for _g7_item in items:
        _g7_dec = _g7_item.get("decision")
        if _g7_dec and _g7_dec.get("decidedByKind") in ("operator", "user"):
            _g7_raw = decisions.get(_g7_item.get("findingId", ""))
            if _g7_raw:
                _g7_id = (_g7_raw.get("decided_by") or {}).get("id")
                if isinstance(_g7_id, str):
                    _g7_subs_seq.append(_g7_id)
    for _g7_evt in body_activity:
        if _g7_evt.get("type") == "decided" and _g7_evt.get("decidedByKind") in ("operator", "user"):
            _g7_raw = decisions.get(_g7_evt.get("findingId", ""))
            if _g7_raw:
                _g7_id = (_g7_raw.get("decided_by") or {}).get("id")
                if isinstance(_g7_id, str):
                    _g7_subs_seq.append(_g7_id)
    _g7_subs = list(dict.fromkeys(s for s in _g7_subs_seq if s))  # M-b kind check above
    if _g7_subs:
        _g7_deadline = clock() + COGNITO_DEADLINE_S
        name_by_sub = _resolve_decider_names(_g7_subs, cognito, user_pool_id,
                                             deadline=_g7_deadline, clock=clock)
        # Patch decidedByName into item.decision fields.
        for item in items:
            dec_out = item.get("decision")
            if dec_out and dec_out.get("decidedByKind") in ("operator", "user"):
                raw_action = decisions.get(item.get("findingId", ""))
                if raw_action:
                    sub = (raw_action.get("decided_by") or {}).get("id")
                    dec_out["decidedByName"] = name_by_sub.get(sub) if isinstance(sub, str) else None
        # Patch decidedByName into activity 'decided' events.
        for event in body_activity:
            if event.get("type") == "decided" and event.get("decidedByKind") in ("operator", "user"):
                raw_action = decisions.get(event.get("findingId", ""))
                if raw_action:
                    sub = (raw_action.get("decided_by") or {}).get("id")
                    event["decidedByName"] = name_by_sub.get(sub) if isinstance(sub, str) else None

    body.update(items=items, itemsTotal=items_total, summary=_summary(shown),
                activity=body_activity,
                activityTotal=len(filtered_events) if view == "activity" else len(events))
    if not shown:
        states = {a["state"] for a in body["agents"]}
        if "unavailable" in states:
            return unavailable("runs_unreadable")
        if "never_ran" in states:
            body["queueState"] = "agent_never_ran"
        else:
            body["queueState"] = "empty"
    response = _resp(200, body)
    size = lambda_body_bytes(response["body"])
    if size > MAX_RESPONSE_BYTES:
        print(f"fi_action_queue: answer is {size} bytes as Lambda sends it; withheld")
        return unavailable("queue_incomplete")
    return response


def lambda_body_bytes(text: str) -> int:
    """Bytes `text` takes as the JSON string Lambda puts in its proxy response.

    `text` is json.dumps output (ASCII), so escaping adds one byte per `"` and `\\`,
    plus the two enclosing quotes; pinned against json.dumps by the tests.
    """
    return len(text) + text.count('"') + text.count("\\") + 2


def priority_of(severity: Any) -> str:
    """The overview's priority for an AVX severity (fiApiSources.ts `severityToPriority`)."""
    return _PRIORITY_OF_SEVERITY.get(severity.lower() if isinstance(severity, str) else "", "low")


def awaiting_decision(item: dict) -> bool:
    """An item the overview counts as waiting on a decision: a pending FI item of a known feature."""
    return (not item["informational"] and item["queueStatus"] == "pending"
            and item["feature"] in FEATURES)


def _numeric(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _summary(items: list) -> dict:
    by_status: dict = {}
    by_feature: dict = {}
    agent_ids: dict = {}
    pending_value = 0.0
    valued = False
    for i in items:
        by_status[i["queueStatus"]] = by_status.get(i["queueStatus"], 0) + 1
        feat = by_feature.setdefault(i["feature"], {
            "total": 0, "awaitingDecision": 0, "informational": 0,
            "awaiting": {"byPriority": {}, "operatorRequired": 0, "positiveValueUsd": 0,
                         "unvalued": 0, "agentIds": []}})
        feat["total"] += 1
        if i["informational"]:
            feat["informational"] += 1
        elif i["queueStatus"] == "pending":
            feat["awaitingDecision"] += 1
            value = (i["recommendedAction"] or {}).get("estimatedValueUsd")
            if isinstance(value, (int, float)):
                pending_value += value
                valued = True
            # The overview's Action Queue and Warranty tiles read these instead of the items
            # (D3 of overview-followup/brief.md in issue 2026-10-24-fi-queue-incomplete-carshare).
            awaiting = feat["awaiting"]
            cell = awaiting["byPriority"].setdefault(priority_of(i["severity"]), {"count": 0, "valueUsd": 0})
            cell["count"] += 1
            if _numeric(value):
                cell["valueUsd"] += value
                if value > 0:
                    awaiting["positiveValueUsd"] += value
            else:
                awaiting["unvalued"] += 1
            if i["operatorRequiredReason"]:
                awaiting["operatorRequired"] += 1
            agent_ids.setdefault(i["feature"], set()).add(i["agentId"])
    for feature, feat in by_feature.items():
        awaiting = feat["awaiting"]
        awaiting["positiveValueUsd"] = round(awaiting["positiveValueUsd"], 2)
        for cell in awaiting["byPriority"].values():
            cell["valueUsd"] = round(cell["valueUsd"], 2)
        awaiting["agentIds"] = sorted(agent_ids.get(feature, ()), key=lambda a: (a is None, a or ""))
    return {
        "total": len(items),
        "awaitingDecision": sum(f["awaitingDecision"] for f in by_feature.values()),
        "informational": sum(f["informational"] for f in by_feature.values()),
        "byStatus": by_status,
        "byFeature": by_feature,
        "pendingEstimatedValueUsd": round(pending_value, 2) if valued else None,
    }


# ── Approval rules: direct read ─────────────────────────────────────────────

def read_rules(caller: Caller, query: dict, tables: Optional[dict], now: Optional[datetime] = None) -> dict:
    now = now or datetime.now(timezone.utc)
    fleet_id = (query or {}).get("fleetId")
    if not isinstance(fleet_id, str) or not fleet_id.strip() or fleet_id.strip() == "all":
        return _err(400, "fleet_id_required")
    # fleetId is required above, so read_scope never lists every fleet here.
    fleets, denied = read_scope(caller, fleet_id, lambda: [])
    if denied:
        return denied
    fleet_id = fleets[0]
    body: dict = {
        "fleetId": fleet_id, "checkedAt": _iso(now), "rulesState": "data", "rules": [],
        "ruleableKinds": list(AUTO_APPROVABLE_KINDS),
        "neverAutoApproved": [{"actionKind": k, "guardrail": g, "reason": r} for k, g, r in NEVER_AUTO_APPROVED],
        "evaluator": None,
    }
    if tables is None:
        body.update(rulesState="unavailable", reason="rules_unreadable")
        return _resp(200, body)
    try:
        rows = _query_all(
            tables["rules_table"], _Budget(time.monotonic),
            KeyConditionExpression="#pk = :pk",
            ExpressionAttributeNames={"#pk": RULES_PK},
            ExpressionAttributeValues={":pk": fleet_id},
        )
    except _ReadFailed:
        body.update(rulesState="unavailable", reason="rules_unreadable")
        return _resp(200, body)
    rules = [public_rule(r) for r in rows if isinstance(r, dict) and r.get(RULES_PK) == fleet_id]
    body["rules"] = sorted(rules, key=lambda r: r["ruleId"] or "")
    body["rulesState"] = "data" if rules else "empty"
    body["evaluator"] = agent_runs(tables.get("runs_table"), ["agent-fi-evaluator"], now)[0]
    return _resp(200, body)


# ── AVX client (spec D6) ────────────────────────────────────────────────────

class AvxUnavailable(Exception):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects: urllib copies the Authorization header onto a redirect,
    which would hand the operator's token to whatever host the 3xx names."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


_OPENER = urllib.request.build_opener(_NoRedirect())
_open = _OPENER.open


def avx_base_url(environ: Any) -> Optional[str]:
    """AVX's REST API base, from the deploy-time `AVX_API_ENDPOINT`, or None."""
    value = (environ.get("AVX_API_ENDPOINT") or "").strip()
    if not value.startswith("https://") or any(c in value for c in "?#@ \t\r\n"):
        return None
    return value.rstrip("/")


def _path(*segments: str) -> str:
    return "/" + "/".join(urllib.parse.quote(s, safe="") for s in segments)


def call_avx(base_url: str, method: str, path: str, token: str, body: Any = None,
             opener: Callable = _open, timeout: float = AVX_TIMEOUT_SECONDS) -> tuple[int, Any]:
    """One request to AVX with the caller's own token. Raises AvxUnavailable on no answer.

    The token is never logged. The body is parsed as JSON, or None when absent or
    not JSON.
    """
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(
        base_url + path, data=data, method=method,
        headers={"Authorization": token, "Content-Type": "application/json"},
    )
    try:
        with opener(request, timeout=timeout) as response:
            status, raw = response.status, response.read(MAX_AVX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        status, raw = exc.code, exc.read(MAX_AVX_RESPONSE_BYTES + 1)
    except Exception as exc:  # noqa: BLE001 - timeout, DNS, TLS, connection
        print(f"fi_action_queue: AVX {method} failed ({type(exc).__name__})")
        raise AvxUnavailable() from None
    if len(raw) > MAX_AVX_RESPONSE_BYTES:
        return status, None
    try:
        return status, json.loads(raw) if raw else None
    except ValueError:
        return status, None


def bearer(headers: Any) -> Optional[str]:
    """The ID token the CMS authorizer verified, raw (no `Bearer ` prefix).

    The CMS frontend's `authFetch` sends `Bearer <token>`; its fetch interceptor
    sends the raw token. AVX's authorizer and handler accept the raw form, which
    is the form AVX's own live check used, so that is what is forwarded.
    """
    if not isinstance(headers, dict):
        return None
    raw = next((v for k, v in headers.items() if isinstance(k, str) and k.lower() == "authorization"), None)
    if not isinstance(raw, str):
        return None
    raw = raw.strip()
    if raw[:7].lower() == "bearer ":
        raw = raw[7:].strip()
    return raw or None


def _avx_error(status: int, body: Any) -> dict:
    """AVX's refusal, as the browser may see it: its status, its error code and nothing else."""
    if status >= 500:
        return _err(502, "avx_error", avxStatus=status)
    code = None
    action_id = None
    if isinstance(body, dict):
        for key in ("error", "code"):
            if isinstance(body.get(key), str) and _ERROR_CODE_RE.match(body[key]):
                code = body[key]
                break
        if code == "already_decided" and _valid_id(body.get("action_id")):
            action_id = body["action_id"]
    out: dict = {"avxStatus": status}
    if action_id:
        out["actionId"] = action_id
    return _err(status if 400 <= status < 500 else 502, code or "avx_refused", **out)


def _finding_fleet(finding: dict) -> Optional[str]:
    top = finding.get("fleet_id")
    if _str(top):
        return top
    scope = finding.get("scope") if isinstance(finding.get("scope"), dict) else {}
    return _str(scope.get("fleet_id"))


def _approve_booking(grounding: dict, token: str,
                     findings_table: Any, actions_table: Any,
                     now: datetime, base_url: str, opener: Callable,
                     caller: "Caller", started: float) -> dict:
    """Step 2 of a ground-and-book approve (spec D3): pair, then approve the booking.

    Never raises; never logs the token. Returns the `booking` dict D3 defines.
    """
    _not_booked = _booking_not_made

    # ── Step 2a: query findings by VIN (all pages) ───────────────────────────
    vin = grounding.get("vin")
    if not (isinstance(vin, str) and vin):
        return _not_booked("no_booking_item")  # pair_booking's answer; nothing to query
    try:
        candidates: list = []
        kw: dict = {
            "IndexName": "by_vin",
            "KeyConditionExpression": "#pk = :pk",
            "ExpressionAttributeNames": {"#pk": "vin"},
            "ExpressionAttributeValues": {":pk": vin},
        }
        for _ in range(MAX_PAGES):
            resp = findings_table.query(**kw)
            candidates.extend(resp.get("Items") or [])
            last = resp.get("LastEvaluatedKey")
            if not last:
                break
            kw["ExclusiveStartKey"] = last
        else:  # backstop reached: a partial list could pair the wrong booking
            raise _ReadFailed("queue_incomplete")
    except Exception:  # noqa: BLE001
        return _not_booked("booking_lookup_failed")

    # ── Step 2b: read actions for candidates' decision ids ───────────────────
    try:
        _now_iso = _iso(now)
        # Only fleet-health bookings can pair, so only their decisions are read.
        cand_fids = [
            c["finding_id"] for c in candidates
            if isinstance(c, dict) and isinstance(c.get("finding_id"), str)
            and c.get("agent_id") == "agent-fi-fleet-health"
            and isinstance(c.get("recommended_action"), dict)
            and c["recommended_action"].get("action_kind") == "book_fleet_service"
        ]
        actions_map: dict = {}
        for fid in cand_fids:
            did = decision_id(fid)
            if did in actions_map:
                continue
            row = actions_table.get_item(Key={"action_id": did}, ConsistentRead=True).get("Item")
            if isinstance(row, dict) and row.get("decision") in _DECISIONS:
                actions_map[did] = row
    except Exception:  # noqa: BLE001
        return _not_booked("booking_lookup_failed")

    # ── Step 2c: pair ────────────────────────────────────────────────────────
    try:
        booking_finding, pair_reason = _ground_book().pair_booking(grounding, candidates, actions_map, _now_iso)
    except Exception:  # noqa: BLE001
        return _not_booked("booking_lookup_failed")

    if pair_reason is not None:
        bk_fid = booking_finding["finding_id"] if isinstance(booking_finding, dict) else None
        dec = None
        if pair_reason == "already_decided" and bk_fid is not None:
            existing = actions_map.get(decision_id(bk_fid))
            if existing is not None:
                dec = public_action(existing, caller.sub)
        return _not_booked(pair_reason, bk_fid, dec)

    bk_fid = booking_finding["finding_id"]

    # ── Check 1 on the booking's own fleet (security review 6.2 A1). pair_booking already
    # requires the grounding's fleet and AVX re-checks the token; this makes CMS's gate explicit
    # on the second AVX call too. A refusal here means the pairing crossed fleets, so it is
    # logged on its own line (ids only) as well as the decide() not-booked line.
    if _write_fleet_check(caller, _finding_fleet(booking_finding)) is not None:
        print(f"fi_ground_book: booking fleet check refused "
              f"bookingFindingId={bk_fid if _valid_id(bk_fid) else None}")
        return _not_booked("booking_refused", bk_fid)

    # ── Step 2d: approve the booking via AVX. Anything raised from here on is
    # "unconfirmed": AVX may already have recorded the Action (decisions.md, Group 1).
    try:
        return _book_paired(booking_finding, bk_fid, token, now, base_url, opener, caller, started)
    except Exception:  # noqa: BLE001
        return _not_booked("booking_unconfirmed", bk_fid)


def _booking_not_made(reason: str, fid: Optional[str] = None, dec: Any = None) -> dict:
    return {"status": "not_booked", "reason": reason, "findingId": fid, "decision": dec, "item": None}


def _book_paired(booking_finding: dict, bk_fid: str, token: str, now: datetime,
                 base_url: str, opener: Callable, caller: "Caller", started: float) -> dict:
    """The AVX approve of the paired booking and its D3 answer (may raise; the caller catches)."""
    bk_rec = booking_finding.get("recommended_action") if isinstance(
        booking_finding.get("recommended_action"), dict) else {}
    bk_params = bk_rec.get("parameters") if isinstance(bk_rec.get("parameters"), dict) else {}
    avx_body = {
        "action_kind": "book_fleet_service",
        "target_system": "dms",
        "parameters": _plain(bk_params),
    }
    try:
        bk_status, bk_resp = call_avx(base_url, "POST",
                                      _path("findings", bk_fid, "approve"),
                                      token, avx_body, opener,
                                      timeout=max(1.0, BOOKING_DEADLINE_S - (_clock() - started)))
    except Exception:  # noqa: BLE001 - AvxUnavailable or anything else: AVX may have recorded it
        return _booking_not_made("booking_unconfirmed", bk_fid)

    if 200 <= bk_status < 300:
        if not isinstance(bk_resp, dict) or bk_resp.get("finding_id") not in (None, bk_fid):
            return _booking_not_made("booking_unconfirmed", bk_fid)
        action_status = bk_resp.get("status")
        decision_out = public_action(bk_resp, caller.sub)
        if action_status in _BOOKED_STATUSES:
            return {"status": "booked", "reason": None, "findingId": bk_fid,
                    "decision": decision_out,
                    "item": queue_item(booking_finding, bk_resp, now, caller.sub)}
        if action_status == "pending_execution":
            return _booking_not_made("booking_unconfirmed", bk_fid, decision_out)
        return _booking_not_made("booking_failed", bk_fid, decision_out)

    # 4xx / 5xx
    if 400 <= bk_status < 500:
        reason = "booking_refused"
        if bk_status == 409 and isinstance(bk_resp, dict):
            code = bk_resp.get("error") or bk_resp.get("code")
            if code == "already_decided":
                reason = "already_decided"
    else:
        reason = "booking_unconfirmed"
    return _booking_not_made(reason, bk_fid)



def decide(caller: Caller, verb: str, finding_id: str, raw_body: Any, headers: Any,
           findings_table: Any, base_url: Optional[str], opener: Callable = _open,
           now: Optional[datetime] = None, actions_table: Any = None) -> dict:
    """POST .../actions/{findingId}/approve|decline: check 1, then AVX with the caller's token."""
    started = _clock()  # ground-and-book: the booking call gets the time left (D3)
    now = now or datetime.now(timezone.utc)
    if caller.read_only or not (caller.groups & WRITE_GROUPS):
        return _err(403, "read_only")
    if not _valid_id(finding_id):
        return _err(400, "invalid_finding_id")
    try:
        body = json.loads(raw_body) if raw_body else {}
    except (TypeError, ValueError):
        return _err(400, "invalid_json")
    if not isinstance(body, dict):
        return _err(400, "invalid_body")

    if findings_table is None:
        return _err(503, "queue_unreadable")
    try:
        finding = findings_table.get_item(Key={"finding_id": finding_id}, ConsistentRead=True).get("Item")
    except Exception as exc:  # noqa: BLE001
        print(f"fi_action_queue: finding read failed ({type(exc).__name__})")
        return _err(503, "queue_unreadable")

    # Check 1 (contract § 11). A scoped caller gets the same 403 for a Finding
    # that does not exist as for another fleet's, so the route cannot probe ids.
    if not isinstance(finding, dict) or finding.get("finding_id") != finding_id:
        return _err(404 if caller.unscoped else 403, "not_found" if caller.unscoped else "fleet_not_in_scope")
    fleet_id = _finding_fleet(finding)
    if not fleet_id:
        return _err(403, "fleet_not_in_scope")
    denied = _write_fleet_check(caller, fleet_id)
    if denied:
        return denied
    rec = finding.get("recommended_action")
    if not isinstance(rec, dict) or not _str(rec.get("action_kind")):
        return _err(400, "not_a_queue_item")

    book_flag = False  # set to True in the approve branch when bookService=true is valid
    if verb == "approve":
        unexpected = set(body) - {"parameters", "bookService"}
        params = body.get("parameters", rec.get("parameters") if isinstance(rec.get("parameters"), dict) else {})
        if unexpected or not isinstance(params, dict):
            return _err(400, "invalid_body")
        # bookService must be a JSON boolean; anything else (str, int, None, …) is 400.
        _book_raw = body.get("bookService", False)
        if "bookService" in body and not isinstance(_book_raw, bool):
            return _err(400, "invalid_body")
        book_flag = _book_raw is True
        # bookService is only accepted on a fleet-health ground_vehicle Finding.
        if book_flag and not (
            finding.get("agent_id") == "agent-fi-fleet-health"
            and rec.get("action_kind") == "ground_vehicle"
        ):
            return _err(400, "invalid_body")
        if len(json.dumps(_plain(params))) > MAX_PARAMETERS_BYTES:
            return _err(400, "parameters_too_large")
        avx_body = {"action_kind": rec["action_kind"], "target_system": rec.get("target_system"),
                    "parameters": _plain(params)}
    else:
        unexpected = set(body) - {"reason"}
        reason = body.get("reason")
        if unexpected or (reason is not None and (not isinstance(reason, str) or len(reason) > MAX_DECLINE_REASON)):
            return _err(400, "invalid_body")
        avx_body = {"reason": reason} if reason else {}

    if not base_url:
        return _err(503, "approvals_unavailable")
    token = bearer(headers)
    if not token:
        return _err(401, "no_token")
    try:
        status, avx_resp = call_avx(base_url, "POST", _path("findings", finding_id, verb), token,
                                    avx_body, opener)
    except AvxUnavailable:
        return _err(504, "avx_unreachable")
    if 200 <= status < 300:
        if not isinstance(avx_resp, dict) or avx_resp.get("finding_id") not in (None, finding_id):
            return _err(502, "avx_bad_response")
        ground_out: dict = {"decision": public_action(avx_resp, caller.sub),
                            "item": queue_item(finding, avx_resp, now, caller.sub)}
        if verb == "approve" and book_flag:
            # Spec D3 step 2 (amended after review cycle 1): never book a car that wasn't grounded.
            # The isinstance check keeps an off-schema status (a list or dict) from raising here,
            # outside every try, and turning a grounding AVX answered 2xx into a 500.
            g_status = avx_resp.get("status")
            if isinstance(g_status, str) and g_status in GROUNDING_MADE_STATUSES:
                booking = _approve_booking(
                    finding, token, findings_table, actions_table,
                    now, base_url, opener, caller, started,
                )
            else:
                booking = _booking_not_made("grounding_not_made")
            if booking.get("status") != "booked":
                _bk_fid = booking.get("findingId")
                print(f"fi_ground_book: booking not made reason={booking.get('reason')} "
                      f"groundingFindingId={finding_id} "
                      f"bookingFindingId={_bk_fid if _valid_id(_bk_fid) else None}")
            ground_out["booking"] = booking
        return _resp(200, ground_out)
    return _avx_error(status, avx_resp)


def write_rule(caller: Caller, method: str, fleet_id: str, rule_id: str, raw_body: Any,
               headers: Any, base_url: Optional[str], opener: Callable = _open) -> dict:
    """PUT/DELETE .../approval-rules/{fleetId}/{ruleId}: check 1, then AVX with the caller's token."""
    if not _valid_id(fleet_id) or not _valid_id(rule_id):
        return _err(400, "invalid_id")
    denied = _write_fleet_check(caller, fleet_id, membership_required=True)
    if denied:
        return denied
    avx_body = None
    if method == "PUT":
        try:
            body = json.loads(raw_body) if raw_body else {}
        except (TypeError, ValueError):
            return _err(400, "invalid_json")
        if not isinstance(body, dict) or set(body) - {"actionKind", "enabled", "limit"}:
            return _err(400, "invalid_body")
        avx_body = {}
        if "actionKind" in body:
            if not isinstance(body["actionKind"], str):
                return _err(400, "invalid_body")
            avx_body["action_kind"] = body["actionKind"]
        if "enabled" in body:
            if not isinstance(body["enabled"], bool):
                return _err(400, "invalid_body")
            avx_body["enabled"] = body["enabled"]
        if "limit" in body:
            if isinstance(body["limit"], bool) or not isinstance(body["limit"], (int, float)):
                return _err(400, "invalid_body")
            avx_body["limit"] = body["limit"]
    if not base_url:
        return _err(503, "approvals_unavailable")
    token = bearer(headers)
    if not token:
        return _err(401, "no_token")
    try:
        status, avx_resp = call_avx(base_url, method, _path("approval-rules", "fleet", fleet_id, rule_id),
                                    token, avx_body, opener)
    except AvxUnavailable:
        return _err(504, "avx_unreachable")
    if method == "DELETE" and status == 204:
        return _resp(204)
    if 200 <= status < 300:
        if not isinstance(avx_resp, dict):
            return _err(502, "avx_bad_response")
        return _resp(200, {"rule": public_rule(avx_resp)})
    return _avx_error(status, avx_resp)


# ── Dispatch ────────────────────────────────────────────────────────────────

def route(method: str, path: str, query: Any, raw_body: Any, headers: Any, caller: Caller,
          dynamodb: Any, environ: Any, opener: Callable = _open,
          now: Optional[datetime] = None, clock: Callable[[], float] = time.monotonic,
          cognito: Any = None) -> dict:
    """Serve every path under PATH_PREFIXES. Unknown sub-paths are a 404."""
    names = table_names(environ)
    tables = None
    if names is not None:
        tables = {
            "findings_table": dynamodb.Table(names["findings"]),
            "actions_table": dynamodb.Table(names["actions"]),
            "runs_table": dynamodb.Table(names["runs"]),
            "rules_table": dynamodb.Table(names["rules"]),
        }
    parts = [p for p in path.split("/") if p]
    # ['api', 'v1', 'fleet-intelligence', <collection>, ...]
    rest = parts[4:]
    collection = parts[3] if len(parts) > 3 else ""
    query = query if isinstance(query, dict) else {}

    if collection == "actions":
        if not rest and method == "GET":
            fleets_table_name = (environ.get("FLEETS_TABLE_NAME") or "").strip()
            fleets_table = dynamodb.Table(fleets_table_name) if fleets_table_name else None
            # Fresh Table objects per fleet, made in this thread (boto3 resources are not
            # thread-safe); see _parallel_fleet_reads.
            fleet_factory = (
                _resource_table_factory(dynamodb, names["findings"], names["actions"])
                if names is not None else None
            )
            # G7: inject Cognito client for decider name resolution.
            user_pool_id = (environ.get("USER_POOL_ID") or "").strip()
            return read_queue(caller, query, tables, fleets_table, now, clock, fleet_factory,
                              cognito=cognito, user_pool_id=user_pool_id)
        if len(rest) == 2 and rest[1] in ("approve", "decline") and method == "POST":
            return decide(caller, rest[1], rest[0], raw_body, headers,
                          tables["findings_table"] if tables else None,
                          avx_base_url(environ), opener, now,
                          actions_table=tables["actions_table"] if tables else None)
    if collection == "approval-rules":
        if not rest and method == "GET":
            return read_rules(caller, query, tables, now)
        if len(rest) == 2 and method in ("PUT", "DELETE"):
            return write_rule(caller, method, rest[0], rest[1], raw_body, headers,
                              avx_base_url(environ), opener)
    return _err(404, "not_found")
