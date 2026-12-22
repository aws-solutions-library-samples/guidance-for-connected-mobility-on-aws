# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""CMS proxy to the carmaker's connectivity platform.

Spec: ``2026-10-26-fleet-connectivity-panel`` (D1, D2, D5, D6 CMS side).

The vehicle page's Connectivity panel reads one route:

  * ``GET /api/v1/vehicles/{vehicleId}/connectivity``

This module owns everything that happens between the CMS fleet-scope guard
and the response body: VIN validation (read from the stored row, never the
request), a 3 s SigV4-signed GET to the carmaker's connectivity platform
(``execute-api``), a value-by-value re-projection of the platform's answer
to a key set CMS controls, and the error-mapping to the five response
shapes in spec D5.

Fleet ownership is CMS's alone, so the ROUTE's fleet-scope guard is this
module's only gate: a scoped caller who may not see the vehicle gets a
403 with body key set exactly ``{"error"}`` and the platform is never
called (``2026-10-26-fleet-connectivity-panel/decisions.md`` Q3). This
module is reached only after that guard has passed.

Attributes:
    PLATFORM_PATH: the path format on the platform; the handler builds
        ``{url}{PLATFORM_PATH.format(vin=...)}`` and signs that exact URL.
    CREDENTIALS: callable returning botocore frozen credentials; replaced
        by tests. Raises ``ValueError`` when the running process has no
        credentials to sign with (never silently unsigned — an unsigned
        execute-api GET would land at a different error path and hide the
        misconfiguration).
    HTTP: callable ``(method, url, headers, timeout) -> (status, bytes)``;
        replaced by tests. The default implementation uses urllib with
        redirects explicitly disabled (D1): the signed Host header is
        valid only for the signed URL.
