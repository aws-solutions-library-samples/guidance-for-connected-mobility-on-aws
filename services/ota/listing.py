# SPDX-License-Identifier: Apache-2.0
"""List and detail reads for the CS portal Software screens (SDV OTA v1a T7.2-T7.5, D19).

Lists are projected Scans: each names only the attributes in its ``*_LIST_ATTRIBUTES`` tuple, and the OTA API
role's Scan grant (``deployment/stacks/ota_stack.py``) allows exactly those attributes, so IAM refuses a list Scan
that would read the signed release blobs, headers, sign logs or wave authorizations the rows also hold. The role's
``GetItem``/``Query`` on these tables are not attribute-limited (the transitions need whole rows), so the campaign
detail is a ``GetItem`` whose response ``_public`` filters to ``CAMPAIGN_DETAIL_ATTRIBUTES`` here (security review
G7 cycle 1 S2; ``test_campaign_detail_drops_authorizations_sign_log_and_identities`` pins it).

Requests and approvals are returned without ``federatedIds``: the screens compare ``sub`` with the signed-in
user's own ``sub`` and need nothing else.

Every list follows ``LastEvaluatedKey`` up to ``MAX_LIST_ITEMS`` rows and then stops with ``truncated: true``;
items come back newest first by their creation time.
"""
from __future__ import annotations

from services.ota.approvals import check_ascii_id

MAX_LIST_ITEMS = 500
"""Rows a list returns before it stops with ``truncated: true`` (staging holds a handful; v1a has no paging UI)."""

CATALOG_LIST_ATTRIBUTES = ("packageId", "version", "status", "model", "bankLayout", "sha256", "size", "blockId",
                           "rollbackCounter", "hardwareIds", "registeredBy", "registeredAtMs", "finalizedBy",
                           "finalizedAtMs")
"""Catalog row attributes the Catalog screen reads (keys first). Not the header bytes, ranges or artifact key."""

BUNDLE_LIST_ATTRIBUTES = ("bundleId", "version", "status", "channel", "model", "targets", "installOrder",
                          "rollbackPolicy", "silResults", "rcManifestSha256", "prodManifestSha256",
                          "promotionRequest", "promotionApproval", "createdBy", "createdAtMs")
"""Bundle row attributes the Bundles screen reads (keys first). Not ``signedReleases`` or ``signLog``."""

CAMPAIGN_LIST_ATTRIBUTES = ("campaignId", "status", "channel", "bundleId", "bundleVersion", "model",
                            "softwareCampaignId", "recallCampaignId", "createdBy", "createdAtMs", "silRun")
"""Campaign row attributes the OTA Campaigns list reads (key first)."""

CAMPAIGN_DETAIL_ATTRIBUTES = CAMPAIGN_LIST_ATTRIBUTES + (
    "manifestSha256", "cohort", "waves", "rules", "thresholds", "watchWindowMs", "includeLateJoiners",
    "ratePerSecond", "startRequest", "startApproval", "resumeRequest", "resumeApprovals", "haltHistory",
    "cancellation", "expiresAtMs", "fromVersions")
"""What ``GET /campaigns/{campaignId}`` returns. Not ``authorizations``, ``signLog`` or ``WAVE_READY#*``."""

_APPROVAL_FIELDS = frozenset({"promotionRequest", "promotionApproval", "startRequest", "startApproval",
                              "resumeRequest"})
_CREATED_AT = {"catalog": "registeredAtMs", "bundles": "createdAtMs", "campaigns": "createdAtMs"}


def _strip_identity(value):
    """A request/approval record without ``federatedIds`` (lists of records too)."""
    if isinstance(value, dict):
        return {k: v for k, v in value.items() if k != "federatedIds"}
    if isinstance(value, list):
        return [_strip_identity(v) for v in value]
    return value


def _public(item: dict, attrs: tuple[str, ...]) -> dict:
    out = {}
    for k in attrs:
        if k in item:
            v = item[k]
            out[k] = _strip_identity(v) if k in _APPROVAL_FIELDS or k == "resumeApprovals" else v
    return out


def scan_projected(table, attrs: tuple[str, ...], max_items: int = MAX_LIST_ITEMS,
                   keep=None) -> tuple[list[dict], bool]:
    """Every page of a Scan that projects exactly *attrs*, up to *max_items* rows kept by *keep* (all when None);
    returns (rows, truncated). Rows come in Scan order, so a truncated list is not the newest *max_items*."""
    names = {f"#a{i}": a for i, a in enumerate(attrs)}
    kwargs = {"ProjectionExpression": ", ".join(names), "ExpressionAttributeNames": names,
              "Select": "SPECIFIC_ATTRIBUTES"}
    items: list[dict] = []
    while True:
        page = table.scan(**kwargs)
        items.extend(r for r in page.get("Items") or [] if keep is None or keep(r))
        last = page.get("LastEvaluatedKey")
        if len(items) >= max_items:
            return items[:max_items], bool(last) or len(items) > max_items
        if not last:
            return items, False
        kwargs["ExclusiveStartKey"] = last


def _newest_first(items: list[dict], field: str) -> list[dict]:
    def key(it):
        v = it.get(field)
        try:
            return int(v)
        except (TypeError, ValueError):
            return -1
    return sorted(items, key=key, reverse=True)


def _list(table, attrs: tuple[str, ...], kind: str, keep=None) -> dict:
    rows, truncated = scan_projected(table, attrs, MAX_LIST_ITEMS, keep=keep)
    return {"items": _newest_first([_public(r, attrs) for r in rows], _CREATED_AT[kind]), "truncated": truncated}


def list_catalog(deps) -> dict:
    return _list(deps.catalog, CATALOG_LIST_ATTRIBUTES, "catalog")


def list_bundles(deps) -> dict:
    return _list(deps.bundles, BUNDLE_LIST_ATTRIBUTES, "bundles")


def list_campaigns(deps, software_campaign_id: str | None = None) -> dict:
    """All campaigns, or those whose ``softwareCampaignId`` equals *software_campaign_id* (T7.5). The filter runs
    here on each Scan page, before the cap, so the grant stays one attribute list."""
    if software_campaign_id is None:
        return _list(deps.campaigns, CAMPAIGN_LIST_ATTRIBUTES, "campaigns")
    check_ascii_id(software_campaign_id, "softwareCampaignId")
    return _list(deps.campaigns, CAMPAIGN_LIST_ATTRIBUTES, "campaigns",
                 keep=lambda c: c.get("softwareCampaignId") == software_campaign_id)


def get_campaign(deps, campaign_id: str) -> dict | None:
    item = deps.campaigns.get_item(Key={"campaignId": campaign_id}).get("Item")
    return _public(item, CAMPAIGN_DETAIL_ATTRIBUTES) if item else None
