# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Route-owner catalog for ``main_api`` (spec 2026-12-17-platform-core-modules, D6; inventory § 3).

One ``RouteOwner`` row per template and method set. ``owner`` is ``platform`` (registry, provisioning, users,
catalogs, critical events, campaigns, link codes, dealers, dispatch, the owner-app routes AVX calls, and until
SDV takes them the OEM and staging-tooling prefixes) or ``fleet``. ``data_classes`` stays empty here (not yet
annotated); the segments spec fills it.

The row type and the matcher live in ``cms_platform_runtime.route_catalog``: in the Lambda bundle that package sits
next to ``index.py``; in tests ``shared/python`` is on ``sys.path``.
"""
from __future__ import annotations

from cms_platform_runtime.route_catalog import RouteOwner
from cms_platform_runtime.route_catalog import owner_of as _owner_of

_P = "platform"
_F = "fleet"


def _row(template: str, owner: str, *methods: str) -> RouteOwner:
    return RouteOwner(template=template, owner=owner, methods=frozenset(methods))


ROUTES: tuple[RouteOwner, ...] = (
    # ── Platform: vehicle registry and provisioning ──────────────────────────────────────────────────────────────
    _row("/api/v1/vehicles", _P, "GET", "POST"),
    _row("/api/v1/vehicles/locations", _P, "GET"),
    _row("/api/v1/vehicles/{id}", _P, "GET", "PUT", "DELETE"),
    _row("/api/v1/vehicles/{id}/certificate", _P, "POST"),
    _row("/api/v1/vehicles/{id}/connectivity", _P, "GET"),
    _row("/api/v1/vehicles/{id}/last-known-state", _P, "GET"),
    _row("/api/v1/vehicles/{id}/health", _P, "GET"),
    _row("/api/v1/vehicles/{id}/dtcs", _P, "GET"),
    _row("/api/v1/vehicles/{id}/dtcs/{dtcId}", _P, "PATCH"),
    _row("/api/v1/vehicles/{id}/locations", _P, "GET"),
    _row("/api/v1/vehicles/{id}/critical-events", _P, "GET"),
    # Vehicle attributes (Design § 10 "Routes")
    _row("/api/v1/vehicle-attributes/catalogue", _P, "GET"),
    _row("/api/v1/vehicles/{id}/attributes", _P, "GET", "PATCH"),
    _row("/api/v1/vehicle-attributes/imports", _P, "POST"),
    # ── Platform: users, catalogs, critical events, campaigns, link codes, dealers, dispatch ────────────────────
    _row("/api/v1/users", _P, "GET", "POST"),
    _row("/api/v1/users/{username}", _P, "PUT", "DELETE"),
    _row("/api/v1/users/link-vehicle", _P, "POST"),
    _row("/api/v1/signal-catalog", _P, "GET"),
    _row("/api/v1/event-catalog", _P, "GET"),
    _row("/api/v1/critical-events", _P, "GET"),
    _row("/api/v1/critical-events/coverage", _P, "GET"),
    _row("/api/v1/critical-events/episodes", _P, "GET"),
    _row("/api/v1/critical-event-rules", _P, "GET"),
    _row("/api/v1/fleet-campaigns", _P, "GET"),
    _row("/api/v1/fleet-campaigns/assign", _P, "POST"),
    _row("/api/v1/fleet-campaigns/status", _P, "POST"),
    _row("/api/v1/fleet-campaigns/{id}/assign", _P, "POST"),
    _row("/api/v1/fleet-campaigns/{id}/status", _P, "POST"),
    _row("/api/v1/vehicle-link-codes", _P, "POST"),
    _row("/api/v1/dealers", _P, "GET"),
    _row("/api/dispatch", _P, "POST"),
    # ── Owner (AVX app, platform-hosted) ─────────────────────────────────────────────────────────────────────────
    _row("/api/v1/subscriptions", _P, "GET", "POST"),
    _row("/api/v1/subscriptions/{id}", _P, "GET", "DELETE"),
    _row("/api/v1/subscription-tiers", _P, "GET"),
    _row("/api/v1/vehicles/{id}/findings", _P, "GET"),
    _row("/api/v1/vehicles/{id}/dtcs/{dtcId}/schedule-service", _P, "POST"),
    # ── OEM (moves to SDV, D9); platform until then ──────────────────────────────────────────────────────────────
    _row("/api/v1/fleet-intelligence/population", _P, "GET"),
    _row("/api/v1/command-center", _P, "GET"),
    # ── Staging tooling (device farm) ────────────────────────────────────────────────────────────────────────────
    _row("/api/v1/device-farm", _P, "GET"),
    _row("/api/v1/device-farm/appium", _P, "POST"),
    _row("/api/v1/device-farm/autologin", _P, "POST"),
    _row("/api/v1/device-farm/session", _P, "GET", "POST", "DELETE"),
    # ── Fleet ────────────────────────────────────────────────────────────────────────────────────────────────────
    _row("/api/v1/fleets", _F, "GET", "POST"),
    _row("/api/v1/fleets/{id}", _F, "GET", "PUT", "DELETE"),
    _row("/api/v1/fleets/{id}/vehicles", _F, "POST"),
    _row("/api/v1/fleets/{id}/vehicles/disassociate", _F, "POST"),
    _row("/api/v1/vehicles/{id}/fleets", _F, "POST"),
    _row("/api/v1/drivers", _F, "GET", "POST"),
    _row("/api/v1/drivers/{id}", _F, "GET", "PUT", "DELETE"),
    _row("/api/v1/drivers/{id}/trips", _F, "GET"),
    _row("/api/v1/driver-users", _F, "GET"),
    _row("/api/v1/driver-users/{id}", _F, "GET", "PUT"),
    _row("/api/v1/trips", _F, "GET"),
    _row("/api/v1/trips/count", _F, "GET"),
    _row("/api/v1/safety-events", _F, "GET"),
    _row("/api/v1/safety-alerts", _F, "GET"),
    _row("/api/v1/maintenance-alerts", _F, "GET"),
    _row("/api/v1/maintenance-alerts/stats", _F, "GET"),
    _row("/api/v1/maintenance-alerts/{id}", _F, "PATCH"),
    _row("/api/v1/service-history", _F, "GET", "POST"),
    _row("/api/v1/service-history/{id}", _F, "GET"),
    _row("/api/v1/service-history/{id}/{serviceDate}", _F, "GET"),
    _row("/api/v1/dashboard", _F, "GET"),
    _row("/api/v1/dashboard/metrics", _F, "GET"),
    _row("/api/v1/dashboard/widgets", _F, "GET"),
    _row("/api/v1/dashboard/fleet-comparison", _F, "GET"),
    _row("/api/v1/charging", _F, "GET"),
    _row("/api/v1/charging/summary", _F, "GET"),
    _row("/api/v1/charging/sessions", _F, "GET"),
    _row("/api/v1/geofence-events", _F, "GET"),
    _row("/api/v1/vehicles/{id}/trips", _F, "GET"),
    _row("/api/v1/vehicles/{id}/trips/{tripId}", _F, "GET"),
    _row("/api/v1/vehicles/{id}/safety-events", _F, "GET"),
    _row("/api/v1/vehicles/{id}/safety-alerts", _F, "GET"),
    _row("/api/v1/vehicles/{id}/maintenance-alerts", _F, "GET"),
    _row("/api/v1/realtime", _F, "GET"),
    _row("/api/v1/fleet-intelligence", _F, "GET"),
    _row("/api/v1/fleet-intelligence/actions", _F, "GET"),
    _row("/api/v1/fleet-intelligence/actions/{id}/approve", _F, "POST"),
    _row("/api/v1/fleet-intelligence/actions/{id}/decline", _F, "POST"),
    _row("/api/v1/fleet-intelligence/approval-rules", _F, "GET"),
    _row("/api/v1/fleet-intelligence/approval-rules/{fleetId}/{rule}", _F, "PUT", "DELETE"),
    # Connected-services proxy is fleet-side (consumer of the CS plane)
    _row("/api/v1/connected-services", _F, "GET"),
    _row("/api/v1/connected-services/subscription-feed", _F, "GET"),
    _row("/api/v1/connected-services/subscription-feed/{vin}", _F, "POST", "DELETE"),
)


def owner_of(method: str, path: str, routes=ROUTES) -> RouteOwner | None:
    """The row that owns ``method path`` in ``routes``, or ``None`` (no match, or two rows tie)."""
    return _owner_of(method, path, routes)