"""
from __future__ import annotations

import json
import logging
import re
import urllib.error
import urllib.request
from typing import Any, Callable, Mapping, Optional, Tuple
from urllib.parse import quote

log = logging.getLogger(__name__)

# ── Public shape ─────────────────────────────────────────────────────────────

#: The path on the carmaker's connectivity platform (D6).
PLATFORM_PATH = "/fleet/v1/vehicles/{vin}/connectivity"

#: Per-request timeout. D1: 3 s so a slow platform cannot hold the CMS request.
_TIMEOUT_S = 3

# ── VIN and URL shapes ───────────────────────────────────────────────────────

# ISO 3779: 17 characters, alphabet A-H, J-N, P, R-Z, 0-9 (no I, O, Q).
_VIN_RE = re.compile(r"^[A-HJ-NPR-Z0-9]{17}$")

# The platform URL must be an ``execute-api`` host; the stack synth guard
# refuses anything else, but the module validates independently so a
# wrongly-configured env var cannot route a signed request anywhere else.
# Group 1 is the region, used to scope the SigV4 signature to the host.
_PLATFORM_URL_RE = re.compile(
    r"^https://[a-z0-9]{1,32}\.execute-api\."
    r"([a-z]{2}(?:-[a-z]+)+-[0-9])\.amazonaws\.com"
    r"/[A-Za-z0-9_-]+/?$"
)

# ── Pinned enum values (spec D3, D6) ─────────────────────────────────────────

_CONNECTION_STATES = frozenset({"connected", "degraded", "unreachable"})
_NETWORKS = frozenset({"cellular", "satellite"})
_CAUSE_CODES = frozenset({
    "coverage_gap", "carrier_incident", "line_inactive", "none_recorded",
})
_RESTRICTION_KINDS = frozenset({"theft_tracking_only"})
_PLAN_STATUSES = frozenset({"active", "lapsed"})

_UNAVAILABLE_502: Tuple[int, dict] = (502, {"error": "connectivity_unavailable"})


# ── Configuration ────────────────────────────────────────────────────────────

def platform_url(environ: Mapping[str, str]) -> Optional[str]:
    """Return the configured platform URL, or None when the stage is not configured.

    Stripping whitespace and treating empty as absent means a stage ships
    with the env var unset (stack sees no ``connectivityPlatformUrl`` context)
    AND a stage that passes a blank value both answer "configured: false"
    without a platform call.
    """
    v = (environ.get("CONNECTIVITY_PLATFORM_URL") or "").strip()
    return v or None


# ── Credentials and HTTP (replaced in tests) ─────────────────────────────────

def _default_credentials() -> Any:
    """Return the running role's frozen credentials.

    Raises ``ValueError`` (converted to a 502 by the handler) when no
    credentials are discoverable — Lambda in production always provides
    them through its execution role.
    """
    import botocore.session  # noqa: PLC0415

    creds = botocore.session.get_session().get_credentials()
    if creds is None:
        raise ValueError(
            "MissingAwsCredentials: no credentials to sign execute-api with"
        )
    return creds.get_frozen_credentials()


def _default_http(
    method: str, url: str, headers: Mapping[str, str], timeout: int,
) -> Tuple[int, bytes]:
    """Perform the HTTP call with redirects explicitly disabled (D1).

    The default opener is built with only an ``HTTPSHandler`` and no
    ``HTTPRedirectHandler``: a redirect raises ``HTTPError`` whose
    ``.code`` is the 3xx, mapped by the handler to "unavailable".
    """
    request = urllib.request.Request(url, method=method, headers=dict(headers))
    opener = urllib.request.build_opener(urllib.request.HTTPSHandler())
    try:
        with opener.open(request, timeout=timeout) as resp:
            status = getattr(resp, "status", None) or resp.getcode()
            return int(status), resp.read()
    except urllib.error.HTTPError as e:
        try:
            body = e.read() or b""
        except Exception:  # noqa: BLE001
            body = b""
        return int(e.code), body


#: Replaced in tests via ``patch.object(connectivity_platform, 'CREDENTIALS', ...)``.
CREDENTIALS: Callable[[], Any] = _default_credentials
#: Replaced in tests via ``patch.object(connectivity_platform, 'HTTP', ...)``.
HTTP: Callable[[str, str, Mapping[str, str], int], Tuple[int, bytes]] = _default_http


# ── Internals ────────────────────────────────────────────────────────────────

def _is_valid_vin(value: Any) -> bool:
    """ISO-3779 shape check: a 17-char VIN uses no I, O or Q."""
    return isinstance(value, str) and bool(_VIN_RE.match(value))


def _region_from_url(url: str) -> Optional[str]:
    """Region to sign for; derived from the host so a request is only ever
    signed for the API it is sent to.

    The regex ends with ``/?$``, so the trailing slash is optional — no
    normalisation needed.
    """
    match = _PLATFORM_URL_RE.match(url)
    return match.group(1) if match else None


def _sigv4_headers(url: str, region: str) -> dict:
    """SigV4-signed headers for a GET to ``url``, scoped to ``region``.

    Imported lazily so the test suite can collect without botocore
    initialising the credential chain.
    """
    from botocore.auth import SigV4Auth  # noqa: PLC0415
    from botocore.awsrequest import AWSRequest  # noqa: PLC0415

    credentials = CREDENTIALS()
    request = AWSRequest(method="GET", url=url, headers={})
    SigV4Auth(credentials, "execute-api", region).add_auth(request)
    return dict(request.headers.items())


def _project_connection(value: Any) -> Optional[dict]:
    if not isinstance(value, dict):
        return None
    state = value.get("state")
    network = value.get("network")
    generation = value.get("generation")
    market_name = value.get("market_name")
    if state not in _CONNECTION_STATES:
        return None
    if network not in _NETWORKS:
        return None
    if generation is not None and not isinstance(generation, str):
        return None
    if not isinstance(market_name, str):
        return None
    return {
        "state": state,
        "network": network,
        "generation": generation,
        "marketName": market_name,
    }


def _project_cause(value: Any) -> Tuple[bool, Optional[dict]]:
    """Return ``(True, cause|None)`` for a well-formed cause (or absent), else ``(False, _)``."""
    if value is None:
        return True, None
    if not isinstance(value, dict):
        return False, None
    code = value.get("code")
    since = value.get("since")
    if code not in _CAUSE_CODES:
        return False, None
    if since is not None and not isinstance(since, str):
        return False, None
    return True, {"code": code, "since": since}


def _project_restriction(value: Any) -> Tuple[bool, Optional[dict]]:
    if value is None:
        return True, None
    if not isinstance(value, dict):
        return False, None
    kind = value.get("kind")
    since = value.get("since")
    if kind not in _RESTRICTION_KINDS:
        return False, None
    if since is not None and not isinstance(since, str):
        return False, None
    return True, {"kind": kind, "since": since}


def _project_plan(value: Any) -> Optional[dict]:
    if not isinstance(value, dict):
        return None
    name = value.get("name")
    status = value.get("status")
    paid = value.get("paid_services")
    renews = value.get("renews_on")
    if not isinstance(name, str):
        return None
    if status not in _PLAN_STATUSES:
        return None
    if not isinstance(paid, bool):
        return None
    if renews is not None and not isinstance(renews, str):
        return None
    return {
        "name": name,
        "status": status,
        "paidServices": paid,
        "renewsOn": renews,
    }


def _project_data(value: Any) -> Optional[dict]:
    if not isinstance(value, dict):
        return None
    cycle = value.get("cycle_start")
    used = value.get("used_mb")
    allow = value.get("allowance_mb")
    if not isinstance(cycle, str):
        return None
    # Reject bool here: bool is a subtype of int in Python, and True/False
    # usedMb is a shape error, not an acceptable zero.
    if isinstance(used, bool) or not isinstance(used, (int, float)):
        return None
    if allow is not None and (isinstance(allow, bool)
                              or not isinstance(allow, (int, float))):
        return None
    return {
        "cycleStart": cycle,
        "usedMb": used,
        "allowanceMb": allow,
    }


def _project(body: Any, expected_vin: str) -> Optional[dict]:
    """Re-project a 200 platform body into the CMS D6 shape.

    Returns ``None`` on any shape/enum error or a VIN mismatch — the
    handler maps that to 502 "unavailable" rather than passing a partial
    panel through to the UI (spec D2: fail closed, never a partial panel).
    Extra keys the platform might carry are dropped by construction: the
    projection builds the response field by field.
    """
    if not isinstance(body, dict):
        return None
    if body.get("vin") != expected_vin:
        return None
    connection = _project_connection(body.get("connection"))
    if connection is None:
        return None
    ok, cause = _project_cause(body.get("cause"))
    if not ok:
        return None
    ok, restriction = _project_restriction(body.get("restriction"))
    if not ok:
        return None
    plan = _project_plan(body.get("plan"))
    if plan is None:
        return None
    data = _project_data(body.get("data"))
    if data is None:
        return None
    return {
        "configured": True,
        "enrolled": True,
        "connection": connection,
        "cause": cause,
        "restriction": restriction,
        "plan": plan,
        "data": data,
    }


# ── Public entry point ───────────────────────────────────────────────────────

def read_for_vehicle(url: str, vin: Any) -> Tuple[int, dict]:
    """Fetch the carmaker's connectivity platform for one vehicle.

    Returns ``(status_code, body_dict)`` ready to be JSON-encoded.

    Response map (spec D5 CMS side):

      * ``vin`` is not a valid 17-char ISO 3779 string → 200 ``{configured:
        true, enrolled: false}``.  The platform is NOT called with an
        invalid VIN.
      * Platform URL has no recognisable region → 502 (configured but we
        cannot sign the request).
      * Platform returns 404 → 200 ``{configured: true, enrolled: false}``
        (the vehicle is not a fleet car on this platform).
      * Platform returns 2xx with a well-shaped body for ``vin`` → 200
        with the re-projected CMS D6 body.
      * Platform returns 3xx (no redirects), 4xx-other, 5xx, times out,
        returns malformed JSON, or returns a body whose shape, enums or
        VIN disagree with the request → 502 ``{error:
        "connectivity_unavailable"}``.
    """
    if not _is_valid_vin(vin):
        return 200, {"configured": True, "enrolled": False}

    region = _region_from_url(url)
    if region is None:
        log.warning("connectivity_platform: platform URL has no region shape")
        return _UNAVAILABLE_502

    endpoint = (
        url.rstrip("/")
        + PLATFORM_PATH.format(vin=quote(vin, safe=""))
    )

    try:
        headers = _sigv4_headers(endpoint, region)
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "connectivity_platform: SigV4 signing failed (%s)",
            type(exc).__name__,
        )
        return _UNAVAILABLE_502

    try:
        status, body_bytes = HTTP("GET", endpoint, headers, _TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "connectivity_platform: HTTP failed (%s)", type(exc).__name__,
        )
        return _UNAVAILABLE_502

    if status == 404:
        return 200, {"configured": True, "enrolled": False}
    if not (200 <= int(status) < 300):
        log.warning("connectivity_platform: platform %s", status)
        return _UNAVAILABLE_502

    try:
        body = json.loads(body_bytes or b"{}")
    except Exception:  # noqa: BLE001
        log.warning("connectivity_platform: malformed JSON")
        return _UNAVAILABLE_502

    projected = _project(body, vin)
    if projected is None:
        log.warning("connectivity_platform: response projection refused")
        return _UNAVAILABLE_502
    return 200, projected
