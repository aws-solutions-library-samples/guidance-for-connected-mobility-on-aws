# SPDX-License-Identifier: Apache-2.0
"""OTA API Lambda: API Gateway (REST, shared Cognito authorizer) -> route dispatch.

Every mutating route:
    1. builds the Actor from ``requestContext.authorizer.claims``
    2. checks the route's Cognito group (or the SiL runner scope for ``/sil/...`` routes)
    3. logs one JSON line ``{"event": "ota_mutation", "route": ..., "actor_sub": ...}``
    4. calls transitions/signing, which enforce state with conditional writes
Refusals map to 403 (identity/group/scope), 409 (state, approval, signing) and 400 (input).

Dependencies are created lazily; tests set ``_deps`` to an OtaDeps of fakes before calling handler().
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import time
from decimal import Decimal

from services.ota import (approvals, catalog, cohort, control, listing, rc_events, recall_link, release_objects,
                          signing, sil, transitions)
from services.ota.approvals import (
    ELIGIBLE_APPROVER_GROUPS,
    OTA_CAMPAIGN_OPERATOR,
    SW_RELEASE_MANAGER,
    Actor,
    OtaRefused,
)
from services.ota.deps import OtaDeps

log = logging.getLogger(__name__)
log.setLevel(logging.INFO)

P = "/api/v1/ota"
RUNNER = "SIL_RUNNER_SCOPE"  # marker in place of a group set: route accepts the runner scope only

# (method, resource template, groups allowed). Order is not significant.
MUTATING_ROUTES: list[tuple[str, str, object]] = [
    ("POST", f"{P}/catalog/packages/{{packageId}}/versions", frozenset({SW_RELEASE_MANAGER})),
    ("POST", f"{P}/catalog/packages/{{packageId}}/versions/{{version}}/finalize", frozenset({SW_RELEASE_MANAGER})),
    ("POST", f"{P}/bundles", frozenset({SW_RELEASE_MANAGER})),
    ("POST", f"{P}/bundles/{{bundleId}}/versions/{{version}}/publish", frozenset({SW_RELEASE_MANAGER})),
    ("POST", f"{P}/bundles/{{bundleId}}/versions/{{version}}/promotion-request", frozenset({SW_RELEASE_MANAGER})),
    ("POST", f"{P}/bundles/{{bundleId}}/versions/{{version}}/promotion-approval", ELIGIBLE_APPROVER_GROUPS),
    ("POST", f"{P}/sil/results", RUNNER),
    ("POST", f"{P}/sil/campaigns", RUNNER),
    ("POST", f"{P}/sil/campaign-status", RUNNER),
    ("POST", f"{P}/sil/bench-car", RUNNER),
    ("POST", f"{P}/campaigns", frozenset({OTA_CAMPAIGN_OPERATOR})),
    ("PATCH", f"{P}/campaigns/{{campaignId}}", frozenset({OTA_CAMPAIGN_OPERATOR})),
    ("POST", f"{P}/campaigns/{{campaignId}}/start-request", frozenset({OTA_CAMPAIGN_OPERATOR})),
    ("POST", f"{P}/campaigns/{{campaignId}}/start-approval", ELIGIBLE_APPROVER_GROUPS),
    ("POST", f"{P}/campaigns/{{campaignId}}/halt", frozenset({OTA_CAMPAIGN_OPERATOR})),
    ("POST", f"{P}/campaigns/{{campaignId}}/resume", frozenset({OTA_CAMPAIGN_OPERATOR})),
    ("POST", f"{P}/campaigns/{{campaignId}}/resume-request", frozenset({OTA_CAMPAIGN_OPERATOR})),
    ("POST", f"{P}/campaigns/{{campaignId}}/resume-approval", ELIGIBLE_APPROVER_GROUPS),
    ("POST", f"{P}/campaigns/{{campaignId}}/waves/{{wave}}/extension-request", frozenset({OTA_CAMPAIGN_OPERATOR})),
    ("POST", f"{P}/campaigns/{{campaignId}}/waves/{{wave}}/extension-approval", ELIGIBLE_APPROVER_GROUPS),
    ("POST", f"{P}/campaigns/{{campaignId}}/cancel", frozenset({OTA_CAMPAIGN_OPERATOR})),
]

READ_ROUTES: list[tuple[str, str]] = [
    ("GET", f"{P}/catalog/packages"),
    ("GET", f"{P}/bundles"),
    ("GET", f"{P}/campaigns"),
    ("GET", f"{P}/campaigns/{{campaignId}}"),
    ("GET", f"{P}/campaigns/{{campaignId}}/rollout"),
    ("GET", f"{P}/campaigns/{{campaignId}}/waves/{{wave}}/rollout"),
    ("GET", f"{P}/campaigns/{{campaignId}}/vehicles/{{vin}}"),
    ("GET", f"{P}/vehicles/{{vin}}/software-history"),
]

_deps: OtaDeps | None = None

# Read routes are open to the OTA personas only (the runner scope is refused, S17).
READ_GROUPS = ELIGIBLE_APPROVER_GROUPS

# Refusal codes that mean "bad input" (400); every other OtaRefused that is not Forbidden is a state,
# approval or signing refusal (409).
_INPUT_CODES = frozenset({"INVALID_BODY", "INVALID_ID", "INVALID_CHANNEL", "NOT_RC", "INVALID_VERSION",
                          "INVALID_WAVE", "INVALID_WINDOW", "INVALID_VINS", "INVALID_TTL", "NOT_BENCH_VIN",
                          "INVALID_PATH", "COHORT_REGION_UNSUPPORTED", "INVALID_COHORT", "INVALID_WAVES",
                          "INVALID_VIN", "INVALID_REASON", "CONTENT_TOO_LARGE", "INVALID_RULES",
                          "COHORT_MODEL_MISMATCH"})
_HEADERS = {"Content-Type": "application/json", "Cache-Control": "no-store"}


class _BadRequest(OtaRefused):
    pass


class _Unauthenticated(Exception):
    pass


def _split(value, sep: str | None) -> frozenset[str]:
    if isinstance(value, (list, tuple)):
        return frozenset(str(v) for v in value if v)
    if not isinstance(value, str):
        return frozenset()
    return frozenset(p.strip() for p in value.split(sep) if p.strip())


def actor_from_event(event: dict) -> Actor:
    """Build the Actor from authorizer claims: ``sub``, ``cognito:groups`` (comma-separated),
    ``identities`` (JSON string, ``[].userId``), ``scope`` (space-separated), ``client_id``,
    ``token_use`` and ``username``. Runner routes then check ``approvals.is_runner`` against
    ``OtaDeps.runner_client_id`` (D31)."""
    claims = ((event or {}).get("requestContext") or {}).get("authorizer") or {}
    claims = claims.get("claims") if isinstance(claims, dict) else None
    if not isinstance(claims, dict):
        raise _Unauthenticated("no authorizer claims")
    sub = claims.get("sub")
    if not isinstance(sub, str) or not sub:
        raise _Unauthenticated("no sub claim")
    federated: set[str] = set()
    identities = claims.get("identities")
    if isinstance(identities, str) and identities:
        try:
            identities = json.loads(identities)
        except ValueError:
            identities = []
    if isinstance(identities, dict):
        identities = [identities]
    for ident in identities if isinstance(identities, list) else []:
        if isinstance(ident, dict) and isinstance(ident.get("userId"), str) and ident["userId"]:
            federated.add(ident["userId"])

    def _opt(name: str) -> str | None:
        v = claims.get(name)
        return v if isinstance(v, str) and v else None

    admin_group = admin_group_setting(os.environ)
    token_groups = _split(claims.get("cognito:groups"), ",")
    return Actor(sub=sub, groups=ota_roles(token_groups, admin_group), token_groups=token_groups,
                 federated_ids=frozenset(federated), admin_group=admin_group or approvals.PLATFORM_ADMIN,
                 scopes=_split(claims.get("scope"), None), client_id=_opt("client_id"),
                 token_use=_opt("token_use"), username=_opt("username"), audience=_opt("aud"))


def admin_group_setting(env) -> str | None:
    """Security g7a c1 W1: the Cognito group that holds the OTA platform-admin role, env ``OTA_ADMIN_GROUP``.

    Absent or empty is ``platform-admin`` (D34 as built). A value that isn't one valid group name, or that names an
    OTA persona group or a main_api-assignable CMS role other than ``platform-admin``, gives no one the role
    (``None``): a broken setting fails closed, never open."""
    value = env.get("OTA_ADMIN_GROUP")
    if value is None or value == "":
        return approvals.PLATFORM_ADMIN
    if (not isinstance(value, str) or not re.fullmatch(approvals.OTA_ADMIN_GROUP_PATTERN, value)
            or value in (approvals.SW_RELEASE_MANAGER, approvals.OTA_CAMPAIGN_OPERATOR)
            or (value in approvals.CMS_ASSIGNABLE_GROUPS and value != approvals.PLATFORM_ADMIN)):
        return None
    return value


def ota_roles(groups: frozenset[str], admin_group: str | None) -> frozenset[str]:
    """The caller's Cognito groups as OTA roles: the configured admin group becomes PLATFORM_ADMIN, and the literal
    ``platform-admin`` group confers nothing unless it is the configured group. Other groups pass through."""
    roles = set(groups) - {approvals.PLATFORM_ADMIN}
    if admin_group is not None and admin_group in groups:
        roles.add(approvals.PLATFORM_ADMIN)
    return frozenset(roles)


def handler(event: dict, context) -> dict:
    """Lambda entry point, dispatched by event shape (one function and role, D27):

    * ``httpMethod`` present: API Gateway proxy route, returns ``{"statusCode", "headers", "body"}``
    * ``eventSource == "aws:kafka"``: the ``ota-control`` mapping (``control.control_handler``)
    * ``{"otaJob": "late-joiners"}``: the 15-minute schedule (``control.late_joiner_job``)

    Anything else raises, so an event-source batch of an unexpected shape is never acknowledged."""
    if isinstance(event, dict) and "httpMethod" in event:
        return _api_handler(event)
    if control.is_kafka_event(event):
        return control.control_handler(_get_deps(), event)
    if control.is_late_joiner_job(event):
        return control.late_joiner_job(_get_deps())
    raise ValueError("OTA API: unrecognised event shape")


def _api_handler(event: dict) -> dict:
    method = (event or {}).get("httpMethod")
    resource = (event or {}).get("resource")
    route = f"{method} {resource}"
    mutating = _MUTATING.get((method, resource))
    reading = (method, resource) in _READ
    if mutating is None and not reading:
        return _resp(404, {"error": "NOT_FOUND", "message": "no such OTA route"})
    try:
        actor = actor_from_event(event)
    except _Unauthenticated as e:
        if mutating is not None:
            _audit(route, None, "unauthenticated", 401, "UNAUTHENTICATED")
        return _resp(401, {"error": "UNAUTHENTICATED", "message": str(e)})

    if reading:
        return _read(event, route, actor)

    groups, fn = mutating
    deps = None
    try:
        # Identity, group and scope are checked before any dependency, table or signer is touched.
        if groups == RUNNER:
            approvals.require_runner_scope(actor, _runner_client_id())
        else:
            approvals.require_user_token(actor)
            approvals.require_user_client(actor, _user_client_id())
            approvals.require_group(actor, groups)
        body = _body(event)
        params = (event or {}).get("pathParameters") or {}
        if not isinstance(params, dict):
            raise _BadRequest("INVALID_PATH", "path parameters are malformed")
        deps = _get_deps()
        result = fn(deps, actor, params, body)
    except approvals.Forbidden as e:
        _audit(route, actor, "forbidden", 403, e.code)
        return _resp(403, {"error": e.code, "message": str(e)})
    except OtaRefused as e:
        status = 400 if e.code in _INPUT_CODES else 409
        _audit(route, actor, "refused", status, e.code)
        return _resp(status, {"error": e.code, "message": str(e)})
    except Exception:
        _audit(route, actor, "error", 500, "INTERNAL")
        log.exception("ota api route failed: %s", route)
        return _resp(500, {"error": "INTERNAL", "message": "internal error"})
    status = 201 if route in _CREATED_ROUTES else 200
    _audit(route, actor, "ok", status, None,
           self_approved=isinstance(result, dict) and result.get("selfApproved") is True)
    return _resp(status, result)


# ── Route dispatch ───────────────────────────────────────────────────────────


def _param(params: dict, name: str) -> str:
    v = params.get(name)
    if not isinstance(v, str) or not v:
        raise _BadRequest("INVALID_PATH", f"missing path parameter {name}")
    return v


def _wave(params: dict) -> int:
    v = _param(params, "wave")
    if not v.isascii() or not v.isdigit() or int(v) < 1:
        raise _BadRequest("INVALID_WAVE", "wave must be a positive integer")
    return int(v)


def _channel(body: dict) -> str:
    # Passed through exactly; publish_rc refuses anything but "DEV"/"QA" (no case folding, D31).
    return body.get("channel")


def _int_field(body: dict, name: str) -> int:
    v = body.get(name)
    if not isinstance(v, int) or isinstance(v, bool):
        raise _BadRequest("INVALID_BODY", f"{name} must be an integer")
    return v


_ROUTE_FNS = {
    ("POST", f"{P}/catalog/packages/{{packageId}}/versions"):
        lambda d, a, p, b: catalog.register_version(d, a, _param(p, "packageId"), b.get("version"), b),
    ("POST", f"{P}/catalog/packages/{{packageId}}/versions/{{version}}/finalize"):
        lambda d, a, p, b: catalog.finalize_version(d, a, _param(p, "packageId"), _param(p, "version"), b),
    ("POST", f"{P}/bundles"):
        lambda d, a, p, b: transitions.create_bundle_draft(d, a, b),
    ("POST", f"{P}/bundles/{{bundleId}}/versions/{{version}}/publish"):
        lambda d, a, p, b: transitions.publish_rc(d, a, _param(p, "bundleId"), _param(p, "version"), _channel(b)),
    ("POST", f"{P}/bundles/{{bundleId}}/versions/{{version}}/promotion-request"):
        lambda d, a, p, b: transitions.request_promotion(d, a, _param(p, "bundleId"), _param(p, "version")),
    ("POST", f"{P}/bundles/{{bundleId}}/versions/{{version}}/promotion-approval"):
        lambda d, a, p, b: transitions.approve_promotion(d, a, _param(p, "bundleId"), _param(p, "version")),
    ("POST", f"{P}/sil/results"):
        lambda d, a, p, b: sil.record_sil_result(d, a, b),
    ("POST", f"{P}/sil/campaigns"):
        lambda d, a, p, b: sil.create_bench_campaign(d, a, b),
    ("POST", f"{P}/sil/campaign-status"):
        lambda d, a, p, b: sil.get_sil_campaign_status(d, a, b),
    ("POST", f"{P}/sil/bench-car"):
        lambda d, a, p, b: sil.bench_car_action(d, a, b),
    ("POST", f"{P}/campaigns"):
        lambda d, a, p, b: transitions.create_campaign(d, a, b),
    ("PATCH", f"{P}/campaigns/{{campaignId}}"):
        lambda d, a, p, b: transitions.update_campaign(d, a, _param(p, "campaignId"), b),
    ("POST", f"{P}/campaigns/{{campaignId}}/start-request"):
        lambda d, a, p, b: transitions.request_start(d, a, _param(p, "campaignId")),
    ("POST", f"{P}/campaigns/{{campaignId}}/start-approval"):
        lambda d, a, p, b: transitions.approve_start(d, a, _param(p, "campaignId")),
    ("POST", f"{P}/campaigns/{{campaignId}}/halt"):
        lambda d, a, p, b: transitions.halt_campaign(d, a, _param(p, "campaignId"), b.get("wave"), b.get("reason")),
    ("POST", f"{P}/campaigns/{{campaignId}}/resume"):
        lambda d, a, p, b: transitions.resume_campaign(d, a, _param(p, "campaignId")),
    ("POST", f"{P}/campaigns/{{campaignId}}/resume-request"):
        lambda d, a, p, b: transitions.request_resume(d, a, _param(p, "campaignId")),
    ("POST", f"{P}/campaigns/{{campaignId}}/resume-approval"):
        lambda d, a, p, b: transitions.approve_resume(d, a, _param(p, "campaignId")),
    ("POST", f"{P}/campaigns/{{campaignId}}/waves/{{wave}}/extension-request"):
        lambda d, a, p, b: signing.request_extension(d, a, _param(p, "campaignId"), _wave(p),
                                                     _int_field(b, "newNotAfterMs")),
    ("POST", f"{P}/campaigns/{{campaignId}}/waves/{{wave}}/extension-approval"):
        lambda d, a, p, b: signing.approve_extension(d, a, _param(p, "campaignId"), _wave(p)),
    ("POST", f"{P}/campaigns/{{campaignId}}/cancel"):
        lambda d, a, p, b: transitions.cancel_campaign(d, a, _param(p, "campaignId")),
}
_MUTATING = {(m, r): (g, _ROUTE_FNS[(m, r)]) for m, r, g in MUTATING_ROUTES}
_READ = frozenset(READ_ROUTES)
_CREATED_ROUTES = frozenset({f"POST {P}/catalog/packages/{{packageId}}/versions", f"POST {P}/bundles",
                             f"POST {P}/sil/results", f"POST {P}/sil/campaigns", f"POST {P}/campaigns"})


# ── Reads ────────────────────────────────────────────────────────────────────


def _read(event: dict, route: str, actor: Actor) -> dict:
    try:
        approvals.require_user_token(actor)
        approvals.require_user_client(actor, _user_client_id())
        approvals.require_group(actor, READ_GROUPS)
        params = (event or {}).get("pathParameters") or {}
        if not isinstance(params, dict):
            raise _BadRequest("INVALID_PATH", "path parameters are malformed")
        deps = _get_deps()
        method_resource = route.split(" ", 1)
        resource = method_resource[1]
        if resource == f"{P}/catalog/packages":
            result = listing.list_catalog(deps)
        elif resource == f"{P}/bundles":
            result = listing.list_bundles(deps)
        elif resource == f"{P}/campaigns":
            query = (event or {}).get("queryStringParameters") or {}
            if not isinstance(query, dict):
                raise _BadRequest("INVALID_PATH", "query parameters are malformed")
            result = listing.list_campaigns(deps, query.get("softwareCampaignId"))
        elif resource == f"{P}/campaigns/{{campaignId}}":
            result = listing.get_campaign(deps, _id(params, "campaignId"))
            if result is None:
                return _resp(404, {"error": "NOT_FOUND", "message": "no such campaign"})
        elif resource == f"{P}/campaigns/{{campaignId}}/rollout":
            result = _rollout(deps, _id(params, "campaignId"), None)
        elif resource == f"{P}/campaigns/{{campaignId}}/waves/{{wave}}/rollout":
            result = _rollout(deps, _id(params, "campaignId"), _wave(params))
        elif resource == f"{P}/campaigns/{{campaignId}}/vehicles/{{vin}}":
            cid, vin = _id(params, "campaignId"), _id(params, "vin")
            item = deps.vehicle_status.get_item(Key={"vin": vin, "campaignId": cid}).get("Item")
            if not item:
                return _resp(404, {"error": "NOT_FOUND", "message": "no status for this vehicle and campaign"})
            result = item
        else:
            vin = _id(params, "vin")
            result = {"vin": vin, "items": _query_all(deps.vehicle_status, KeyConditionExpression="#k = :k",
                                                       ExpressionAttributeNames={"#k": "vin"},
                                                       ExpressionAttributeValues={":k": vin})}
    except approvals.Forbidden as e:
        return _resp(403, {"error": e.code, "message": str(e)})
    except OtaRefused as e:
        return _resp(400 if e.code in _INPUT_CODES else 409, {"error": e.code, "message": str(e)})
    except Exception:
        log.exception("ota api read failed: %s", route)
        return _resp(500, {"error": "INTERNAL", "message": "internal error"})
    return _resp(200, result)


def _id(params: dict, name: str) -> str:
    return approvals.check_ascii_id(_param(params, name), name)


def _rollout(deps: OtaDeps, campaign_id: str, wave: int | None) -> dict:
    campaign = deps.campaigns.get_item(Key={"campaignId": campaign_id}).get("Item")
    if not campaign:
        raise transitions.TransitionRefused("NOT_FOUND", f"campaign {campaign_id} not found")
    rows = _query_all(deps.vehicle_status, IndexName="campaignId-index", KeyConditionExpression="#k = :k",
                      ExpressionAttributeNames={"#k": "campaignId"}, ExpressionAttributeValues={":k": campaign_id})
    if wave is not None:
        rows = [r for r in rows if _as_int(r.get("wave")) == wave]
    counts: dict[str, int] = {}
    for r in rows:
        counts[str(r.get("state"))] = counts.get(str(r.get("state")), 0) + 1
    summary = {k: campaign.get(k) for k in ("campaignId", "status", "channel", "bundleId", "bundleVersion",
                                            "waves", "haltHistory", "expiresAtMs") if k in campaign}
    return {"campaign": summary, "wave": wave, "counts": counts, "vehicles": rows}


def _query_all(table, **kwargs) -> list[dict]:
    """Every page of a query (follows ``LastEvaluatedKey``)."""
    items: list[dict] = []
    while True:
        page = table.query(**kwargs)
        items.extend(page.get("Items") or [])
        last = page.get("LastEvaluatedKey")
        if not last:
            return items
        kwargs["ExclusiveStartKey"] = last


def _as_int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


# ── Plumbing ─────────────────────────────────────────────────────────────────


def _body(event: dict) -> dict:
    raw = (event or {}).get("body")
    if raw is None or raw == "":
        return {}
    if (event or {}).get("isBase64Encoded"):
        try:
            raw = base64.b64decode(raw, validate=True).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            raise _BadRequest("INVALID_BODY", "body is not valid base64 UTF-8") from None
    try:
        body = json.loads(raw)
    except (TypeError, ValueError):
        raise _BadRequest("INVALID_BODY", "body is not valid JSON") from None
    if not isinstance(body, dict):
        raise _BadRequest("INVALID_BODY", "body must be a JSON object")
    return body


SELF_APPROVED_METRIC = "SelfApproved"
"""EMF metric (namespace ``control.METRIC_NAMESPACE``, no dimensions) counting self-approvals; OtaStack alarms on it
(``ota_stack.SELF_APPROVED_METRIC``; a test keeps them equal)."""


def _audit(route: str, actor: Actor | None, outcome: str, status: int, code: str | None, *,
           self_approved: bool = False) -> None:
    """One ``ota_mutation`` line per mutating call; ``self_approved`` is True when a platform admin approved their own
    request (D34). A self-approval also prints one EMF line counting ``SelfApproved`` (security g7a c1 S1 / c3 S3), the
    second look D34's single-operator flow otherwise lacks."""
    log.info(json.dumps({"event": "ota_mutation", "route": route, "actor_sub": actor.sub if actor else None,
                         "client_id": actor.client_id if actor else None, "outcome": outcome,
                         "status": status, "code": code, "self_approved": self_approved}, sort_keys=True))
    if self_approved is True:
        # stdout, not the logger: CloudWatch extracts EMF only from a line that is the JSON object alone.
        print(json.dumps({
            "_aws": {"Timestamp": int(time.time() * 1000),
                     "CloudWatchMetrics": [{"Namespace": control.METRIC_NAMESPACE, "Dimensions": [[]],
                                            "Metrics": [{"Name": SELF_APPROVED_METRIC, "Unit": "Count"}]}]},
            SELF_APPROVED_METRIC: 1, "event": "ota_self_approved", "route": route,
            "actor_sub": actor.sub if actor else None, "status": status}, sort_keys=True))


