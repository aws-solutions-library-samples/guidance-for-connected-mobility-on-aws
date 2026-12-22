"""Command Center fleet scoping (spec 2026-12-11-command-center § D4).

| Caller groups                                         | Scopes          | Population tiles |
|-------------------------------------------------------|-----------------|------------------|
| ``MAKER_READ_GROUPS`` (connected-services,            | ``["all"]``     | yes              |
| product-engineer, platform-admin), CS portal token    |                 |                  |
| ``fleet-viewer``                                      | ``["all"]``     | no               |
| ``fleet-operator`` / ``fleet-guest`` / ``dispatcher`` | their fleets    | no               |
| anything else                                         | ``None`` → 403  |                  |

A scoped caller with no usable fleet gets an empty list, never ``all``.
"""
from __future__ import annotations

import _auth

ALL_SCOPE = "all"
CROSS_FLEET_READ_GROUP = "fleet-viewer"
SCOPED_GROUPS = frozenset({"fleet-operator", "fleet-guest", "dispatcher"})


def fleet_scope_ok(fleet_id: object) -> bool:
    """A fleet scope key: a non-empty string that is not the population key ``all``."""
    return isinstance(fleet_id, str) and fleet_id.strip() != "" and fleet_id != ALL_SCOPE


def caller_scopes(claims: dict) -> tuple[list[str] | None, bool]:
    """``(scopes, population)`` for the caller; ``scopes is None`` means refuse (403).

    Fleet ids come from ``_auth.parse_fleet_ids`` (a set), so they are returned sorted for a
    deterministic read order. ``all`` and empty strings are stripped.
    """
    groups = set(_auth.parse_groups(claims))
    # The maker grant exists for the CS portal: only its ID tokens get it (prompt 302). Other tokens fall through
    # to the fleet rules, so a maker group on another client is refused unless it also holds a fleet group.
    if groups & _auth.MAKER_READ_GROUPS and _auth.is_cs_portal_token(claims, _auth.cs_portal_client_id()):
        return [ALL_SCOPE], True
    if CROSS_FLEET_READ_GROUP in groups:
        return [ALL_SCOPE], False
    if groups & SCOPED_GROUPS:
        fleets = [f for f in sorted(_auth.parse_fleet_ids(claims)) if fleet_scope_ok(f)]
        if len(fleets) == 0:
            return [], False
        return fleets, False
    return None, False
