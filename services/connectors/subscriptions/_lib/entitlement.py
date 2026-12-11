# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The entitlement rule for data products: default deny, one reason per record.

Spec `.kiro/specs/2026-11-09-cs-data-products/spec.md` D1-D9, decisions.md
("Reason set and fleet-grant ownership"). This is a legal and disclosure decision,
so it lives here as code with tests and mutation checks
(`tests/test_entitlement.py`), never in a prompt or a screen-side filter.

A record for VIN *v* goes to subscription *s* of product *p* only if all of these
hold, both when the record was collected and at the pull (D2):

1. *p* is active, *s* is active, and *s*'s recipient category isn't barred from
   *p*'s data categories by the catalog rule (D9).
2. *v* is enrolled in *s*.
3. The record is in *p*'s record format.
4. A grant for *p* covers *v* (a VIN grant, or a grant to *v*'s current fleet),
   granted before the record was collected and neither revoked nor expired.
5. *v*'s ownership hasn't changed since that grant (D6).
6. For a personal-data product, a consent record of *v*'s data subject for *p*'s
   purpose was given before collection and hasn't been revoked; for sensitive
   categories it must be an explicit purpose consent (D7).

Aggregated (non-personal) products skip the per-VIN conditions and instead need
each row's group size to reach the product's minimum.

The module is pure: no I/O, no environment, no clock. Callers load the facts and
pass ``now``. Any missing fact is a withhold, never a pass.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Iterable, Mapping, Optional, Sequence

REASON_RECIPIENT_BARRED = "recipient_barred"
REASON_INACTIVE = "inactive"
REASON_NOT_ENROLLED = "not_enrolled"
#: Kept identical to the code the pull route returned before this spec, because
#: CMS's consumer documents it (decisions.md 2026-11-09).
REASON_FORMAT = "not_in_product_format"
REASON_NOT_GRANTED = "not_granted"
REASON_OWNERSHIP_CHANGED = "ownership_changed"
REASON_CONSENT_REVOKED = "consent_revoked"
REASON_NO_CONSENT = "no_consent"
REASON_BELOW_MIN_GROUP = "below_min_group"

#: Every reason, highest precedence first. Screens list withheld counts in this order.
REASONS: tuple[str, ...] = (
    REASON_RECIPIENT_BARRED,
    REASON_INACTIVE,
    REASON_NOT_ENROLLED,
    REASON_FORMAT,
    REASON_NOT_GRANTED,
    REASON_OWNERSHIP_CHANGED,
    REASON_CONSENT_REVOKED,
    REASON_NO_CONSENT,
    REASON_BELOW_MIN_GROUP,
)

#: Data categories that need an explicit, affirmative purpose consent (PRD M3).
SENSITIVE_CATEGORIES: frozenset[str] = frozenset({"precise_location", "driving_behavior"})

_ACTIVE = "active"
_GRANTED = "granted"
_REVOKED = "revoked"
_NO_SOLD_TO = "-"


@dataclass(frozen=True)
class VehicleFacts:
    """What the gate needs to know about a vehicle, read fresh per pull."""

    vin: str
    fleet_id: Optional[str]
    sold_to: Optional[str]
    #: ``fleet#<fleetId>`` or ``owner#<id>``, from `consent.resolve_subject`.
    subject_key: Optional[str]


@dataclass(frozen=True)
class GrantRow:
    """One row of the grants table, for one target and one product."""

    target: str  # "vin#<VIN>" or "fleet#<fleetId>"
    product_id: str
    state: str  # "granted" | "revoked"
    granted_at: datetime
    expires_at: Optional[datetime] = None
    revoked_at: Optional[datetime] = None
    #: VIN grants: `ownership_fingerprint` at grant time.
    owner_fingerprint: Optional[str] = None
    #: Fleet grants: each member's `ownership_fingerprint` at grant time
    #: (decisions.md 2026-11-09 ~23:10Z item 2).
    covered_owners: Optional[Mapping[str, str]] = None
    #: Fleet grants: members that joined, or changed owner, after the grant
    #: started → when their coverage started (aware datetimes). A record from
    #: before a member's start isn't covered (security review c1 W1).
    covered_since: Optional[Mapping[str, datetime]] = None


@dataclass(frozen=True)
class ConsentState:
    """The current consent record of one data subject for one purpose."""

    subject_key: str
    purpose: str
    state: str  # "granted" | "revoked"
    explicit: bool
    granted_at: datetime
    revoked_at: Optional[datetime] = None


@dataclass(frozen=True)
class Decision:
    deliver: bool
    reason: Optional[str]


_DELIVER = Decision(deliver=True, reason=None)


def _deny(reason: str) -> Decision:
    return Decision(deliver=False, reason=reason)


def _aware(name: str, value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")
    return value


def ownership_fingerprint(*, sold_to: Optional[str], subject_key: Optional[str]) -> str:
    """Who owns the car, as one comparable string: `sold_to` plus the data subject."""
    s = (sold_to or "").strip() or _NO_SOLD_TO
    return f"{s}|{subject_key or ''}"


def _categories(product: Mapping) -> set[str]:
    raw = product.get("data_categories") or ()
    return {str(c) for c in raw} if isinstance(raw, (list, tuple, set, frozenset)) else set()


def recipient_barred(product: Mapping, recipient_category: Optional[str],
                     restrictions: Mapping[str, Iterable[str]]) -> bool:
    """True when the catalog rule bars this recipient category from the product.

    ``restrictions`` carries one key per known recipient category (the catalog's
    ``recipient_categories``; an empty list where nothing is barred). A missing
    or unknown recipient category on a product that any rule restricts is barred:
    it can't be shown not to be a barred category.
    """
    cats = _categories(product)
    restricted_anywhere = any(cats & set(v) for v in restrictions.values())
    if not recipient_category or recipient_category not in restrictions:
        return restricted_anywhere
    barred = set(restrictions.get(recipient_category, ()))
    return bool(cats & barred)


def _is_personal(product: Mapping) -> bool:
    # Default deny: only an explicit False makes a product non-personal.
    return product.get("personal_data") is not False


def _needs_explicit(product: Mapping) -> bool:
    return (product.get("consent_requirement") == "explicit_purpose"
            or bool(_categories(product) & SENSITIVE_CATEGORIES))


def _subscription_gate(product: Mapping, subscription: Mapping,
                       restrictions: Mapping[str, Iterable[str]]) -> Optional[str]:
    if recipient_barred(product, subscription.get("recipient_category"), restrictions):
        return REASON_RECIPIENT_BARRED
    if product.get("status") != _ACTIVE or subscription.get("state") != _ACTIVE:
        return REASON_INACTIVE
    if subscription.get("product_id") != product.get("product_id"):
        return REASON_INACTIVE
    return None


def _grant_valid_at(g: GrantRow, t: datetime) -> bool:
    if g.state not in (_GRANTED, _REVOKED):
        return False
    if g.granted_at is None or _aware("granted_at", g.granted_at) > t:
        return False
    if g.expires_at is not None and _aware("expires_at", g.expires_at) <= t:
        return False
    if g.state == _REVOKED:
        if g.revoked_at is None or _aware("revoked_at", g.revoked_at) <= t:
            return False
    return True


def _consent_valid_at(c: ConsentState, t: datetime) -> bool:
    if c.state not in (_GRANTED, _REVOKED):
        return False
    if c.granted_at is None or _aware("granted_at", c.granted_at) > t:
        return False
    if c.state == _REVOKED:
        if c.revoked_at is None or _aware("revoked_at", c.revoked_at) <= t:
            return False
    return True


def _ownership_holds(g: GrantRow, vehicle: VehicleFacts) -> bool:
    if g.target.startswith("vin#"):
        if not g.owner_fingerprint:
            return False
        return g.owner_fingerprint == ownership_fingerprint(
            sold_to=vehicle.sold_to, subject_key=vehicle.subject_key)
    if g.covered_owners is None:
        # A fleet row without its members' fingerprints can't show ownership
        # held: default deny (review c2 suggestion).
        return False
    covered = g.covered_owners
    if vehicle.vin not in covered:
        return False  # never reached: `_fleet_covers_at` excludes non-members
    return str(covered[vehicle.vin]) == ownership_fingerprint(
        sold_to=vehicle.sold_to, subject_key=vehicle.subject_key)


def _fleet_covers_at(g: GrantRow, vin: str, t: datetime) -> bool:
    """Whether a fleet grant covers this member for a record collected at ``t``.

    A car that isn't in the grant's ``covered_owners`` (it joined the fleet after
    the grant) isn't covered until the fleet is re-granted, which adds it with
    its own start in ``covered_since``; a record from before a member's start
    isn't covered (D2; security review c1 W1, decisions.md 2026-11-10 ~17:16Z).
    A row without ``covered_owners`` passes here and is withheld by the
    ownership check.
    """
    if not g.target.startswith("fleet#") or g.covered_owners is None:
        return True
    if vin not in g.covered_owners:
        return False
    since = (g.covered_since or {}).get(vin)
    return since is None or _aware("covered_since", since) <= t


def _vin_excluded(grants: Sequence[GrantRow], vin: str, now: datetime) -> bool:
    """A revoked VIN grant row excludes the VIN, whatever its fleet grant says.

    decisions.md 2026-11-09 ~23:10Z item 1: revoking a vehicle for a product
    must stop its delivery even while its fleet is granted. Checked at the pull,
    so a revoke stops delivery of records collected before it too (D2).
    """
    for g in grants:
        if g.target != f"vin#{vin}" or g.state != _REVOKED:
            continue
        if g.revoked_at is None or _aware("revoked_at", g.revoked_at) <= now:
            return True
    return False


class VinEntitlement:
    """The per-VIN part of the rule, evaluated once per VIN per pull.

    `decide` then compares each record's collection time with the validity
    intervals, so a pull of many records does the per-VIN work once.
    """

    def __init__(self, *, fixed_reason: Optional[str], grants: Sequence[GrantRow],
                 vehicle: Optional[VehicleFacts], consent: Optional[ConsentState],
                 consent_required: bool, explicit_required: bool, purpose: Optional[str],
                 now: datetime):
        self._fixed = fixed_reason
        self._grants = grants
        self._vehicle = vehicle
        self._consent = consent
        self._consent_required = consent_required
        self._explicit_required = explicit_required
        self._purpose = purpose
        self._now = now

    def decide(self, collected_at: Optional[datetime], *, conforms: bool = True) -> Decision:
        if self._fixed in (REASON_RECIPIENT_BARRED, REASON_INACTIVE, REASON_NOT_ENROLLED):
            return _deny(self._fixed)
        if not conforms or collected_at is None or self._fixed == REASON_FORMAT:
            return _deny(REASON_FORMAT)
        t = _aware("collected_at", collected_at)
        now = self._now

        vehicle = self._vehicle
        if vehicle is not None and _vin_excluded(self._grants, vehicle.vin, now):
            return _deny(REASON_NOT_GRANTED)
        covering = [g for g in self._grants
                    if _grant_valid_at(g, t) and _grant_valid_at(g, now)
                    and (vehicle is None or _fleet_covers_at(g, vehicle.vin, t))]
        if not covering:
            return _deny(REASON_NOT_GRANTED)
        assert vehicle is not None  # evaluate_vin filters grants to none without facts
        if not any(_ownership_holds(g, vehicle) for g in covering):
            return _deny(REASON_OWNERSHIP_CHANGED)

        if not self._consent_required:
            return _DELIVER
        c = self._consent
        if (c is None or not vehicle.subject_key or c.subject_key != vehicle.subject_key
                or c.purpose != self._purpose):
            return _deny(REASON_NO_CONSENT)
        if c.state == _REVOKED:
            return _deny(REASON_CONSENT_REVOKED)
        if not (_consent_valid_at(c, t) and _consent_valid_at(c, now)):
            return _deny(REASON_NO_CONSENT)
        if self._explicit_required and c.explicit is not True:
            return _deny(REASON_NO_CONSENT)
        return _DELIVER


def _in_scope(subscription: Mapping, vin: str) -> bool:
    scope = subscription.get("vehicle_scope") or ()
    if isinstance(scope, (list, tuple, set, frozenset)):
        return vin in set(scope)
    return False


def evaluate_vin(*, product: Mapping, subscription: Mapping, vin: str,
                 vehicle: Optional[VehicleFacts], grants: Sequence[GrantRow],
                 consent: Optional[ConsentState],
                 restrictions: Mapping[str, Iterable[str]], now: datetime) -> VinEntitlement:
    """Evaluate the per-VIN part of the rule for a personal-data product."""
    now = _aware("now", now)
    fixed = _subscription_gate(product, subscription, restrictions)
    if fixed is None and not _in_scope(subscription, vin):
        fixed = REASON_NOT_ENROLLED
    if fixed is None and not _is_personal(product):
        # Aggregated products are rows without a VIN; they take
        # `evaluate_aggregate_row`, never this path.
        fixed = REASON_FORMAT

    pid = product.get("product_id")
    candidates: list[GrantRow] = []
    if vehicle is not None and vehicle.vin == vin:
        targets = {f"vin#{vin}"}
        if vehicle.fleet_id:
            targets.add(f"fleet#{vehicle.fleet_id}")
        candidates = [g for g in grants if g.product_id == pid and g.target in targets]

    return VinEntitlement(
        fixed_reason=fixed,
        grants=candidates,
        vehicle=vehicle,
        consent=consent,
        consent_required=_is_personal(product),
        explicit_required=_needs_explicit(product),
        purpose=product.get("purpose"),
        now=now,
    )


def evaluate_aggregate_row(*, product: Mapping, subscription: Mapping,
                           group_size: Optional[int],
                           restrictions: Mapping[str, Iterable[str]]) -> Decision:
    """Evaluate one row of an aggregated, non-personal product."""
    fixed = _subscription_gate(product, subscription, restrictions)
    if fixed is not None:
        return _deny(fixed)
    if _is_personal(product):
        return _deny(REASON_FORMAT)
    minimum = product.get("min_group_size")
    if not isinstance(minimum, int) or isinstance(minimum, bool) or minimum < 1:
        return _deny(REASON_BELOW_MIN_GROUP)
    if not isinstance(group_size, int) or isinstance(group_size, bool) or group_size < minimum:
        return _deny(REASON_BELOW_MIN_GROUP)
    return _DELIVER