def _json_default(v):
    if isinstance(v, (bytes, bytearray)):
        return base64.b64encode(bytes(v)).decode("ascii")
    if isinstance(v, Decimal):
        return int(v) if v == v.to_integral_value() else float(v)
    if isinstance(v, (set, frozenset)):
        return sorted(v)
    raise TypeError(f"not JSON serializable: {type(v).__name__}")


def admin_self_approval_setting(env) -> bool:
    """D34: ``OTA_ADMIN_SELF_APPROVAL`` is on only when exactly ``"true"``; absent or anything else is off."""
    return env.get("OTA_ADMIN_SELF_APPROVAL") == "true"


def _resp(status: int, body) -> dict:
    headers = dict(_HEADERS)
    origin = os.environ.get("OTA_CORS_ALLOWED_ORIGIN", "")
    if origin:
        # The CS portal's origin only (D19, D32): one fixed value, never echoed from the request.
        headers["Access-Control-Allow-Origin"] = origin
        headers["Vary"] = "Origin"
    return {"statusCode": status, "headers": headers, "body": json.dumps(body, default=_json_default)}


def _runner_client_id() -> str:
    """The configured runner client id (D31); from the deps when built, else from the environment, so the
    runner check needs no table or signer."""
    if _deps is not None:
        return _deps.runner_client_id
    return os.environ.get("OTA_RUNNER_CLIENT_ID", "")


