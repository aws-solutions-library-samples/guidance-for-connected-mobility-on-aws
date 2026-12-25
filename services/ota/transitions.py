# SPDX-License-Identifier: Apache-2.0
"""Bundle and campaign state transitions.

Every transition is a DynamoDB conditional write on the current ``status`` (and, for approvals,
on the stored request's content hash), so a stale read or a race cannot move a row through an
illegal edge. A failed condition raises TransitionRefused; nothing else is written.

Bundle   (sw-bundles, pk bundleId, sk version):
    DRAFT --publish_rc(DEV)--> DEV --publish_rc(QA)--> QA      (DRAFT --publish_rc(QA)--> QA too)
    QA --request_promotion--> PROD_REQUESTED --approve_promotion--> PROD
Campaign (ota-campaigns, pk campaignId):
    CREATED --request_start--> START_REQUESTED --approve_start--> RUNNING
    RUNNING --halt--> HALTED --resume / approve_resume--> RUNNING
    CREATED | START_REQUESTED | RUNNING | HALTED --cancel--> CANCELLED
An edit while START_REQUESTED invalidates the request: the row returns to CREATED with no request (S16).

Signed bundle bytes (D9, D26 C1.1) are stored on the bundle row as
``signedReleases[<channel>] = {manifestBytes, manifestSignature, manifestSha256, artifactHost, manifestKey,
headers: [{targetId, headerBytes, signatureDer, headerSha256}]}``; ``release_objects`` writes them to S3.
"""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import re
import uuid
from decimal import Decimal

from botocore.exceptions import ClientError

from services.ota import cohort, control, rc_events, recall_link, release_objects, signing
from services.ota.approvals import (CAMPAIGN_CONTENT_FIELDS, ELIGIBLE_APPROVER_GROUPS, OTA_CAMPAIGN_OPERATOR,
                                    SW_RELEASE_MANAGER, Actor, OtaRefused, campaign_content_hash,
                                    approval_marks, campaign_start_hash, check_approval,
                                    check_ascii_id, check_sil_gate, make_request, promotion_content_hash,
                                    require_group, require_user_token)
from services.ota.deps import OtaDeps

log = logging.getLogger(__name__)

BUNDLE_DRAFT = "DRAFT"
BUNDLE_DEV = "DEV"
BUNDLE_QA = "QA"
BUNDLE_PROD_REQUESTED = "PROD_REQUESTED"
BUNDLE_PROD = "PROD"

CAMPAIGN_CREATED = "CREATED"
CAMPAIGN_START_REQUESTED = "START_REQUESTED"
CAMPAIGN_RUNNING = "RUNNING"
CAMPAIGN_HALTED = "HALTED"
CAMPAIGN_CANCELLED = "CANCELLED"

HALT_SYSTEM = "SYSTEM"      # written by OtaStatusProcessor
HALT_OPERATOR = "OPERATOR"  # written by the OTA API halt route

RESUME_SINGLE_OPERATOR = "SINGLE_OPERATOR"  # operator halt resumed by one operator (D26 C2.3)
RESUME_TWO_PERSON = "TWO_PERSON"            # system halt resumed by request + second-person approval

