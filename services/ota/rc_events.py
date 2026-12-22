# SPDX-License-Identifier: Apache-2.0
"""``ReleaseCandidatePublished``: the event the SDV SiL runner starts a bench run from (SDV spec D17).

``transitions.publish_rc`` calls :func:`emit_rc_published` once, right after a **QA** publish's row write succeeded.
A DEV publish and every refused publish emit nothing (they never reach the call).

Detail, the fields of the runner's run input (SDV ``sil/runner/runner/handlers.py`` ``prepare``; pinned against the
runner by ``tests/test_rc_events_sdv_contract.py`` when the SDV repo is a sibling checkout)::

    {"bundleId", "bundleVersion", "manifestSha256", "thingTypeName", "suiteCommit", "suites"}

``bundleVersion`` is the row's own version (``X.Y.Z-rc``): the runner sends it back to ``POST /sil/campaigns`` and
``POST /sil/results``, which read the row by it. The runner's ``Prepare`` takes only :data:`SIL_RC_VERSION`
(``X.Y.Z-rc``, 1-3 digits each; SDV prompt 345 item 7), so ``publish_rc`` refuses a QA publish of any other version
(``NOT_RC``): such a row could never pass the SiL gate. ``manifestSha256`` is the signed QA manifest (the row's
``rcManifestSha256``). ``thingTypeName`` is the bundle's ``model`` (``MERIDIAN-<MODEL>``). ``suiteCommit`` is the last
entry of the gate config's ``allowedSuiteCommits`` (a result for any other commit cannot pass the S5 PROD gate) and
``suites`` its ``requiredSuites``.

Delivery is on the OTA API's own bus ``cms-<stage>-ota-events``, whose resource policy refuses ``PutEvents`` from any
principal but the OTA API role (SDV security p309 c1, 13c), so no other principal can start a bench run.

The publish never fails because of the event: the row and signed release are stored, and a retry is refused
(``QA -> QA`` is not an edge), so raising would only turn a committed publish into a 5xx. Every outcome prints one
``ota_rc_event`` JSON line: ``sent``, ``skipped`` (with ``reason``) or ``failed``.
"""
from __future__ import annotations

import json
import re
from typing import Callable

from services.ota.deps import OtaDeps

SOURCE = "cms.ota"
DETAIL_TYPE = "ReleaseCandidatePublished"
EVENT_CHANNEL = "QA"
# The only bundle version the SDV runner runs (its handlers._RC_VERSION; pinned by test_rc_events_sdv_contract.py).
# Use with fullmatch.
SIL_RC_VERSION = re.compile(r"[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}-rc")
DETAIL_FIELDS = ("bundleId", "bundleVersion", "manifestSha256", "thingTypeName", "suiteCommit", "suites")


def build_detail(row: dict, version: str, manifest_sha256: str, gate_config: dict) -> tuple[dict | None, str | None]:
    """``(detail, None)``, or ``(None, reason)`` when CMS has nothing the runner could run.

    ``NO_MODEL`` is a guard only: ``create_bundle_draft`` requires ``model`` and ``publish_rc`` refuses a model-less
    row before it reaches the event."""
    model = row.get("model")
    if not isinstance(model, str) or not model:
        return None, "NO_MODEL"
    commits = [c for c in (gate_config.get("allowedSuiteCommits") or []) if isinstance(c, str) and c]
    if not commits:
        return None, "NO_SUITE_COMMIT"
    # Distinct, in gate-config order: the runner refuses a repeated suite id.
    suites = list(dict.fromkeys(s for s in (gate_config.get("requiredSuites") or []) if isinstance(s, str) and s))
    if not suites:
        return None, "NO_REQUIRED_SUITES"
    return {"bundleId": row["bundleId"], "bundleVersion": version, "manifestSha256": manifest_sha256,
            "thingTypeName": model, "suiteCommit": commits[-1], "suites": suites}, None


def _line(outcome: str, bundle_id: str, version: str, **extra) -> None:
    # stdout, like ota_sign_unstored: one JSON object per line for CloudWatch Logs Insights.
    print(json.dumps({"event": "ota_rc_event", "outcome": outcome, "detailType": DETAIL_TYPE,
                      "bundleId": bundle_id, "version": version, **extra}, sort_keys=True))


def emit_rc_published(deps: OtaDeps, row: dict, version: str, channel: str, release: dict) -> bool:
    """Send one ``ReleaseCandidatePublished`` for a QA publish whose row write succeeded. True when sent."""
    if channel != EVENT_CHANNEL:
        return False
    bundle_id = row.get("bundleId", "")
    if deps.release_events is None:
        _line("skipped", bundle_id, version, reason="NO_EVENT_BUS")
        return False
    try:
        detail, reason = build_detail(row, version, release["manifestSha256"], deps.gate_config)
        if detail is None:
            _line("skipped", bundle_id, version, reason=reason)
            return False
        deps.release_events(detail)
    except Exception as e:  # noqa: BLE001  (never fail a committed publish; see module docstring)
        _line("failed", bundle_id, version, error=type(e).__name__, message=str(e)[:300])
        return False
    _line("sent", bundle_id, version, manifestSha256=detail["manifestSha256"], suiteCommit=detail["suiteCommit"])
    return True


def eventbridge_putter(events_client, bus_name: str) -> Callable[[dict], None]:
    """``OtaDeps.release_events`` over one EventBridge bus: one ``PutEvents`` entry; raises when it is not accepted."""
    if not bus_name:
        raise ValueError("eventbridge_putter needs a bus name")

    def put(detail: dict) -> None:
        resp = events_client.put_events(Entries=[{
            "Source": SOURCE, "DetailType": DETAIL_TYPE, "EventBusName": bus_name,
            "Detail": json.dumps(detail, sort_keys=True)}])
        entries = resp.get("Entries") or [{}]
        if resp.get("FailedEntryCount") or not entries[0].get("EventId"):
            raise RuntimeError(f"PutEvents did not accept the entry: {entries[0].get('ErrorCode')}")

    return put
