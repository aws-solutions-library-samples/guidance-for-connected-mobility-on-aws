"""
Fleet-scope authorization for /api/v1/fleet-intelligence/* routes.

Fixes issues/2026-09-25-fleet-intelligence-routes-trust-caller-fleet-id/.

Pattern: services/connectors/oem1/_lib/fleet_membership.py (parse_fleet_ids) +
the small `_parse_groups` helper every OEM1 admin handler wraps around it (see
services/connectors/oem1/admin_preflight/handler.py:_parse_groups). Both are
duplicated here so the FI Lambda's asset — `Code.from_asset("../services/
fleet_intelligence")` in deployment/stacks/ui_stack.py:2765 — stays
self-contained. This is the same discipline every OEM1 admin lambda already
follows: each carries its own copy of `_lib/fleet_membership.py` inside its
build asset (see `deployment/stacks/.build/oem1_lambdas/*/_lib/`).

Group semantics — aligned with
`modules/cms_ui/source/frontend/src/auth/useUserRole.ts`, which is this repo's
source of truth for CMS group → capability mapping:

    platform-admin  → cross-fleet.
    fleet-viewer    → cross-fleet READ. Documented `UNSCOPED global-read role
                      in main_api` (useUserRole.ts:16). Never writes: the POST
                      routes authorize with `authorize_fleet_write`, which
                      refuses it (issues/2026-10-05-fi-pm-schedule-write-admits-
                      read-only-roles; until then they used the read rule, which
                      let a fleet-viewer create and complete PM schedules on any
                      fleet — the earlier claim here, that a fleet-viewer holds no
                      `custom:fleetIds` so the POST routes refuse it, was false).
    fleet-operator  → scoped by `custom:fleetIds`.
    fleet-guest     → scoped by `custom:fleetIds` (useUserRole.ts:18).
    dispatcher      → scoped by `custom:fleetIds` (a read-only monitoring
                      persona; useUserRole.ts:23).
    anything else   → 403 on every FI route.

Trust of `custom:fleetIds` on this pool: `WriteAttributes` on the CMS user
pool client is `[email, name]` (deployment/stacks/ui_stack.py:1435, verified
empirically 2026-08-10 per stacks/test_client_write_attributes.py), so custom
attributes are NOT self-writable via user access tokens. `docs/identity-and-
standing-contract.md § "CMS obligation"` records this attestation. The
CVX-side `FLEET_IDS_CLAIM_TRUSTED` env-var gate exists because CVX cannot
assert this from its own repo about CMS's pool — on this side of the boundary
the claim is trusted directly, the same way every OEM1 admin handler already
trusts it. If a future edit adds a custom attribute to `WriteAttributes`, the
test at stacks/test_client_write_attributes.py fails and this file's trust
assumption breaks — that gate is deliberate, not accidental.
"""
import os


# Cognito groups that get cross-fleet READ on the FI surface.
_CROSS_FLEET_GROUPS = frozenset({"platform-admin", "fleet-viewer"})

# Cognito groups that get READ only for fleets in their `custom:fleetIds`.
_SCOPED_FLEET_GROUPS = frozenset({"fleet-operator", "fleet-guest", "dispatcher"})

# Cognito groups that may write (main_api's `_MAIN_API_WRITE_GROUPS`).
_WRITE_GROUPS = frozenset({"platform-admin", "fleet-operator"})


def parse_groups(claims):
    """Parse `cognito:groups` — handles bare, bracket, and list forms.

    Cognito emits this claim in three shapes depending on the token type and
    integration path:
      - bare CSV       : ``"platform-admin,fleet-viewer"``
      - Python-repr'd  : ``"[platform-admin, fleet-viewer]"``
      - actual list    : ``["platform-admin", "fleet-viewer"]``

    Copied verbatim from
    services/connectors/oem1/admin_preflight/handler.py:_parse_groups so a
    tightening on either side surfaces as a diff in both.
    """
    raw = claims.get("cognito:groups", "")
    if isinstance(raw, list):
        return [str(g).strip() for g in raw if str(g).strip()]
    s = str(raw).strip()
    if s.startswith("[") and s.endswith("]"):
        s = s[1:-1]
    return [g.strip() for g in s.split(",") if g.strip()] if s else []


def parse_fleet_ids(claims):
    """Set of fleetIds from `custom:fleetIds`.

    The live encoding on the CMS staging pool is CSV — measured 2026-09-23,
    e.g. ``'flt-meridian-range-001,FLEET-DEMO-PUBLIC'`` — so the primary path
    is a comma split. List tolerance mirrors `parse_groups` above because
    Cognito emits some multi-value claims as JSON arrays through the API
    Gateway authorizer.

    Mirrors
    ``services/connectors/oem1/_lib/fleet_membership.py:parse_fleet_ids`` with
    the extra list-shape tolerance.
    """
    raw = claims.get("custom:fleetIds", "")
    if isinstance(raw, list):
        raw = ",".join(str(x) for x in raw)
    return {f.strip() for f in str(raw).split(",") if f.strip()}