def _user_client_id() -> str:
    """The configured CS portal app client id (security g7a c3 S1); from the deps when built, else from the
    environment, so the client check needs no table or signer."""
    if _deps is not None:
        return _deps.user_client_id
    return os.environ.get("OTA_USER_CLIENT_ID", "")


def _get_deps() -> OtaDeps:
    global _deps
    if _deps is None:
        _deps = _production_deps()
    return _deps


def kms_sign(kms, key_id: str, message: bytes) -> bytes:
    """KMS ``Sign`` (ECDSA_SHA_256) over SHA-256(*message*) with ``MessageType=DIGEST``: a RAW message is limited
    to 4,096 bytes and a manifest with range digests exceeds it. The signature verifies over the raw bytes, as the
    car checks it (ECDSA hashes once either way)."""
    return kms.sign(KeyId=key_id, Message=hashlib.sha256(message).digest(), MessageType="DIGEST",
                    SigningAlgorithm="ECDSA_SHA_256")["Signature"]


KMS_KEY_ARN = re.compile(r"arn:aws[a-z-]*:kms:[a-z0-9-]+:\d{12}:key/[A-Za-z0-9-]+")


def same_kms_key(a: str, b: str) -> bool:
    """Whether two KMS key references name the same key: equal strings, or a key ARN and its bare key ID (the part
    after ``key/``). Aliases are not resolved; the stack passes key ARNs."""
    def key_id(ref: str) -> str:
        ref = ref.strip()
        return ref.split(":key/", 1)[1] if ":key/" in ref else ref
    return key_id(a).lower() == key_id(b).lower()