RC_PUBLISH_CHANNELS = (BUNDLE_DEV, BUNDLE_QA)   # publish_rc never signs PROD (D31 channel binding)
_CHANNEL_CODE = {"DEV": 1, "QA": 2, "PROD": 3}  # sw_header.h sw_channel_t
_HEADER_MAGIC = b"MSWH"
_HEADER_FORMAT = 1
_HW_ID_LEN = 32
_VERSION_RE = re.compile(r"^(\d{1,3})\.(\d{1,3})\.(\d{1,3})(-rc\d*)?$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
ROLLBACK_POLICIES = ("perTarget", "bundle")      # SDV manifest_parser.cpp parseRollbackPolicy (D11)

_BUNDLE_EDGES = frozenset({(BUNDLE_DRAFT, BUNDLE_DEV), (BUNDLE_DRAFT, BUNDLE_QA), (BUNDLE_DEV, BUNDLE_QA),
                           (BUNDLE_QA, BUNDLE_PROD_REQUESTED), (BUNDLE_PROD_REQUESTED, BUNDLE_PROD)})
_CAMPAIGN_EDGES = frozenset({(CAMPAIGN_CREATED, CAMPAIGN_START_REQUESTED),
                             (CAMPAIGN_START_REQUESTED, CAMPAIGN_RUNNING),
                             (CAMPAIGN_RUNNING, CAMPAIGN_HALTED), (CAMPAIGN_HALTED, CAMPAIGN_RUNNING)}
                            | {(s, CAMPAIGN_CANCELLED) for s in (CAMPAIGN_CREATED, CAMPAIGN_START_REQUESTED,
                                                                 CAMPAIGN_RUNNING, CAMPAIGN_HALTED)})


class TransitionRefused(OtaRefused):
    pass


def is_legal_bundle_transition(from_status: str, to_status: str) -> bool:
    return (from_status, to_status) in _BUNDLE_EDGES


def is_legal_campaign_transition(from_status: str, to_status: str) -> bool:
    return (from_status, to_status) in _CAMPAIGN_EDGES


# ── Bundles ──────────────────────────────────────────────────────────────────


def create_bundle_draft(deps: OtaDeps, actor: Actor, body: dict) -> dict:
    """Write a DRAFT row; condition ``attribute_not_exists(bundleId)``."""
    require_user_token(actor)
    require_group(actor, {SW_RELEASE_MANAGER})
    if not isinstance(body, dict):
        raise OtaRefused("INVALID_BODY", "body must be an object")
    bundle_id = check_ascii_id(body.get("bundleId"), "bundleId")
    version = check_ascii_id(body.get("version"), "version")
    targets = body.get("targets")
    if not isinstance(targets, list) or not all(isinstance(x, dict) for x in targets):
        raise OtaRefused("INVALID_BODY", "targets must be a list of objects")
    install_order, policy = body.get("installOrder"), body.get("rollbackPolicy")
    try:
        _check_bundle_order(targets, install_order, policy)
    except TransitionRefused as e:
        raise OtaRefused("INVALID_BODY", str(e)) from None
    row = {"bundleId": bundle_id, "version": version, "status": BUNDLE_DRAFT, "channel": None,
           "targets": copy.deepcopy(targets), "installOrder": list(install_order), "rollbackPolicy": policy,
           "createdBy": actor.sub, "createdAtMs": deps.now_ms()}
    if not isinstance(body.get("model"), str):
        raise OtaRefused("INVALID_BODY", "model (the thing type name) is required")
    row["model"] = check_ascii_id(body["model"], "model")
    try:
        deps.bundles.put_item(Item=row, ConditionExpression="attribute_not_exists(#b)",
                              ExpressionAttributeNames={"#b": "bundleId"})
    except ClientError as e:
        _reraise_condition(e, "bundle version already exists")
    return row


def publish_rc(deps: OtaDeps, actor: Actor, bundle_id: str, version: str, channel: str) -> dict:
    """DRAFT/DEV -> DEV/QA. *version* must end in ``-rc``; signs the channel manifest (D26 C1.1)."""
    # Channel and version are checked before any read, write or sign (D31: never PROD, exact case).
    if not isinstance(channel, str) or channel not in RC_PUBLISH_CHANNELS:
        raise TransitionRefused("INVALID_CHANNEL", "publish_rc accepts only DEV or QA")
    if not isinstance(version, str) or not version.endswith("-rc"):
        raise TransitionRefused("NOT_RC", "only an -rc version is published to DEV/QA")
    if channel == BUNDLE_QA and not rc_events.SIL_RC_VERSION.fullmatch(version):
        # QA feeds the SiL gate; the runner runs only X.Y.Z-rc, so any other QA version could never reach PROD.
        raise TransitionRefused("NOT_RC", "a QA version must be X.Y.Z-rc (1-3 digits each) for the SiL runner")
    require_user_token(actor)
    require_group(actor, {SW_RELEASE_MANAGER})
    check_ascii_id(bundle_id, "bundleId")
    check_ascii_id(version, "version")
    row = _read_bundle(deps, bundle_id, version)
    status = row.get("status")
    if not is_legal_bundle_transition(status, channel):
        raise TransitionRefused("ILLEGAL_TRANSITION", f"bundle {status!r} cannot be published to {channel}")
    _require_object_store(deps)
    ledger: list[dict] = []
    release = _sign_release(deps, row, channel, bundle_version=version, ledger=ledger)
    upd = _Update()
    upd.set("status", channel)
    upd.set("channel", channel)
    upd.set("rcManifestSha256", release["manifestSha256"])
    releases = dict(row.get("signedReleases") or {}, **{channel: release})
    upd.set("signedReleases", releases)
    upd.eq("status", status)
    upd.eq_or_absent("targets", row.get("targets"))
    upd.eq_or_absent("installOrder", row.get("installOrder"))
    upd.eq_or_absent("rollbackPolicy", row.get("rollbackPolicy"))
    upd.eq_or_absent("signedReleases", row.get("signedReleases"))
    upd.append_sign_log(row, ledger)
    try:
        _apply(deps.bundles, {"bundleId": bundle_id, "version": version}, upd)
    except Exception:
        _log_release_unstored(release, ledger, bundleId=bundle_id, version=version, channel=channel)
        raise
    # Only after the conditional write succeeded: a refused publish never starts a SiL run. Never raises.
    rc_events.emit_rc_published(deps, row, version, channel, release)
    # The row is the source of truth; a failure here is repaired by the next publication of this release.
    release_objects.publish_release_objects(deps, dict(row, signedReleases=releases), channel)
    return release


def request_promotion(deps: OtaDeps, actor: Actor, bundle_id: str, version: str) -> dict:
    """QA -> PROD_REQUESTED; stores the request with the promotion content hash."""
    require_user_token(actor)
    require_group(actor, {SW_RELEASE_MANAGER})
    row = _read_bundle(deps, check_ascii_id(bundle_id, "bundleId"), check_ascii_id(version, "version"))
    if row.get("status") != BUNDLE_QA:
        raise TransitionRefused("ILLEGAL_TRANSITION", f"promotion is requested only from QA, not {row.get('status')!r}")
    req = make_request(actor, promotion_content_hash(row), deps.now_ms())
    upd = _Update()
    upd.set("status", BUNDLE_PROD_REQUESTED)
    upd.set("promotionRequest", req)
    upd.eq("status", BUNDLE_QA)
    upd.eq_or_absent("rcManifestSha256", row.get("rcManifestSha256"))
    upd.eq_or_absent("targets", row.get("targets"))
    _apply(deps.bundles, {"bundleId": bundle_id, "version": version}, upd)
    return req


def approve_promotion(deps: OtaDeps, actor: Actor, bundle_id: str, version: str) -> dict:
    """PROD_REQUESTED -> PROD after S4 and S5 pass; signs the PROD manifest inside the transition."""
    require_user_token(actor)
    row = _read_bundle(deps, check_ascii_id(bundle_id, "bundleId"), check_ascii_id(version, "version"))
    if row.get("status") != BUNDLE_PROD_REQUESTED:
        raise TransitionRefused("ILLEGAL_TRANSITION", f"bundle {row.get('status')!r} has no promotion request")
    req = row.get("promotionRequest")
    if not isinstance(req, dict):
        raise TransitionRefused("NO_REQUEST", "no promotion request stored")
    self_approved = check_approval(req, actor, promotion_content_hash(row),     # S4, S16 (D34 admin self)
                                   admin_self_approval=deps.admin_self_approval)
    tested = row.get("targets")
    tested_rc = _tested_rc_entries(row)                         # S5: the rc manifest the SiL suites ran
    _require_object_store(deps)
    approval_id = f"appr-prom-{uuid.uuid4().hex}"
    ledger: list[dict] = []
    # S5 over the prepared PROD entries, after preparation and before any sign.
    release = _sign_release(deps, row, BUNDLE_PROD, bundle_version=version.removesuffix("-rc"),
                            before_sign=lambda prod: check_sil_gate(dict(row, targets=tested_rc), prod,
                                                                    deps.gate_config),
                            approval_id=approval_id, ledger=ledger)
    approval = {"approvalId": approval_id, "sub": actor.sub,
                "federatedIds": sorted(actor.federated_ids), "approvedAtMs": deps.now_ms(),
                "requestedAtMs": req.get("requestedAtMs"), **approval_marks(actor, self_approved)}
    releases = dict(row.get("signedReleases") or {}, **{BUNDLE_PROD: release})
    upd = _Update()
    upd.set("status", BUNDLE_PROD)
    upd.set("channel", BUNDLE_PROD)
    upd.set("prodManifestSha256", release["manifestSha256"])
    upd.set("promotionApproval", approval)
    upd.set("signedReleases", releases)
    upd.eq("status", BUNDLE_PROD_REQUESTED)
    upd.eq(("promotionRequest", "contentHash"), req.get("contentHash"))
    upd.eq_or_absent("rcManifestSha256", row.get("rcManifestSha256"))
    upd.eq_or_absent("targets", tested)
    upd.eq_or_absent("installOrder", row.get("installOrder"))
    upd.eq_or_absent("rollbackPolicy", row.get("rollbackPolicy"))
    upd.eq_or_absent("silResults", row.get("silResults"))
    upd.eq_or_absent("signedReleases", row.get("signedReleases"))
    upd.append_sign_log(row, ledger)
    try:
        _apply(deps.bundles, {"bundleId": bundle_id, "version": version}, upd)
    except Exception:
        _log_release_unstored(release, ledger, bundleId=bundle_id, version=version, channel=BUNDLE_PROD)
        raise
    # After the row write (the source of truth); approve_start republishes, which repairs a partial write.
    release_objects.publish_release_objects(deps, dict(row, signedReleases=releases), BUNDLE_PROD)
    return approval


# ── Campaigns ────────────────────────────────────────────────────────────────

_CAMPAIGN_REQUIRED = ("bundleId", "bundleVersion", "model", "channel") + CAMPAIGN_CONTENT_FIELDS
MAX_RATE_PER_SECOND = 1000
CAMPAIGN_LINK_FIELDS = ("softwareCampaignId", "recallCampaignId")
"""Optional links stored at create (D19 Q12, D20): the ADP software campaign this rolls out and the recall it
remedies. Not content fields: ``update_campaign`` refuses them, so the request and approval see the values the row
was created with."""
# Security G5 cycle 1 W2: bounds that keep a campaign row well under DynamoDB's 400 KB item limit, leaving fixed
# headroom for what is appended later (haltHistory, authorizations, signLog), so a SYSTEM halt can always be written.
MAX_HALT_REASON_BYTES = 256            # one haltHistory entry's reason: printable ASCII
MAX_CAMPAIGN_CONTENT_BYTES = 64 * 1024  # CAMPAIGN_CONTENT_FIELDS serialized compactly as JSON
MAX_COHORT_VINS = 10_000               # cohort.vins entries
MAX_WAVES = 100                        # waves entries
# Security G5 cycle 2 W: bounds on the path that re-enables rollout (every resume), never on halt or cancel, so
# repeated halt/resume cannot grow the row past the room a SYSTEM halt and a cancellation need.
MAX_HALT_HISTORY = 50                  # haltHistory entries; a resume at this count refuses HALT_HISTORY_FULL
ROW_RESUME_BUDGET_BYTES = 300_000      # estimated row bytes above which a resume refuses ROW_SIZE_BUDGET (400 KB item)

# User answer 4 (D8 carried to the car): the install rules the car enforces; anything else is refused.
_RULE_BOOLS = ("requireParked", "requireIgnitionOff")
_RULE_INTS = {"maxSpeedKph": (0, 250), "minSocPct": (0, 100), "signalFreshnessMs": (1000, 3_600_000)}
_WINDOW_KEYS = frozenset({"startMinute", "endMinute"})
_MINUTE_RANGE = (0, 1439)


def _is_int(v) -> bool:
    """A JSON integer (Python ``bool`` is not one here); an integral Decimal as DynamoDB returns it counts."""
    if isinstance(v, bool):
        return False
    if isinstance(v, int):
        return True
    return isinstance(v, Decimal) and v.is_finite() and v == v.to_integral_value()


def _int_in(v, bounds: tuple[int, int]) -> bool:
    return _is_int(v) and bounds[0] <= int(v) <= bounds[1]


def check_rules(rules) -> None:
    """Raise ``INVALID_RULES`` unless *rules* is a map of only the known install rules, each of the right type
    and in range. ``{}`` is valid (the car's defaults)."""
    if not isinstance(rules, dict):
        raise OtaRefused("INVALID_RULES", "rules must be an object")
    for key, value in rules.items():
        if key in _RULE_BOOLS:
            ok = isinstance(value, bool)
        elif key in _RULE_INTS:
            ok = _int_in(value, _RULE_INTS[key])
        elif key == "installWindow":
            ok = (isinstance(value, dict) and set(value) == _WINDOW_KEYS
                  and all(_int_in(value[k], _MINUTE_RANGE) for k in _WINDOW_KEYS)
                  and int(value["startMinute"]) != int(value["endMinute"]))
        else:
            raise OtaRefused("INVALID_RULES", f"unknown install rule {key!r}")
        if not ok:
            raise OtaRefused("INVALID_RULES", f"install rule {key!r} has the wrong type or is out of range")


def check_campaign_content(content: dict) -> None:
    """Refuse bad ``rules`` (``INVALID_RULES``) and over-long ``cohort.vins`` / ``waves`` (``CONTENT_TOO_LARGE``)
    among the fields present in *content* (a create body or an edit's changes)."""
    if "rules" in content:
        check_rules(content["rules"])
    vins = content["cohort"].get("vins") if isinstance(content.get("cohort"), dict) else None
    if isinstance(vins, (list, tuple)) and len(vins) > MAX_COHORT_VINS:
        raise OtaRefused("CONTENT_TOO_LARGE", f"cohort.vins lists more than {MAX_COHORT_VINS} VINs")
    waves = content.get("waves")
    if isinstance(waves, (list, tuple)) and len(waves) > MAX_WAVES:
        raise OtaRefused("CONTENT_TOO_LARGE", f"more than {MAX_WAVES} waves")
    if "waves" in content:
        # INVALID_WAVES (400) at create/edit, not first at start: every entry needs wave == position and a size.
        cohort.wave_sizes(waves)


def check_cohort_model(campaign: dict) -> None:
    """Refuse ``COHORT_MODEL_MISMATCH`` unless ``cohort.model`` is the campaign's ``model`` (security p223 S1).

    The release, the bundle's model check and the recall link's coverage check all validate ``model``; the cars
    that get rows are selected by ``cohort.model``. Requiring the two to be equal makes those checks describe the
    cars actually offered. A cohort that is not an object or has no model has no model equal to ``model``."""
    cohort_value = campaign.get("cohort")
    cohort_model = cohort_value.get("model") if isinstance(cohort_value, dict) else None
    if not isinstance(cohort_model, str) or cohort_model != campaign.get("model"):
        raise OtaRefused("COHORT_MODEL_MISMATCH", "cohort.model must equal the campaign's model")


def check_campaign_content_size(campaign: dict) -> None:
    """Refuse (``CONTENT_TOO_LARGE``) campaign content whose compact JSON exceeds MAX_CAMPAIGN_CONTENT_BYTES."""
    content = {f: campaign.get(f) for f in CAMPAIGN_CONTENT_FIELDS}
    size = len(json.dumps(content, separators=(",", ":"), default=str).encode("utf-8"))
    if size > MAX_CAMPAIGN_CONTENT_BYTES:
        raise OtaRefused("CONTENT_TOO_LARGE", f"campaign content is {size} bytes, over {MAX_CAMPAIGN_CONTENT_BYTES}")


def _size_default(o):
    """JSON stand-in for a non-JSON value: bytes (or a boto3 ``Binary``) as a string of their base64 length,
    anything else (Decimal, sets) as ``str``."""
    raw = getattr(o, "value", o)
    if isinstance(raw, (bytes, bytearray, memoryview)):
        return "A" * (4 * ((len(raw) + 2) // 3))
    return str(o)


def estimate_row_bytes(row: dict) -> int:
    """An estimate of the row's stored size: its compact JSON, bytes counted as base64."""
    return len(json.dumps(row, separators=(",", ":"), default=_size_default).encode("utf-8"))


def check_resume_room(row: dict) -> None:
    """Refuse a resume (409, the campaign stays HALTED) when ``haltHistory`` holds MAX_HALT_HISTORY entries
    (``HALT_HISTORY_FULL``) or the row's estimated size exceeds ROW_RESUME_BUDGET_BYTES (``ROW_SIZE_BUDGET``).
    Called before any write, sign or publish on every resume path; never on halt or cancel."""
    history = row.get("haltHistory")
    count = len(history) if isinstance(history, list) else 0
    if count >= MAX_HALT_HISTORY:
        raise TransitionRefused("HALT_HISTORY_FULL", f"haltHistory holds {count} entries (cap {MAX_HALT_HISTORY}); "
                                                     "cancel this campaign and start a new one")
    size = estimate_row_bytes(row)
    if size > ROW_RESUME_BUDGET_BYTES:
        raise TransitionRefused("ROW_SIZE_BUDGET", f"campaign row is about {size} bytes, over the resume budget "
                                                   f"{ROW_RESUME_BUDGET_BYTES}; cancel and start a new campaign")


def _release_row_version(bundle_version, channel: str) -> str:
    """The bundle row a campaign's release lives on: the row version is the DEV/QA ``bundleVersion`` and the
    PROD ``bundleVersion`` plus ``-rc`` (PROD signs the row's version without ``-rc``)."""
    if not isinstance(bundle_version, str) or not bundle_version:
        raise OtaRefused("INVALID_BODY", "bundleVersion must be a string")
    return bundle_version + "-rc" if channel == BUNDLE_PROD else bundle_version


def _campaign_release_fields(deps: OtaDeps, body: dict) -> dict:
    """Copy the published release's location onto a new campaign: ``manifestKey``, ``manifestUrlHost`` (the
    release's signed ``artifactHost``) and ``fromVersions``. Refuses unless the bundle row holds a signed release
    for the campaign's channel whose digest and model are the campaign's."""
    channel = body["channel"]
    bundle_id = check_ascii_id(body.get("bundleId"), "bundleId")
    version = check_ascii_id(_release_row_version(body.get("bundleVersion"), channel), "bundleVersion")
    item = deps.bundles.get_item(Key={"bundleId": bundle_id, "version": version}, ConsistentRead=True).get("Item")
    release = ((item or {}).get("signedReleases") or {}).get(channel)
    if not item or not isinstance(release, dict):
        raise TransitionRefused("RELEASE_NOT_FOUND", f"bundle {bundle_id} {version} has no signed {channel} release")
    if release.get("manifestSha256") != body.get("manifestSha256"):
        raise TransitionRefused("RELEASE_MISMATCH", "manifestSha256 is not the signed release's")
    if item.get("model") != body.get("model"):
        raise TransitionRefused("RELEASE_MISMATCH", "model is not the bundle's")
    key, host = release.get("manifestKey"), release.get("artifactHost")
    if not isinstance(key, str) or not key or not isinstance(host, str) or not host:
        raise TransitionRefused("RELEASE_MISMATCH", "signed release has no manifestKey/artifactHost")
    targets = item.get("targets")
    if not isinstance(targets, list) or not targets or not all(isinstance(t, dict) for t in targets):
        raise TransitionRefused("RELEASE_MISMATCH", "bundle has no targets")
    from_versions = {}
    for t in targets:
        tid, fv = t.get("targetId"), t.get("fromVersion")
        if not isinstance(tid, str) or not isinstance(fv, str) or tid in from_versions:
            raise TransitionRefused("RELEASE_MISMATCH", "bundle target lacks targetId/fromVersion")
        from_versions[tid] = fv
    return {"manifestKey": key, "manifestUrlHost": host, "fromVersions": from_versions}


def _publish_campaign_release(deps: OtaDeps, campaign: dict) -> None:
    """(Re)write the campaign's release objects from the bundle row; refuses unless the row still holds the
    release the campaign was created against."""
    channel = campaign.get("channel")
    version = _release_row_version(campaign.get("bundleVersion"), channel)
    item = deps.bundles.get_item(Key={"bundleId": campaign.get("bundleId"), "version": version},
                                 ConsistentRead=True).get("Item")
    release = ((item or {}).get("signedReleases") or {}).get(channel)
    if not item or not isinstance(release, dict):
        raise TransitionRefused("RELEASE_NOT_FOUND", "the campaign's signed release is not on the bundle row")
    if (release.get("manifestSha256") != campaign.get("manifestSha256")
            or release.get("manifestKey") != campaign.get("manifestKey")):
        raise TransitionRefused("RELEASE_MISMATCH", "the bundle's signed release is not the campaign's")
    release_objects.publish_release_objects(deps, item, channel)


def _require_object_store(deps: OtaDeps) -> None:
    if deps.put_object_once is None:
        raise TransitionRefused("NO_OBJECT_STORE", "no object store configured")


def create_campaign(deps: OtaDeps, actor: Actor, body: dict) -> dict:
    """Write a CREATED row; condition ``attribute_not_exists(campaignId)``."""
    if not isinstance(body, dict):
        raise OtaRefused("INVALID_BODY", "body must be an object")
    campaign_id = check_ascii_id(body.get("campaignId"), "campaignId")   # D31: caller-supplied, 64-byte ASCII
    require_user_token(actor)
    require_group(actor, {OTA_CAMPAIGN_OPERATOR})
    missing = [f for f in _CAMPAIGN_REQUIRED if f not in body]
    if missing:
        raise OtaRefused("INVALID_BODY", f"missing campaign fields: {', '.join(missing)}")
    if body.get("channel") not in ("DEV", "QA", "PROD"):
        raise OtaRefused("INVALID_BODY", "channel must be DEV, QA or PROD")
    rate = body.get("ratePerSecond")
    if "ratePerSecond" in body and (isinstance(rate, bool) or not isinstance(rate, (int, float, Decimal))
                                    or not 0 < rate <= MAX_RATE_PER_SECOND):
        raise OtaRefused("INVALID_BODY", f"ratePerSecond must be a number in (0, {MAX_RATE_PER_SECOND}]")
    check_campaign_content(body)
    check_campaign_content_size(body)
    check_cohort_model(body)
    release_fields = _campaign_release_fields(deps, body)
    row = {f: copy.deepcopy(body[f]) for f in _CAMPAIGN_REQUIRED}
    row.update(release_fields)
    for link in CAMPAIGN_LINK_FIELDS:   # optional; set at create only, never edited (T7.3, T7.5)
        if body.get(link) is not None:
            row[link] = check_ascii_id(body[link], link)
    if "recallCampaignId" in row:   # D-223b: an issued recall that covers this model; fails closed
        recall_link.check_recall_link(deps.read_recall_index, deps.now_ms(), row["recallCampaignId"], row["model"])
    if "ratePerSecond" in body:
        row["ratePerSecond"] = Decimal(str(rate)) if isinstance(rate, float) else rate   # DynamoDB has no float
    row.update({"campaignId": campaign_id, "status": CAMPAIGN_CREATED, "haltHistory": [],
                "createdBy": actor.sub, "createdAtMs": deps.now_ms()})
    try:
        deps.campaigns.put_item(Item=row, ConditionExpression="attribute_not_exists(#c)",
                                ExpressionAttributeNames={"#c": "campaignId"})
    except ClientError as e:
        _reraise_condition(e, "campaign already exists")
    return row


def update_campaign(deps: OtaDeps, actor: Actor, campaign_id: str, changes: dict) -> dict:
    """Edit content fields while CREATED or START_REQUESTED (an edit invalidates a stored request)."""
    require_user_token(actor)
    require_group(actor, {OTA_CAMPAIGN_OPERATOR})
    if not isinstance(changes, dict) or not changes:
        raise OtaRefused("INVALID_BODY", "changes must be a non-empty object")
    bad = [k for k in changes if k not in CAMPAIGN_CONTENT_FIELDS]
    if bad:
        raise OtaRefused("INVALID_BODY", f"fields not editable: {', '.join(sorted(bad))}")
    check_campaign_content(changes)   # rules, VIN and wave counts of the edit, before any read or write
    row = _read_campaign(deps, campaign_id)
    status = row.get("status")
    if status not in (CAMPAIGN_CREATED, CAMPAIGN_START_REQUESTED):
        raise TransitionRefused("ILLEGAL_TRANSITION", f"campaign {status!r} cannot be edited")
    check_campaign_content_size(dict(row, **changes))   # the content the row holds after the edit
    check_cohort_model(dict(row, **changes))             # S1: the edited cohort still selects the row's model
    upd = _Update()
    for k, v in changes.items():
        upd.set(k, copy.deepcopy(v))
    upd.eq("status", status)
    _require_content_unchanged(upd, row)
    if status == CAMPAIGN_START_REQUESTED:
        # S16: the stored request no longer describes the content; drop it and return to CREATED.
        upd.set("status", CAMPAIGN_CREATED)
        upd.set("startRequest", None)
        upd.eq(("startRequest", "contentHash"), (row.get("startRequest") or {}).get("contentHash"))
    _apply(deps.campaigns, {"campaignId": campaign_id}, upd)
    return dict(row, **changes, status=CAMPAIGN_CREATED, startRequest=None)


def request_start(deps: OtaDeps, actor: Actor, campaign_id: str) -> dict:
    """CREATED -> START_REQUESTED. Resolves the frozen cohort into the VIN-to-wave assignment and the remainder
    (written to S3, overwriting a previous request's while the row is CREATED, W5) and stores the request with
    the hash of the campaign content plus the per-wave Merkle roots (``waveRoots``, D26 C2.1, D27 W1) and the
    remainder's root (``remainderRoot``), so the approval is bound to the cars that get signed."""
    require_user_token(actor)
    require_group(actor, {OTA_CAMPAIGN_OPERATOR})
    row = _read_campaign(deps, campaign_id)
    if row.get("status") != CAMPAIGN_CREATED:
        raise TransitionRefused("ILLEGAL_TRANSITION", f"start is requested only from CREATED, not {row.get('status')!r}")
    if "recallCampaignId" in row:   # security p223 S3: the recall is still issued and covers the model; no write yet
        recall_link.check_recall_link(deps.read_recall_index, deps.now_ms(), row["recallCampaignId"], row.get("model"))
    waves, remainder = cohort.resolve_with_remainder(deps, row)   # refuses (no write) on no source, bad waves
    roots = cohort.wave_roots(waves)                               # or an empty wave
    rest_root = cohort.remainder_root(remainder)
    counts = {str(n): len(vins) for n, vins in enumerate(waves, 1)}   # cycle 3 W1: the approved prefix length
    cohort.write_assignments(deps, campaign_id, waves, remainder)  # refuses unless the row is still CREATED
    req = make_request(actor, campaign_start_hash(row, roots, rest_root, counts), deps.now_ms())
    req["waveRoots"] = roots
    req["remainderRoot"] = rest_root
    req["waveCounts"] = counts
    upd = _Update()
    upd.set("status", CAMPAIGN_START_REQUESTED)
    upd.set("startRequest", req)
    upd.eq("status", CAMPAIGN_CREATED)
    _require_content_unchanged(upd, row)
    _apply(deps.campaigns, {"campaignId": campaign_id}, upd)
    return req


def approve_start(deps: OtaDeps, actor: Actor, campaign_id: str) -> dict:
    """START_REQUESTED -> RUNNING after S4/S16; conditional on status and stored content hash.
    Signs wave 1's WaveAuthorization (D27 W1).

    Retried on a RUNNING row by the recorded start approver (the sign or publish after the RUNNING write failed):
    ``signing.ensure_wave_authorization`` signs wave 1 if it has no authorization, else republishes it."""
    require_user_token(actor)
    row = _read_campaign(deps, campaign_id)
    if row.get("status") == CAMPAIGN_RUNNING:
        return _retry_start(deps, actor, row)
    if row.get("status") != CAMPAIGN_START_REQUESTED:
        raise TransitionRefused("ILLEGAL_TRANSITION", f"campaign {row.get('status')!r} has no start request")
    req = row.get("startRequest")
    if not isinstance(req, dict):
        raise TransitionRefused("NO_REQUEST", "no start request stored")
    self_approved = check_approval(req, actor, campaign_start_hash(row, req.get("waveRoots"), req.get("remainderRoot"),
                                                                   req.get("waveCounts")),   # S4, S16, roots, counts
                                   admin_self_approval=deps.admin_self_approval)
    # The assignment the cars are signed over must be the one approved: re-read and compare every wave's
    # root and the remainder's before any write or sign (D27 W1, review G5 cycle 2).
    roots = cohort.check_assignments(deps, campaign_id, row.get("waves"), req.get("waveRoots"))
    cohort.check_remainder(deps, campaign_id, req.get("remainderRoot"))
    now = deps.now_ms()
    approval = {"approvalId": f"appr-start-{uuid.uuid4().hex}", "sub": actor.sub,
                "federatedIds": sorted(actor.federated_ids), "approvedAtMs": now,
                "requestedAtMs": req.get("requestedAtMs"), **approval_marks(actor, self_approved)}
    running = dict(row, status=CAMPAIGN_RUNNING, startApproval=approval)
    # Build wave 1's authorization before the transition so a bad row (no VINs, bad digest) refuses
    # with nothing written.
    msg = signing.build_wave_authorization(running, 1, roots["1"],
                                           approval["approvalId"], now, now + signing.MAX_WAVE_WINDOW_MS, now)
    _publish_campaign_release(deps, row)    # repair: the release objects exist before the campaign runs
    upd = _Update()
    upd.set("status", CAMPAIGN_RUNNING)
    upd.set("startApproval", approval)
    upd.eq("status", CAMPAIGN_START_REQUESTED)
    upd.eq(("startRequest", "contentHash"), req.get("contentHash"))
    _require_content_unchanged(upd, row)
    upd.eq_or_absent("haltHistory", row.get("haltHistory"))
    upd.absent("authorizations")
    _apply(deps.campaigns, {"campaignId": campaign_id}, upd)
    # D27 W1 through the signing module's conditional store (RUNNING, no halt, wave 1 absent).
    # The root signed is the approved wave 1 root (compared above), so it covers the approved count of VINs.
    signing._sign_store_publish(deps, running, 1, msg, first_not_before_ms=now, prev=None, kind="start",
                                signed_vin_count=signing._as_int((req.get("waveCounts") or {}).get("1")))
    return approval


def _retry_start(deps: OtaDeps, actor: Actor, row: dict) -> dict:
    """A repeated start approval on a RUNNING row: only the recorded approver; signs nothing new beyond wave 1."""
    require_group(actor, ELIGIBLE_APPROVER_GROUPS)   # security G5 cycle 1 W1: a native user is refused here too
    approval = row.get("startApproval")
    if not isinstance(approval, dict) or not approval.get("sub") or approval.get("sub") != actor.sub:
        raise TransitionRefused("ILLEGAL_TRANSITION", "campaign is RUNNING; only its start approver can retry")
    signing.ensure_wave_authorization(deps, row["campaignId"], 1)
    return approval


def _publish_halted(deps: OtaDeps, campaign_id: str, entry: dict) -> None:
    wave = signing._as_int(entry.get("wave"), strict=True)
    deps.control.publish({"type": "WaveHalted", "key": f"{campaign_id}#{wave}#HALT", "campaignId": campaign_id,
                          "wave": wave, "decidedAtMs": signing._as_int(entry.get("decidedAtMs"), strict=True),
                          "holdIssuedAtMs": signing._as_int(entry.get("holdIssuedAtMs"), strict=True)})


def _publish_cancelled(deps: OtaDeps, campaign_id: str, cancel: dict) -> None:
    deps.control.publish({"type": "CampaignCancelled", "key": f"{campaign_id}#CANCEL", "campaignId": campaign_id,
                          "issuedAtMs": signing._as_int(cancel.get("issuedAtMs"), strict=True)})


def _newest_issued_at(authorizations) -> int | None:
    """Newest ``issued_at_ms`` over every stored authorization of the campaign."""
    found = [signing._parse(a).issued_at_ms for a in (authorizations or {}).values() if isinstance(a, dict)]
    return max(found, default=None)


def halt_campaign(deps: OtaDeps, actor: Actor, campaign_id: str, wave: int, reason: str) -> dict:
    """RUNNING -> HALTED (operator halt); appends ``{wave, kind: OPERATOR, decidedAtMs, holdIssuedAtMs, ...}`` to
    haltHistory in one conditional write, then publishes ``WaveHalted`` to ota-control (D7, D30).

    ``holdIssuedAtMs`` is strictly later than every authorization stored for the wave: it is
    ``max(now, newest stored issued_at_ms + 1)`` and the write is conditional on the stored authorizations being
    unchanged, so an authorization stored after the read makes the halt write fail (no clock-skew assumption).

    Idempotent: on a HALTED row whose wave already has an open halt, the stored entry's ``WaveHalted`` is
    republished (same ``decidedAtMs``/``holdIssuedAtMs``) and nothing is written."""
    require_user_token(actor)
    require_group(actor, {OTA_CAMPAIGN_OPERATOR})
    wave = signing._wave_number(wave)
    if (not isinstance(reason, str) or not 1 <= len(reason) <= MAX_HALT_REASON_BYTES
            or any(not (0x20 <= ord(c) <= 0x7E) for c in reason)):
        raise OtaRefused("INVALID_REASON", f"reason must be 1..{MAX_HALT_REASON_BYTES} printable ASCII bytes")
    row = _read_campaign(deps, campaign_id)
    if row.get("status") == CAMPAIGN_HALTED:
        open_for_wave = [h for h in row.get("haltHistory") or [] if isinstance(h, dict)
                         and h.get("clearedAtMs") is None and signing._as_int(h.get("wave")) == wave
                         and signing._as_int(h.get("holdIssuedAtMs")) is not None]
        if open_for_wave:
            _publish_halted(deps, campaign_id, open_for_wave[-1])
            return open_for_wave[-1]
    if row.get("status") != CAMPAIGN_RUNNING:
        raise TransitionRefused("ILLEGAL_TRANSITION", f"campaign {row.get('status')!r} cannot be halted")
    now = deps.now_ms()
    stored = (row.get("authorizations") or {}).get(str(wave))
    newest = signing._parse(stored).issued_at_ms if isinstance(stored, dict) else None
    hold = now if newest is None else max(now, newest + 1)
    entry = {"wave": wave, "kind": HALT_OPERATOR, "sub": actor.sub, "reason": reason, "decidedAtMs": now,
             "holdIssuedAtMs": hold}
    upd = _Update()
    upd.set("status", CAMPAIGN_HALTED)
    upd.set("haltHistory", list(row.get("haltHistory") or []) + [entry])
    upd.eq("status", CAMPAIGN_RUNNING)
    upd.eq_or_absent("haltHistory", row.get("haltHistory"))
    upd.eq_or_absent("authorizations", row.get("authorizations"))
    _apply(deps.campaigns, {"campaignId": campaign_id}, upd)
    _publish_halted(deps, campaign_id, entry)
    return entry


def resume_campaign(deps: OtaDeps, actor: Actor, campaign_id: str) -> dict:
    """HALTED -> RUNNING by a single operator; refused (``SYSTEM_HALT_NEEDS_APPROVAL``) when the
    open halt is a system halt (D26 C2.3). Records a resume approval row (D28 W2).
    Retried on a RUNNING row with a resume approval (this route or ``approve_resume``): re-runs the ensure step for
    that approval's waves (sign what is still older than its HOLD, republish the rest); nothing else is written."""
    require_user_token(actor)
    require_group(actor, {OTA_CAMPAIGN_OPERATOR})
    row = _read_campaign(deps, campaign_id)
    retried = _retry_resume(deps, row)
    if retried is not None:
        return retried
    open_halts = _open_halts(row)
    if any(h.get("kind") != HALT_OPERATOR for h in open_halts):
        raise TransitionRefused("SYSTEM_HALT_NEEDS_APPROVAL", "a system halt is resumed only by a two-person approval")
    return _resume(deps, actor, row, open_halts, RESUME_SINGLE_OPERATOR, request=None)


def request_resume(deps: OtaDeps, actor: Actor, campaign_id: str) -> dict:
    """Store a resume request for a system-halted campaign (status stays HALTED)."""
    require_user_token(actor)
    require_group(actor, {OTA_CAMPAIGN_OPERATOR})
    row = _read_campaign(deps, campaign_id)
    _open_halts(row)
    check_resume_room(row)   # security G5 cycle 2: a request the cap would refuse at approval is refused now
    req = make_request(actor, _resume_hash(row), deps.now_ms())
    upd = _Update()
    upd.set("resumeRequest", req)
    upd.eq("status", CAMPAIGN_HALTED)
    upd.eq_or_absent("haltHistory", row.get("haltHistory"))
    _require_content_unchanged(upd, row)
    _apply(deps.campaigns, {"campaignId": campaign_id}, upd)
    return req


def approve_resume(deps: OtaDeps, actor: Actor, campaign_id: str) -> dict:
    """HALTED -> RUNNING after a second person approves the stored resume request."""
    require_user_token(actor)
    row = _read_campaign(deps, campaign_id)
    retried = _retry_resume(deps, row)
    if retried is not None:
        return retried
    open_halts = _open_halts(row)
    req = row.get("resumeRequest")
    if not isinstance(req, dict):
        raise TransitionRefused("NO_REQUEST", "no resume request stored")
    self_approved = check_approval(req, actor, _resume_hash(row),   # second federated person, same halt state
                                   admin_self_approval=deps.admin_self_approval)
    return _resume(deps, actor, row, open_halts, RESUME_TWO_PERSON, request=req, self_approved=self_approved)


def cancel_campaign(deps: OtaDeps, actor: Actor, campaign_id: str) -> dict:
    """CREATED | START_REQUESTED | RUNNING | HALTED -> CANCELLED.

    The CANCEL watermark ``cancellation.issuedAtMs`` is ``max(now, newest stored authorization issuedAt + 1)``,
    stored in the same conditional write (``authorizations`` unchanged since the read, D27 W2), then published.
    Idempotent: on a CANCELLED row with a stored ``cancellation.issuedAtMs`` the same ``CampaignCancelled`` is
    republished and nothing is written."""
    require_user_token(actor)
    require_group(actor, {OTA_CAMPAIGN_OPERATOR})
    row = _read_campaign(deps, campaign_id)
    status = row.get("status")
    stored = row.get("cancellation")
    if (status == CAMPAIGN_CANCELLED and isinstance(stored, dict)
            and signing._as_int(stored.get("issuedAtMs")) is not None):
        _publish_cancelled(deps, campaign_id, stored)
        return stored
    if not is_legal_campaign_transition(status, CAMPAIGN_CANCELLED):
        raise TransitionRefused("ILLEGAL_TRANSITION", f"campaign {status!r} cannot be cancelled")
    now = deps.now_ms()
    newest = _newest_issued_at(row.get("authorizations"))
    issued = now if newest is None else max(now, newest + 1)
    cancel = {"sub": actor.sub, "cancelledAtMs": now, "issuedAtMs": issued}
    upd = _Update()
    upd.set("status", CAMPAIGN_CANCELLED)
    upd.set("cancellation", cancel)
    upd.eq("status", status)
    upd.eq_or_absent("authorizations", row.get("authorizations"))
    _apply(deps.campaigns, {"campaignId": campaign_id}, upd)
    _publish_cancelled(deps, campaign_id, cancel)
    return cancel


# ── internals ────────────────────────────────────────────────────────────────


class _Update:
    """One conditional UpdateItem: SET assignments plus AND-ed conditions."""

    def __init__(self):
        self.sets: dict[str, object] = {}
        self.appends: dict[str, list] = {}
        self.conds: list[str] = []
        self.names: dict[str, str] = {}
        self.values: dict = {}

    def _path(self, path) -> str:
        parts = (path,) if isinstance(path, str) else path
        out = []
        for p in parts:
            alias = next((a for a, n in self.names.items() if n == p), None)
            if alias is None:
                alias = f"#n{len(self.names)}"
                self.names[alias] = p
            out.append(alias)
        return ".".join(out)

    def _value(self, v) -> str:
        ph = f":v{len(self.values)}"
        self.values[ph] = v
        return ph

    def set(self, attr: str, value) -> None:
        self.sets[attr] = value

    def eq(self, path, value) -> None:
        self.conds.append(f"{self._path(path)} = {self._value(value)}")

    def absent(self, path) -> None:
        self.conds.append(f"attribute_not_exists({self._path(path)})")

    def eq_or_absent(self, path, value) -> None:
        """The attribute still holds what the read saw (absent if the read saw nothing)."""
        if value is None:
            self.absent(path)
        else:
            self.eq(path, value)

    def append_sign_log(self, row: dict, entries: list[dict]) -> None:
        """Append *entries* to ``signLog`` in this store, conditioned on room for them (``signing.SIGN_LOG_MAX``)."""
        self.appends["signLog"] = list(entries)
        if isinstance(row.get("signLog"), list):
            self.conds.append(f"size({self._path('signLog')}) <= {self._value(signing.SIGN_LOG_MAX - len(entries))}")
        else:
            self.absent("signLog")

    def expression(self) -> str:
        parts = [f"{self._path(a)} = {self._value(v)}" for a, v in self.sets.items()]
        for a, items in self.appends.items():
            p = self._path(a)
            parts.append(f"{p} = list_append(if_not_exists({p}, {self._value([])}), {self._value(items)})")
        return "SET " + ", ".join(parts)


def _apply(table, key: dict, upd: _Update) -> None:
    expr = upd.expression()
    try:
        table.update_item(Key=key, UpdateExpression=expr, ConditionExpression=" AND ".join(upd.conds),
                          ExpressionAttributeNames=upd.names, ExpressionAttributeValues=upd.values)
    except ClientError as e:
        _reraise_condition(e, "row changed since it was read")


def _reraise_condition(e: ClientError, message: str):
    if e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
        raise TransitionRefused("CONDITION_FAILED", message) from None
    raise e


def _read_bundle(deps: OtaDeps, bundle_id: str, version: str) -> dict:
    row = deps.bundles.get_item(Key={"bundleId": bundle_id, "version": version}, ConsistentRead=True).get("Item")
    if not row:
        raise TransitionRefused("NOT_FOUND", f"bundle {bundle_id} {version} not found")
    return row


def _read_campaign(deps: OtaDeps, campaign_id: str) -> dict:
    check_ascii_id(campaign_id, "campaignId")
    row = deps.campaigns.get_item(Key={"campaignId": campaign_id}, ConsistentRead=True).get("Item")
    if not row:
        raise TransitionRefused("NOT_FOUND", f"campaign {campaign_id} not found")
    return row


def _require_content_unchanged(upd: _Update, row: dict) -> None:
    """Condition on every content field the hash covers (D26 C2.1), so the write lands only on the content read."""
    for f in CAMPAIGN_CONTENT_FIELDS:
        upd.eq_or_absent(f, row.get(f))


def _open_halts(row: dict) -> list[dict]:
    if row.get("status") != CAMPAIGN_HALTED:
        raise TransitionRefused("ILLEGAL_TRANSITION", f"campaign {row.get('status')!r} is not halted")
    halts = [h for h in row.get("haltHistory") or [] if isinstance(h, dict) and h.get("clearedAtMs") is None]
    if not halts:
        raise TransitionRefused("NOT_HALTED", "campaign has no open halt")
    return halts


def _resume_hash(row: dict) -> str:
    """A resume request is bound to the campaign content and to the halt state it was made against."""
    raw = json.dumps({"campaign": campaign_content_hash(row), "haltHistory": row.get("haltHistory") or []},
                     sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _resume(deps: OtaDeps, actor: Actor, row: dict, open_halts: list[dict], kind: str,
            request: dict | None, self_approved: bool = False) -> dict:
    """Clear the open halts and record the resume approval row in one conditional write, then sign
    each resumed wave that has an authorization (D27 W2, D28). Refused first (nothing written, signed or published)
    when the row has no room for another resume (``check_resume_room``)."""
    check_resume_room(row)
    now = deps.now_ms()
    waves = sorted({signing._wave_number(h.get("wave")) for h in open_halts})
    approval = {"approvalId": f"appr-resume-{uuid.uuid4().hex}", "sub": actor.sub, "kind": kind, "waves": waves,
                "federatedIds": sorted(actor.federated_ids), "approvedAtMs": now,
                **approval_marks(actor, self_approved)}
    history = [dict(h, clearedAtMs=now) if isinstance(h, dict) and h.get("clearedAtMs") is None else h
               for h in row.get("haltHistory") or []]
    upd = _Update()
    upd.set("status", CAMPAIGN_RUNNING)
    upd.set("haltHistory", history)
    upd.set("resumeApprovals", list(row.get("resumeApprovals") or []) + [approval])
    upd.eq("status", CAMPAIGN_HALTED)
    upd.eq_or_absent("haltHistory", row.get("haltHistory"))
    upd.eq_or_absent("resumeApprovals", row.get("resumeApprovals"))
    if request is not None:
        upd.set("resumeRequest", None)
        upd.eq(("resumeRequest", "contentHash"), request.get("contentHash"))
        _require_content_unchanged(upd, row)
    # Review G5 cycle 4 W2: a resumed wave that will be re-signed is checked against the approved assignment
    # (wave N's tail rule included) before the write, so a mismatch refuses with the row still HALTED.
    # ``signing.sign_on_resume`` repeats the check as the last guard.
    auths = row.get("authorizations") or {}
    for wave in waves:
        if str(wave) in auths:
            eligible, earlier = signing.wave_n_tail(deps, row, wave)
            signing.check_approved_assignment(row, wave, deps.assignments.vins(row["campaignId"], wave),
                                              resolved_minus_remainder=eligible, earlier_vins=earlier)
    _apply(deps.campaigns, {"campaignId": row["campaignId"]}, upd)
    next_wave = _ensure_resumed(deps, row["campaignId"], waves, row.get("authorizations") or {},
                                approval["approvalId"])
    return approval if next_wave is None else dict(approval, nextWave=next_wave)


def _ensure_resumed(deps: OtaDeps, campaign_id: str, waves: list[int], auths: dict, approval_id: str) -> dict | None:
    """Ensure every resumed wave that was opened has an authorization newer than its HOLD (sign or republish).
    A wave without an authorization was never opened; on_wave_ready opens it (D29), and after the resumed waves
    the first unopened wave is opened when its ``WAVE_READY`` is on the row (``_ready_wave``). One failing
    wave does not skip the others; the first failure is raised after all were tried.

    The resume has committed by now, so a refusal to open the next wave is reported, not raised (review G5
    cycle 3 W2): it is logged, counted (EMF ``ControlRefused``) and returned as ``{"wave": n, "refused": code}``
    for the caller's ``nextWave``. Any other error (KMS, DynamoDB) still raises so a retry repairs it."""
    errors = []
    for wave in waves:
        if str(wave) not in auths:
            continue
        try:
            signing.ensure_wave_authorization(deps, campaign_id, wave, resume_approval_id=approval_id)
        except Exception as e:  # noqa: BLE001  (re-raised below)
            errors.append(e)
    next_wave = None
    try:
        n = _ready_wave(deps, campaign_id)
        if n is not None:
            try:
                signing.ensure_wave_authorization(deps, campaign_id, n)
            except OtaRefused as e:
                next_wave = {"wave": n, "refused": e.code}
                log.warning(json.dumps({"event": "ota_resume_next_wave_refused", "campaignId": campaign_id,
                                        "wave": n, "code": e.code}, sort_keys=True))
                control._emit_control_refused(deps, campaign_id, n, e.code)
    except Exception as e:  # noqa: BLE001  (re-raised below)
        errors.append(e)
    if errors:
        raise errors[0]
    return next_wave


def _ready_wave(deps: OtaDeps, campaign_id: str) -> int | None:
    """The wave a resume opens (review G5 cycle 2 W4): a ``WaveReady`` acknowledged and dropped during a halt is
    not re-sent (the status app emits READY once), so after a resume the first wave without an authorization is
    opened through ``signing.ensure_wave_authorization`` when ``WAVE_READY#<n>`` is on the row. That path re-checks
    the evidence and refuses a halt; it adds no signing path. None when that wave has no ``WAVE_READY``."""
    row = _read_campaign(deps, campaign_id)
    auths = row.get("authorizations") or {}
    pending = [n for n in range(2, len(row.get("waves") or []) + 1) if str(n) not in auths]
    if pending and f"WAVE_READY#{pending[0]}" in row:
        return pending[0]
    return None


def _retry_resume(deps: OtaDeps, row: dict) -> dict | None:
    """A repeated resume on a RUNNING row: re-run the ensure step for the latest resume approval's waves.
    None if the row has no resume approval (the caller refuses as before)."""
    approvals = [a for a in row.get("resumeApprovals") or [] if isinstance(a, dict) and a.get("approvalId")]
    if row.get("status") != CAMPAIGN_RUNNING or not approvals:
        return None
    last = approvals[-1]
    waves = sorted({signing._wave_number(w) for w in last.get("waves") or []})
    next_wave = _ensure_resumed(deps, row["campaignId"], waves, row.get("authorizations") or {}, last["approvalId"])
    return last if next_wave is None else dict(last, nextWave=next_wave)


# ── Manifest and software headers (D9, D26 C1.1) ─────────────────────────────


def _software_version(version: str) -> int:
    m = _VERSION_RE.match(version or "")
    if not m:
        raise TransitionRefused("INVALID_VERSION", f"target version {version!r} is not MAJOR.MINOR.PATCH")
    major, minor, patch = (int(x) for x in m.groups()[:3])
    return major * 1_000_000 + minor * 1_000 + patch


CATALOG_FINAL = "FINAL"
BANK_LAYOUTS = ("single", "dual")   # catalog row bankLayout: a "single" target ships its fromVersion rollback image
_CATALOG_BOUND = ("artifactKey", "sha256", "headerDigest")   # a bundle target that names these must agree


def _catalog_entry(deps: OtaDeps, target: dict) -> dict:
    """The FINAL sw-catalog row for (targetId, toVersion); refused (CATALOG_ROW_MISSING) otherwise. Header fields
    come only from this row, never from the bundle target or a default."""
    package_id, version = target.get("targetId"), target.get("toVersion")
    if not isinstance(package_id, str) or not isinstance(version, str):
        raise TransitionRefused("CATALOG_ROW_MISSING", "bundle target has no targetId/toVersion")
    item = deps.catalog.get_item(Key={"packageId": package_id, "version": version}, ConsistentRead=True).get("Item")
    if not item or item.get("status") != CATALOG_FINAL:
        raise TransitionRefused("CATALOG_ROW_MISSING", f"no FINAL catalog row for {package_id} {version}")
    for k in _CATALOG_BOUND:
        if k in target and target[k] != item.get(k):
            raise TransitionRefused("CATALOG_MISMATCH", f"target {package_id} {k} differs from the catalog row")
    return item


def _header_fields(entry: dict) -> dict:
    try:
        block_id, counter = entry["blockId"], entry["rollbackCounter"]
        if isinstance(block_id, bool) or isinstance(counter, bool):
            raise TypeError
        return {"blockId": int(block_id), "rollbackCounter": int(counter),
                "hardwareIds": list(entry.get("hardwareIds") or []),
                "addressRanges": list(entry.get("addressRanges") or [])}
    except (KeyError, TypeError, ValueError):
        raise TransitionRefused("INVALID_CATALOG_ROW", "catalog row lacks an integer blockId/rollbackCounter") from None


def _encode_header(channel: str, target: dict, fields: dict) -> bytes:
    """*target* supplies ``targetId``, ``toVersion`` and the 32-byte ``headerDigest`` (a catalog row qualifies)."""
    data = bytes.fromhex(target.get("headerDigest") or "")
    if len(data) != 32:
        raise TransitionRefused("INVALID_TARGET", f"target {target.get('targetId')!r} has no 32-byte headerDigest")
    hw_ids, ranges = fields["hardwareIds"], fields["addressRanges"]
    if len(hw_ids) > 4 or len(ranges) > 8:
        raise TransitionRefused("INVALID_TARGET", "too many hardware IDs or address ranges for a software header")
    out = bytearray(_HEADER_MAGIC)
    out += _HEADER_FORMAT.to_bytes(2, "big") + fields["blockId"].to_bytes(2, "big")
    out += _software_version(target.get("toVersion")).to_bytes(4, "big") + fields["rollbackCounter"].to_bytes(4, "big")
    out += bytes([_CHANNEL_CODE[channel], len(hw_ids), len(ranges), 0])
    for hw in hw_ids:
        raw = str(hw).encode("ascii")
        if len(raw) > _HW_ID_LEN:
            raise TransitionRefused("INVALID_TARGET", "hardware ID longer than 32 bytes")
        out += raw.ljust(_HW_ID_LEN, b"\x00")
    for r in ranges:
        out += int(r["addr"]).to_bytes(4, "big") + int(r["len"]).to_bytes(4, "big")
    out += data
    return bytes(out)


def _check_bundle_order(targets, install_order, policy) -> None:
    """``installOrder`` is a permutation of the bundle's targetIds and ``rollbackPolicy`` one of ROLLBACK_POLICIES,
    as the car's manifest parser requires (SDV ``manifest_parser.cpp``)."""
    ids = [t.get("targetId") for t in targets or [] if isinstance(t, dict)]
    if not ids or len(set(ids)) != len(ids) or not all(isinstance(i, str) and i for i in ids):
        raise TransitionRefused("INVALID_TARGET", "bundle targets need unique, non-empty targetIds")
    if (not isinstance(install_order, list) or not all(isinstance(i, str) for i in install_order)
            or len(install_order) != len(ids) or set(install_order) != set(ids)):
        raise TransitionRefused("INVALID_INSTALL_ORDER", "installOrder must list every targetId exactly once")
    if policy not in ROLLBACK_POLICIES:
        raise TransitionRefused("INVALID_ROLLBACK_POLICY", "rollbackPolicy must be 'perTarget' or 'bundle'")


def _positive_int(value, name: str) -> int:
    if isinstance(value, bool):
        raise TransitionRefused("INVALID_CATALOG_ROW", f"catalog row {name} is not an integer")
    try:
        n = int(value)                                # DynamoDB returns Decimal
    except (TypeError, ValueError):
        raise TransitionRefused("INVALID_CATALOG_ROW", f"catalog row {name} is not an integer") from None
    if n != value or n <= 0:
        raise TransitionRefused("INVALID_CATALOG_ROW", f"catalog row {name} must be a positive integer")
    return n


def _artifact_entry(target_id: str, entry: dict, header: bytes) -> dict:
    """Manifest ``artifacts[]`` entry from a FINAL catalog row (size and ranges computed at finalize)."""
    size, range_bytes = _positive_int(entry.get("size"), "size"), _positive_int(entry.get("rangeBytes"), "rangeBytes")
    ranges = entry.get("rangeSha256")
    if (not isinstance(ranges, list) or len(ranges) != -(-size // range_bytes)
            or not all(isinstance(r, str) and _HEX64_RE.match(r) for r in ranges)):
        raise TransitionRefused("INVALID_CATALOG_ROW", f"catalog row {target_id} rangeSha256 does not cover size")
    for k in ("artifactKey", "sha256"):
        if not isinstance(entry.get(k), str) or not entry[k]:
            raise TransitionRefused("INVALID_CATALOG_ROW", f"catalog row {target_id} has no {k}")
    if not _HEX64_RE.match(entry["sha256"]):
        raise TransitionRefused("INVALID_CATALOG_ROW", f"catalog row {target_id} sha256 is not 64 lowercase hex")
    return {"targetId": target_id, "artifactKey": entry["artifactKey"], "size": size, "sha256": entry["sha256"],
            "rangeBytes": range_bytes, "rangeSha256": list(ranges), "headerSha256": hashlib.sha256(header).hexdigest()}


def _bank_layout(entry: dict, target_id) -> str:
    layout = entry.get("bankLayout")
    if not isinstance(layout, str) or layout not in BANK_LAYOUTS:
        raise TransitionRefused("INVALID_CATALOG_ROW", f"catalog row {target_id} has no bankLayout 'single'/'dual'")
    return layout


def _rollback_entry(deps: OtaDeps, target: dict, model: str, model_prefix: str, to_row: dict) -> dict:
    """The FINAL sw-catalog row (targetId, fromVersion) a single-bank target keeps as its rollback image (W4 A).
    Missing or not FINAL -> NO_ROLLBACK_IMAGE; another model, a key outside the model prefix, a bank layout
    other than ``single`` or another ``blockId`` than the toVersion row's -> ROLLBACK_IMAGE_MISMATCH."""
    package_id, version = target.get("targetId"), target.get("fromVersion")
    if not isinstance(version, str) or not version:
        raise TransitionRefused("INVALID_TARGET", f"target {package_id!r} has no fromVersion")
    item = deps.catalog.get_item(Key={"packageId": package_id, "version": version}, ConsistentRead=True).get("Item")
    if not item or item.get("status") != CATALOG_FINAL:
        raise TransitionRefused("NO_ROLLBACK_IMAGE", f"no FINAL catalog row for rollback image {package_id} {version}")
    key = item.get("artifactKey")
    if (item.get("model") != model or not isinstance(key, str) or not key.startswith(model_prefix)
            or item.get("bankLayout") != "single" or item.get("blockId") != to_row.get("blockId")):
        raise TransitionRefused("ROLLBACK_IMAGE_MISMATCH",
                                f"rollback image {package_id} {version} is not a single-bank {model} package")
    return item


def build_manifest(row: dict, channel: str, bundle_version: str, artifact_host: str, prepared: list,
                   rollback: list = ()) -> bytes:
    """The signed manifest bytes: compact JSON, sorted keys (D9). Every field the car's parser requires is
    present (SDV ``manifest_parser.cpp``; shared golden ``test/fixtures/manifest_golden.json``). *rollback* is
    ``[(target, fromVersion row, header)]``: ``rollbackArtifacts`` (always present) lists each as an artifact entry
    plus ``version``; no artifactKey may appear twice across ``artifacts`` and ``rollbackArtifacts``."""
    targets = []
    for t, _, f, _ in prepared:
        for k in ("fromVersion", "toVersion"):
            if not isinstance(t.get(k), str) or not t[k]:
                raise TransitionRefused("INVALID_TARGET", f"target {t['targetId']!r} has no {k}")
        if not f["hardwareIds"]:
            raise TransitionRefused("INVALID_CATALOG_ROW", f"catalog row {t['targetId']} lists no hardwareIds")
        targets.append({"targetId": t["targetId"], "fromVersion": t["fromVersion"], "toVersion": t["toVersion"],
                        "hardwareIds": f["hardwareIds"]})
    manifest = {"bundleId": row["bundleId"], "bundleVersion": bundle_version,
                "model": row["model"], "channel": channel,
                "installOrder": list(row["installOrder"]), "rollbackPolicy": row["rollbackPolicy"],
                "artifactHost": artifact_host, "targets": targets,
                "artifacts": [_artifact_entry(t["targetId"], e, h) for t, e, _, h in prepared],
                "rollbackArtifacts": [dict(_artifact_entry(t["targetId"], e, h), version=t["fromVersion"])
                                      for t, e, h in rollback]}
    keys = [a["artifactKey"] for a in manifest["artifacts"] + manifest["rollbackArtifacts"]]
    if len(set(keys)) != len(keys):
        raise TransitionRefused("INVALID_TARGET", "an artifactKey appears twice in artifacts/rollbackArtifacts")
    return json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _sign_release(deps: OtaDeps, row: dict, channel: str, *, bundle_version: str, before_sign=None,
                  approval_id: str | None = None, ledger: list | None = None) -> dict:
    """Sign one software header per target and one manifest, all carrying *channel*. Everything is built and
    checked before the first signature; *before_sign(prepared_entries)* (S5) runs after preparation and before any
    sign, with ``[{targetId, artifactKey, sha256, headerDigest}]`` taken from what is about to be signed.
    A target whose toVersion row is ``bankLayout`` ``single`` also gets its fromVersion FINAL row as a rollback image
    (``rollbackArtifacts``, one header each, ``rollbackHeaders``); *before_sign* entries carry ``role``
    (``install`` | ``rollback``).
    One ``signLog`` entry per signature (kind ``promotion`` for PROD, else ``channelPublish``; ref
    ``<channel>#<targetId>``, ``<channel>#rollback#<targetId>`` or ``<channel>#manifest``) is appended to *ledger*:
    install headers, rollback headers, manifest last; a row whose ``signLog`` has no room for them is refused before
    the first sign (``SIGN_LOG_FULL``)."""
    targets = row.get("targets")
    if not isinstance(targets, list) or not targets:
        raise TransitionRefused("INVALID_TARGET", "bundle has no targets")
    if not all(isinstance(t, dict) for t in targets):
        raise TransitionRefused("INVALID_TARGET", "bundle target is not an object")
    _check_bundle_order(targets, row.get("installOrder"), row.get("rollbackPolicy"))
    if not isinstance(deps.artifact_host, str) or not deps.artifact_host:
        raise TransitionRefused("NO_ARTIFACT_HOST", "no artifact host configured")
    model = row.get("model")
    if not isinstance(model, str) or not model:
        raise TransitionRefused("NO_MODEL", "bundle row has no model (the thing type name)")
    manifest_key = release_objects.manifest_key(model, row.get("bundleId"), bundle_version, channel)
    model_prefix = f"{release_objects.ARTIFACT_PREFIX}/{model}/"
    prepared = []
    for target in targets:
        entry = _catalog_entry(deps, target)
        artifact_key = entry.get("artifactKey")
        if (entry.get("model") != model or not isinstance(artifact_key, str)
                or not artifact_key.startswith(model_prefix)):
            raise TransitionRefused("MODEL_MISMATCH", f"catalog row {target.get('targetId')} is not for model {model}")
        fields = _header_fields(entry)
        header_src = {"targetId": target["targetId"], "toVersion": target["toVersion"],
                      "headerDigest": entry.get("headerDigest")}
        prepared.append((target, entry, fields, _encode_header(channel, header_src, fields)))
    rollback = []
    for target, entry, _, _ in prepared:
        if _bank_layout(entry, target["targetId"]) != "single":
            continue
        old = _rollback_entry(deps, target, model, model_prefix, entry)
        old_src = {"targetId": target["targetId"], "toVersion": target["fromVersion"],
                   "headerDigest": old.get("headerDigest")}
        rollback.append((target, old, _encode_header(channel, old_src, _header_fields(old))))
    manifest_bytes = build_manifest(row, channel, bundle_version, deps.artifact_host, prepared, rollback)
    if before_sign is not None:
        before_sign([_gate_entry("install", t, e, h) for t, e, _, h in prepared]
                    + [_gate_entry("rollback", t, e, h) for t, e, h in rollback])
    signing.check_sign_log_room(row, len(prepared) + len(rollback) + 1, TransitionRefused)
    kind = "promotion" if channel == BUNDLE_PROD else "channelPublish"
    entries = []
    headers = []
    for t, _, _, h in prepared:
        sig, entry = signing.sign_logged(deps, h, kind, f"{channel}#{t['targetId']}", approval_id)
        entries.append(entry)
        headers.append({"targetId": t["targetId"], "headerBytes": h, "signatureDer": sig,
                        "headerSha256": hashlib.sha256(h).hexdigest()})
    rollback_headers = []
    for t, _, h in rollback:
        sig, entry = signing.sign_logged(deps, h, kind, f"{channel}#rollback#{t['targetId']}", approval_id)
        entries.append(entry)
        rollback_headers.append({"targetId": t["targetId"], "headerBytes": h, "signatureDer": sig,
                                 "headerSha256": hashlib.sha256(h).hexdigest()})
    manifest_sig, entry = signing.sign_logged(deps, manifest_bytes, kind, f"{channel}#manifest", approval_id)
    entries.append(entry)
    if ledger is not None:
        ledger.extend(entries)
    return {"manifestBytes": manifest_bytes, "manifestSignature": manifest_sig,
            "manifestSha256": hashlib.sha256(manifest_bytes).hexdigest(), "artifactHost": deps.artifact_host,
            "manifestKey": manifest_key, "headers": headers, "rollbackHeaders": rollback_headers}


def _gate_entry(role: str, target: dict, entry: dict, header: bytes) -> dict:
    return {"targetId": target["targetId"], "artifactKey": entry["artifactKey"], "sha256": entry["sha256"],
            "headerDigest": _header_data_digest(header), "role": role}


def _header_data_digest(header: bytes) -> str:
    """The 32-byte data digest a software header carries (its last field, see ``_encode_header``)."""
    if len(header) < len(_HEADER_MAGIC) + 32 or header[:len(_HEADER_MAGIC)] != _HEADER_MAGIC:
        raise TransitionRefused("INVALID_TARGET", "software header is malformed")
    return header[-32:].hex()


def _tested_rc_entries(row: dict) -> list[dict]:
    """The tested rc manifest's ``{targetId, artifactKey, sha256, headerDigest, role}`` entries (D26 W3), parsed
    from ``signedReleases[QA]``: ``artifacts`` with ``headers`` (role ``install``), then ``rollbackArtifacts`` with
    ``rollbackHeaders`` (role ``rollback``). Refused unless those bytes are the manifest ``rcManifestSha256`` names
    (the SiL-tested digest) and every listed header is the stored, digest-matching QA header."""
    release = (row.get("signedReleases") or {}).get(BUNDLE_QA)
    if not isinstance(release, dict):
        raise TransitionRefused("NO_RC_RELEASE", "bundle row holds no signed QA release")
    try:
        data = signing._raw(release["manifestBytes"])
        if hashlib.sha256(data).hexdigest() != row.get("rcManifestSha256"):
            raise TransitionRefused("RC_MANIFEST_MISMATCH", "stored QA manifest is not the rc manifest digest")
        manifest = json.loads(data.decode("utf-8"))
        out = []
        for role, list_key, headers_key in (("install", "artifacts", "headers"),
                                            ("rollback", "rollbackArtifacts", "rollbackHeaders")):
            artifacts, stored = manifest[list_key], release[headers_key]
            if not isinstance(artifacts, list) or not isinstance(stored, list):
                raise TypeError
            headers = {h["targetId"]: signing._raw(h["headerBytes"]) for h in stored}
            if len(headers) != len(stored) or len(artifacts) != len(stored):
                raise TransitionRefused("RC_MANIFEST_MISMATCH", f"stored QA {headers_key} do not match {list_key}")
            for a in artifacts:
                header = headers[a["targetId"]]
                if hashlib.sha256(header).hexdigest() != a["headerSha256"]:
                    raise TransitionRefused("RC_MANIFEST_MISMATCH",
                                            f"QA {role} header {a['targetId']} is not the listed one")
                out.append({"targetId": a["targetId"], "artifactKey": a["artifactKey"], "sha256": a["sha256"],
                            "headerDigest": _header_data_digest(header), "role": role})
    except (KeyError, TypeError, ValueError, AttributeError):
        raise TransitionRefused("RC_MANIFEST_MISMATCH", "stored QA manifest is malformed") from None
    return out


def _log_release_unstored(release: dict, ledger: list[dict], **ids) -> None:
    """``ota_sign_unstored`` for every message of a release whose conditional store was refused after signing;
    each line carries that signature's ``signLog`` time (*ledger*: install headers, rollback headers, manifest)."""
    for h, entry in zip((release.get("headers") or []) + (release.get("rollbackHeaders") or []), ledger):
        signing.log_sign_unstored("header", h["headerBytes"], entry["signedAtMs"], targetId=h["targetId"], **ids)
    signing.log_sign_unstored("manifest", release["manifestBytes"], ledger[-1]["signedAtMs"], **ids)