def authorize_fleet_scope(claims, requested_fleet_id):
    """Return ``(allowed: bool, reason: str)``.

    ``requested_fleet_id`` is a normalised fleetId or None. None means
    portal-wide — either an absent ``fleetId`` param or the frontend's
    "All my fleets" sentinel (`__all__`) already resolved to None by the
    caller (see `index._fleet_scope`).

    Rules:
      - A cross-fleet group (platform-admin / fleet-viewer) is allowed
        regardless of ``requested_fleet_id``.
      - A scoped group (fleet-operator / fleet-guest / dispatcher) is
        allowed only when ``requested_fleet_id`` is not None AND it is
        present in the caller's ``custom:fleetIds``. A portal-wide request
        from a scoped caller is DENIED — the frontend must send a specific
        fleetId. See summary.md for the follow-on note on the fleet picker
        defaulting to `__all__`.
      - Anyone else is DENIED.

    The "reason" strings are for logging/tests — they must not appear in
    the response body (see index._authorize_or_403).
    """
    groups = parse_groups(claims)
    if any(g in _CROSS_FLEET_GROUPS for g in groups):
        return True, "cross-fleet group"
    if any(g in _SCOPED_FLEET_GROUPS for g in groups):
        if requested_fleet_id is None:
            return False, "portal-wide access requires a cross-fleet group"
        if requested_fleet_id in parse_fleet_ids(claims):
            return True, "fleet member"
        return False, "not a member of requested fleet"
    return False, "no fleet-scoped group"


def has_write_standing(claims):
    """True when the caller may write at all: main_api's rule.

    Only platform-admin and fleet-operator write, and fleet-viewer without
    fleet-operator keeps even a platform-admin read-only (main_api `is_read_only`,
    issue 2026-10-05-read-only-role-gap; the CMS UI's `canWrite` is the same).
    fleet-guest, dispatcher and every other group never write.
    """
    groups = set(parse_groups(claims))
    if "fleet-viewer" in groups and "fleet-operator" not in groups:
        return False
    return bool(groups & _WRITE_GROUPS)


def authorize_fleet_write(claims, fleet_id):
    """Return ``(allowed: bool, reason: str)`` for a write on ``fleet_id``.

    issues/2026-10-05-fi-pm-schedule-write-admits-read-only-roles. Write standing
    (`has_write_standing`), then: platform-admin on any fleet; fleet-operator only on
    a fleet in its ``custom:fleetIds``. ``fleet_id`` None is allowed for
    platform-admin only, so a create without a fleetId reaches the handler's own 400.
    The read rule (`authorize_fleet_scope`) must not be used for writes: it admits
    every cross-fleet group, including the read-only fleet-viewer.
    """
    if not has_write_standing(claims):
        return False, "read-only caller"
    groups = set(parse_groups(claims))
    if "platform-admin" in groups:
        return True, "platform-admin"
    if fleet_id is not None and fleet_id in parse_fleet_ids(claims):
        return True, "fleet-operator of the fleet"
    return False, "not an operator of the fleet"


# --------------------------------------------------------------------------- #
# CS portal client pin (prompt 302; issue 2026-12-15-cs-portal-backends-aud-pin)
#
# The maker grants below exist for the Connected Services portal. Since p295 the
# portal signs in through its own Federate-only app client, so a maker grant is
# honoured only for an ID token issued to that client (``aud``), as OTA's
# ``is_user_client``. The client id comes from env ``CS_PORTAL_CLIENT_ID``
# (UIStack), never the token; empty or unset refuses (fail closed).
# --------------------------------------------------------------------------- #
def cs_portal_client_id():
    """The CS portal app client id from deployment config (``""`` when unset)."""
    return os.environ.get("CS_PORTAL_CLIENT_ID", "")


def is_cs_portal_token(claims, client_id) -> bool:
    """True only for an ID token issued to the CS portal's app client (prompt 302; OTA's ``is_user_client``).
    *client_id* comes from env ``CS_PORTAL_CLIENT_ID`` (deployment config), never the token. Empty -> False."""
    if not isinstance(client_id, str) or not client_id:
        return False
    if not isinstance(claims, dict):
        return False
    aud, use = claims.get("aud"), claims.get("token_use")
    return isinstance(aud, str) and use == "id" and aud == client_id


# --------------------------------------------------------------------------- #
# Maker scope (stage D spec D1, D16; group8-notes G8-D3)
#
# The vehicle maker's surface, /api/v1/fleet-intelligence/population/*, is
# served to the Connected Services portal. Read: connected-services,
# product-engineer, platform-admin. Write (start an investigation, decide,
# decline, issue): product-engineer only; a platform-admin writes only when
# also in product-engineer. No fleet group is a maker group, so a fleet
# operator, viewer, guest or dispatcher is refused every population route,
# and the maker groups hold no fleet standing (authorize_fleet_scope refuses
# them on every fleet route).
# --------------------------------------------------------------------------- #
MAKER_READ_GROUPS = frozenset({"connected-services", "product-engineer", "platform-admin"})
MAKER_WRITE_GROUP = "product-engineer"


def authorize_maker_read(claims):
    """True when the caller may read the population routes: a maker group, on a CS portal token."""
    return (bool(set(parse_groups(claims)) & MAKER_READ_GROUPS)
            and is_cs_portal_token(claims, cs_portal_client_id()))


def authorize_maker_write(claims):
    """True when the caller may start, decide, decline or issue (product-engineer, on a CS portal token)."""
    return (MAKER_WRITE_GROUP in set(parse_groups(claims))
            and is_cs_portal_token(claims, cs_portal_client_id()))


def claims_from_event(event):
    """Extract the Cognito authorizer claims dict from an API Gateway proxy event.

    Returns an empty dict if any level is missing — the handler treats an
    empty-claims caller as fail-closed (no groups, no fleetIds) and the
    ``authorize_fleet_scope`` "everyone else is denied" branch fires. Never
    returns None so callers do not have to defensive-check.
    """
    return (
        ((event.get("requestContext") or {}).get("authorizer") or {})
        .get("claims") or {}
    )