def artifact_host(bucket: str, region: str) -> str:
    """Virtual-hosted S3 host the car fetches artifacts from and the manifest signs as ``artifactHost``."""
    if not bucket or not region:
        raise RuntimeError("artifact host needs the bucket and the region")
    return f"{bucket}.s3.{region}.amazonaws.com"


def _production_deps() -> OtaDeps:
    """Build the AWS-backed dependencies from environment variables (never at import).

    ``OTA_CATALOG_TABLE``, ``OTA_BUNDLES_TABLE``, ``OTA_CAMPAIGNS_TABLE``, ``OTA_VEHICLE_STATUS_TABLE``,
    ``OTA_SIGNING_KEY_ID`` (release key: manifests, headers), ``OTA_AUTHORIZATION_KEY_ID`` (wave authorizations; must
    name a different key than ``OTA_SIGNING_KEY_ID``, C1.2), ``OTA_ARTIFACT_BUCKET``, ``OTA_ASSIGNMENTS_BUCKET``, ``OTA_RUNNER_CLIENT_ID``,
    ``OTA_BENCH_THING_GROUP``, ``OTA_GATE_CONFIG`` (JSON), ``OTA_CONTROL_TOPIC``, ``OTA_MSK_BOOTSTRAP``
    (comma-separated brokers), ``OTA_VEHICLES_TABLE`` (the vehicle registry the cohort is resolved from) and
    ``OTA_RECALL_INDEX_BUCKET`` / ``OTA_RECALL_INDEX_KEY`` / ``OTA_RECALL_INDEX_REGION`` (the FI recall campaign
    index create_campaign checks a recall link against, D-223b).
    A missing variable raises before anything runs. ``OTA_USER_CLIENT_ID`` (the CS portal app client, security g7a
    c3 S1) is read separately and may be absent: then every user route refuses ``WRONG_CLIENT``, while the runner
    routes, the ``ota-control`` mapping and the late-joiner job keep working (a code-only deploy without the stack's
    new env key degrades only the routes it guards). ``OTA_EVENT_BUS_NAME`` (the OTA event bus, ``rc_events``) is
    optional too: absent, a QA publish logs ``ota_rc_event skipped NO_EVENT_BUS`` and emits nothing.
    ``OTA_LKS_STATE_TEMPLATES_TABLE``, ``OTA_LKS_VEHICLE_STATE_TABLE``, ``OTA_COMMANDS_TABLE`` and
    ``OTA_LKS_SETTINGS_JSON`` build the SiL bench car (``_bench_car``); with any missing, ``bench_car`` is None.
    """
    import boto3  # noqa: PLC0415  (lazy: tests never build AWS clients)

    env = {k: os.environ.get(k, "") for k in (
        "OTA_CATALOG_TABLE", "OTA_BUNDLES_TABLE", "OTA_CAMPAIGNS_TABLE", "OTA_VEHICLE_STATUS_TABLE",
        "OTA_SIGNING_KEY_ID", "OTA_AUTHORIZATION_KEY_ID", "OTA_ARTIFACT_BUCKET", "OTA_ASSIGNMENTS_BUCKET",
        "OTA_RUNNER_CLIENT_ID", "OTA_BENCH_THING_GROUP", "OTA_GATE_CONFIG", "OTA_CONTROL_TOPIC", "OTA_MSK_BOOTSTRAP",
        "OTA_VEHICLES_TABLE", "OTA_RECALL_INDEX_BUCKET", "OTA_RECALL_INDEX_KEY", "OTA_RECALL_INDEX_REGION")}
    missing = sorted(k for k, v in env.items() if not v)
    if missing:
        raise RuntimeError(f"OTA API is missing configuration: {', '.join(missing)}")
    for name in ("OTA_SIGNING_KEY_ID", "OTA_AUTHORIZATION_KEY_ID"):
        if not KMS_KEY_ARN.fullmatch(env[name]):
            # An alias or bare ID would let same_kms_key miss that both name one key (security p261 c1 S2).
            raise RuntimeError(f"OTA API configuration: {name} must be a KMS key ARN (arn:…:kms:…:key/<id>)")
    if same_kms_key(env["OTA_SIGNING_KEY_ID"], env["OTA_AUTHORIZATION_KEY_ID"]):
        raise RuntimeError("OTA API configuration: OTA_SIGNING_KEY_ID and OTA_AUTHORIZATION_KEY_ID name the same key "
                           "(manifests and wave authorizations need different keys, C1.2)")
    gate_config = json.loads(env["OTA_GATE_CONFIG"])
    from services.ota.control_publisher import MskPublisher  # noqa: PLC0415  (lazy, like boto3)
    region = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION", "")
    control = MskPublisher(env["OTA_CONTROL_TOPIC"], env["OTA_MSK_BOOTSTRAP"], region)
    ddb, kms, s3, iot = (boto3.resource("dynamodb"), boto3.client("kms"), boto3.client("s3"),
                         boto3.client("iot"))
    # The recall index sits in FI's Athena results bucket, in the ADP region (us-east-1), not this Lambda's.
    recall_s3 = boto3.client("s3", region_name=env["OTA_RECALL_INDEX_REGION"])

    class _KmsSigner:
        def __init__(self, key_id: str):
            self._key_id = key_id

        def sign(self, message: bytes) -> bytes:
            return kms_sign(kms, self._key_id, message)

    def _bench_members() -> set[str]:
        out: set[str] = set()
        for page in iot.get_paginator("list_things_in_thing_group").paginate(
                thingGroupName=env["OTA_BENCH_THING_GROUP"]):
            out.update(page.get("things") or [])
        return out

    def _presign(key: str, sha256_hex: str) -> dict:
        checksum = base64.b64encode(bytes.fromhex(sha256_hex)).decode("ascii")
        url = s3.generate_presigned_url("put_object", ExpiresIn=900, Params={
            "Bucket": env["OTA_ARTIFACT_BUCKET"], "Key": key, "ChecksumSHA256": checksum})
        return {"url": url, "headers": {"x-amz-checksum-sha256": checksum}}

    def _read_artifact(key: str):
        body = s3.get_object(Bucket=env["OTA_ARTIFACT_BUCKET"], Key=key)["Body"]
        yield from body.iter_chunks(chunk_size=1024 * 1024)

    return OtaDeps(
        catalog=ddb.Table(env["OTA_CATALOG_TABLE"]), bundles=ddb.Table(env["OTA_BUNDLES_TABLE"]),
        campaigns=ddb.Table(env["OTA_CAMPAIGNS_TABLE"]), vehicle_status=ddb.Table(env["OTA_VEHICLE_STATUS_TABLE"]),
        signer=_KmsSigner(env["OTA_SIGNING_KEY_ID"]),
        authorization_signer=_KmsSigner(env["OTA_AUTHORIZATION_KEY_ID"]), control=control, assignments=cohort.S3Assignments(s3, env["OTA_ASSIGNMENTS_BUCKET"]),
        gate_config=gate_config,
        runner_client_id=env["OTA_RUNNER_CLIENT_ID"], bench_thing_members=_bench_members,
        now_ms=lambda: int(time.time() * 1000), presign_upload=_presign,
        artifact_host=artifact_host(env["OTA_ARTIFACT_BUCKET"], region), read_artifact=_read_artifact,
        put_object_once=release_objects.s3_put_object_once(s3, env["OTA_ARTIFACT_BUCKET"]),
        cohort_source=cohort.DynamoCohortSource(ddb.Table(env["OTA_VEHICLES_TABLE"])),
        read_recall_index=recall_link.s3_index_reader(recall_s3, env["OTA_RECALL_INDEX_BUCKET"],
                                                      env["OTA_RECALL_INDEX_KEY"]),
        # D34: read from os.environ, not the required-config dict above, which doesn't list it (the setting
        # was never seen, so self-approval was always off; issue 2026-12-14-ota-admin-self-approval-never-on).
        admin_self_approval=admin_self_approval_setting(os.environ), user_client_id=os.environ.get("OTA_USER_CLIENT_ID", ""),
        release_events=(rc_events.eventbridge_putter(boto3.client("events"), os.environ["OTA_EVENT_BUS_NAME"])
                        if os.environ.get("OTA_EVENT_BUS_NAME") else None),
        bench_car=_bench_car(ddb, ddb.Table(env["OTA_VEHICLES_TABLE"]), os.environ, boto3))


_BENCH_CAR_ENV = ("OTA_LKS_STATE_TEMPLATES_TABLE", "OTA_LKS_VEHICLE_STATE_TABLE", "OTA_COMMANDS_TABLE",
                  "OTA_LKS_SETTINGS_JSON")


def _bench_car(ddb, vehicles, environ, boto3):
    """The SiL bench car (issue 2026-12-16-ota-sil-bench-car-d8), or None when any of ``_BENCH_CAR_ENV`` is missing
    or empty: then bench campaign creates and ``/sil/bench-car`` refuse NO_BENCH_CAR, and every other route works."""
    env = {k: environ.get(k, "") for k in _BENCH_CAR_ENV}
    if not all(env.values()):
        return None
    from services.ota.bench_car import DynamoBenchCar  # noqa: PLC0415
    return DynamoBenchCar(vehicles, ddb.Table(env["OTA_LKS_STATE_TEMPLATES_TABLE"]),
                          ddb.Table(env["OTA_LKS_VEHICLE_STATE_TABLE"]), ddb.Table(env["OTA_COMMANDS_TABLE"]),
                          boto3.client("iot-data"), json.loads(env["OTA_LKS_SETTINGS_JSON"]))

