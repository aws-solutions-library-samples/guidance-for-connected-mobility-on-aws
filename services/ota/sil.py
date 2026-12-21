# SPDX-License-Identifier: Apache-2.0
"""SiL runner routes (D26 W4, S6, S17; D31 runner identity).

All three functions accept only the SiL runner's client-credentials token (``approvals.is_runner``):

``record_sil_result``     appends one result to the bundle row's ``silResults``, bound to the rc manifest
                          digest the row holds, with a conditional write on that digest and on the list the
                          read saw.
``create_bench_campaign`` creates a single-VIN QA campaign for a VIN in the ``meridian-bench`` thing group,
                          mints its ``campaignId`` (the only place CMS mints one, D31), starts it without a
                          human approval and signs wave 1 for the run's TTL (at most 7 days).
``get_sil_campaign_status`` returns CMS's record of a bench campaign's install (the ``ota-vehicle-status`` row
                          the status job wrote for the campaign's one VIN), so the runner reports suite
                          ``candidate-install`` from CMS, not from the bench's own report. ``silRun`` rows only.

Every check runs before the first write or sign (fail closed); the status read checks before any table read.
"""
from __future__ import annotations

import copy
import re
import uuid

from botocore.exceptions import ClientError

from services.ota import merkle, release_objects, signing, transitions
from services.ota.approvals import Actor, OtaRefused, check_ascii_id, require_runner_scope
from services.ota.deps import OtaDeps

BENCH_CHANNEL = "QA"
BENCH_WAVE = 1
MAX_BENCH_TTL_SECONDS = signing.MAX_WAVE_WINDOW_MS // 1000
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_BENCH_BUNDLE_STATUSES = (transitions.BUNDLE_QA, transitions.BUNDLE_PROD_REQUESTED, transitions.BUNDLE_PROD)


class SilRefused(OtaRefused):
    pass


def record_sil_result(deps: OtaDeps, actor: Actor, body: dict) -> dict:
    """Append ``{manifestSha256, suite, suiteCommit, passed, evidenceKey, recordedAtMs, recordedBy}`` to the
    bundle row. Refused (``DIGEST_MISMATCH``) unless the result's digest is the row's ``rcManifestSha256``."""
    require_runner_scope(actor, deps.runner_client_id)
    if not isinstance(body, dict):
        raise SilRefused("INVALID_BODY", "body must be an object")
    bundle_id = check_ascii_id(body.get("bundleId"), "bundleId")
    version = check_ascii_id(body.get("version"), "version")
    digest = body.get("manifestSha256")
    if not isinstance(digest, str) or not _HEX64.match(digest):
        raise SilRefused("INVALID_BODY", "manifestSha256 must be 64 lowercase hex characters")
    suite = check_ascii_id(body.get("suite"), "suite")
    suite_commit = check_ascii_id(body.get("suiteCommit"), "suiteCommit")
    passed = body.get("passed")
    if not isinstance(passed, bool):
        raise SilRefused("INVALID_BODY", "passed must be a boolean")
    evidence = body.get("evidenceKey")
    if evidence is not None and (not isinstance(evidence, str) or not evidence or len(evidence) > 1024):
        raise SilRefused("INVALID_BODY", "evidenceKey must be a non-empty string")
    row = transitions._read_bundle(deps, bundle_id, version)
    rc_digest = row.get("rcManifestSha256")
    if not rc_digest or digest != rc_digest:
        raise SilRefused("DIGEST_MISMATCH", "result digest is not the bundle's rc manifest digest")
    result = {"manifestSha256": digest, "suite": suite, "suiteCommit": suite_commit, "passed": passed,
              "recordedAtMs": deps.now_ms(), "recordedBy": actor.sub}
    if evidence is not None:
        result["evidenceKey"] = evidence
    previous = row.get("silResults")
    upd = transitions._Update()
    upd.set("silResults", list(copy.deepcopy(previous) or []) + [result])
    upd.eq("rcManifestSha256", rc_digest)
    upd.eq_or_absent("silResults", previous)
    transitions._apply(deps.bundles, {"bundleId": bundle_id, "version": version}, upd)
    return result


def _bench_release_fields(bundle: dict) -> dict:
    """What the sync job's offer needs from the bundle's signed QA release, as ``transitions.create_campaign``
    copies it: ``manifestSha256``, ``manifestKey``, ``manifestUrlHost`` (the release's ``artifactHost``) and
    ``fromVersions``. Refuses (``BUNDLE_NOT_QA``) unless the QA release exists with all of them."""
    release = (bundle.get("signedReleases") or {}).get(BENCH_CHANNEL)
    if not isinstance(release, dict):
        raise SilRefused("BUNDLE_NOT_QA", "bundle has no signed QA release")
    manifest = release.get("manifestSha256")
    if not isinstance(manifest, str) or not _HEX64.match(manifest):
        raise SilRefused("BUNDLE_NOT_QA", "QA release has no manifest digest")
    key, host = release.get("manifestKey"), release.get("artifactHost")
    if not isinstance(key, str) or not key or not isinstance(host, str) or not host:
        raise SilRefused("BUNDLE_NOT_QA", "QA release has no manifestKey/artifactHost")
    targets = bundle.get("targets")
    if not isinstance(targets, list) or not targets or not all(isinstance(t, dict) for t in targets):
        raise SilRefused("BUNDLE_NOT_QA", "bundle has no targets")
    from_versions = {}
    for t in targets:
        tid, fv = t.get("targetId"), t.get("fromVersion")
        if not isinstance(tid, str) or not isinstance(fv, str) or tid in from_versions:
            raise SilRefused("BUNDLE_NOT_QA", "bundle target lacks targetId/fromVersion")
        from_versions[tid] = fv
    return {"manifestSha256": manifest, "manifestKey": key, "manifestUrlHost": host, "fromVersions": from_versions}


def create_bench_campaign(deps: OtaDeps, actor: Actor, body: dict) -> dict:
    """Create, start and sign a single-VIN bench campaign on QA (S17). Returns the stored row."""
    require_runner_scope(actor, deps.runner_client_id)
    if not isinstance(body, dict):
        raise SilRefused("INVALID_BODY", "body must be an object")
    if body.get("channel") != BENCH_CHANNEL:
        raise SilRefused("INVALID_CHANNEL", "bench campaigns run on QA only")
    bundle_id = check_ascii_id(body.get("bundleId"), "bundleId")
    bundle_version = check_ascii_id(body.get("bundleVersion"), "bundleVersion")
    vins = body.get("vins")
    if not isinstance(vins, list) or len(vins) != 1 or not isinstance(vins[0], str) or not vins[0]:
        raise SilRefused("INVALID_VINS", "a bench campaign has exactly one VIN")
    vin = vins[0]
    if vin not in deps.bench_thing_members():
        raise SilRefused("NOT_BENCH_VIN", "VIN is not a member of the bench thing group")
    ttl = body.get("ttlSeconds")
    if not isinstance(ttl, int) or isinstance(ttl, bool) or not 0 < ttl <= MAX_BENCH_TTL_SECONDS:
        raise SilRefused("INVALID_TTL", f"ttlSeconds must be an integer in 1..{MAX_BENCH_TTL_SECONDS}")
    bundle = transitions._read_bundle(deps, bundle_id, bundle_version)
    if bundle.get("status") not in _BENCH_BUNDLE_STATUSES:
        raise SilRefused("BUNDLE_NOT_QA", f"bundle {bundle.get('status')!r} has not been published to QA")
    release_fields = _bench_release_fields(bundle)
    model = bundle.get("model")
    if not isinstance(model, str) or not model:
        raise SilRefused("NO_MODEL", "bundle row has no model")
    if deps.bench_car is None:
        raise SilRefused("NO_BENCH_CAR", "OTA API has no bench car configuration")

    now = deps.now_ms()
    expires = now + ttl * 1000
    campaign_id = check_ascii_id(f"sil-{uuid.uuid4().hex}", "campaignId")   # D31: 36 ASCII bytes
    approval = {"approvalId": f"sil-start-{uuid.uuid4().hex}", "sub": actor.sub, "kind": "SIL_RUNNER",
                "approvedAtMs": now}
    row = {"campaignId": campaign_id, "bundleId": bundle_id, "bundleVersion": bundle_version,
           **release_fields, "model": model, "channel": BENCH_CHANNEL,
           "cohort": {"model": model, "vins": [vin]},
           "waves": [{"wave": BENCH_WAVE, "size": 1}], "rules": {}, "thresholds": {}, "watchWindowMs": 0,
           "includeLateJoiners": False, "status": transitions.CAMPAIGN_RUNNING, "haltHistory": [],
           "startApproval": approval, "silRun": True, "createdBy": actor.sub, "createdAtMs": now,
           "expiresAtMs": expires}
    # Build the authorization before any write so a bad row refuses with nothing stored.
    msg = signing.build_wave_authorization(row, BENCH_WAVE, merkle.merkle_root([vin]), approval["approvalId"],
                                           now, expires, now)
    # The bench car's registry row, so the campaign sync app sends it the decoder manifest and state templates (D8
    # needs its install-rule signals). Refuses a non-bench VIN or model, or a real car's row, before any other write.
    deps.bench_car.register(vin, model, campaign_id, expires)
    try:
        # The car fetches the release from these objects; (re)write them first, as approve_start does (repair).
        release_objects.publish_release_objects(deps, bundle, BENCH_CHANNEL)
        try:
            deps.campaigns.put_item(Item=row, ConditionExpression="attribute_not_exists(#c)",
                                    ExpressionAttributeNames={"#c": "campaignId"})
        except ClientError as e:
            transitions._reraise_condition(e, "campaign already exists")
        deps.assignments.append(campaign_id, BENCH_WAVE, [vin])
        # SiL rows carry no ``startRequest`` (no waveRoots/waveCounts), so every re-sign of a SiL wave (resume,
        # extension) refuses ASSIGNMENT_MISMATCH in ``signing.check_approved_assignment``. That is on purpose: it
        # fails closed. Do not relax the helper for SiL rows (review G5 cycle 4).
        stored = signing._sign_store_publish(deps, row, BENCH_WAVE, msg, first_not_before_ms=now, prev=None,
                                              kind="start", signed_vin_count=1)
    except Exception:
        # Review c1 S1: no campaign to release later, so don't leave this campaign's registry row behind.
        try:
            deps.bench_car.unregister(vin, campaign_id)
        except Exception:  # noqa: BLE001  (the original error is the one to report)
            pass
        raise
    return dict(row, authorizations={str(BENCH_WAVE): stored})


def _nonempty_str(value) -> str | None:
    return value if isinstance(value, str) and value else None


def get_sil_campaign_status(deps: OtaDeps, actor: Actor, body: dict) -> dict:
    """``{campaignId, vin, manifestSha256, state, reason}`` for a bench campaign. ``vin`` and ``manifestSha256``
    come from the campaign row; ``state`` and ``reason`` (the writer's ``reasonCode``) from the vehicle-status row,
    null when there is no row yet or the attribute is absent or empty. Refuses (``NOT_SIL_CAMPAIGN``) any row not
    created by the runner (``silRun`` not ``True``) before the status table is read, and a SiL row without one cohort
    VIN or a manifest digest. Nothing else from either row is returned."""
    require_runner_scope(actor, deps.runner_client_id)
    if not isinstance(body, dict):
        raise SilRefused("INVALID_BODY", "body must be an object")
    campaign_id = check_ascii_id(body.get("campaignId"), "campaignId")
    row = transitions._read_campaign(deps, campaign_id)
    if row.get("silRun") is not True:
        raise SilRefused("NOT_SIL_CAMPAIGN", "campaign is not a SiL bench campaign")
    cohort = row.get("cohort")
    vins = cohort.get("vins") if isinstance(cohort, dict) else None
    if not isinstance(vins, list) or len(vins) != 1 or not isinstance(vins[0], str) or not vins[0]:
        raise SilRefused("NOT_SIL_CAMPAIGN", "SiL campaign row does not hold exactly one cohort VIN")
    manifest = row.get("manifestSha256")
    if not isinstance(manifest, str) or not _HEX64.match(manifest):
        raise SilRefused("NOT_SIL_CAMPAIGN", "SiL campaign row has no manifest digest")
    vin = vins[0]
    item = deps.vehicle_status.get_item(Key={"vin": vin, "campaignId": campaign_id},
                                        ConsistentRead=True).get("Item") or {}
    return {"campaignId": campaign_id, "vin": vin, "manifestSha256": manifest,
            "state": _nonempty_str(item.get("state")), "reason": _nonempty_str(item.get("reasonCode"))}


_BENCH_CAR_OPERATIONS = ("activate", "release")


def bench_car_action(deps: OtaDeps, actor: Actor, body: dict) -> dict:
    """``POST /sil/bench-car`` ``{campaignId, operation}`` on a ``silRun`` campaign's one VIN (issue
    2026-12-16-ota-sil-bench-car-d8).

    ``activate`` (idempotent, called every results poll): refuses CAMPAIGN_ENDED unless the campaign is RUNNING with
    at least a second left. When the ``vehicle-status`` session already watches until at least
    ``min(now + RENEW_MARGIN_MS, expiresAtMs - 1000)`` it sends nothing (``ACTIVE``); otherwise it activates for
    ``min(watchMaxSeconds, seconds left)`` (``ACTIVATED``, or ``WAITING`` with prepare()'s reason).
    ``release`` (idempotent, any campaign status): delete this campaign's SiL registry row, then a best-effort
    deactivate when it was.
    The campaign row is checked before any bench car call."""
    from services.ota import bench_car  # noqa: PLC0415  (bench_car imports SilRefused from here)
    require_runner_scope(actor, deps.runner_client_id)
    if not isinstance(body, dict) or set(body) != {"campaignId", "operation"}:
        raise SilRefused("INVALID_BODY", "body must be exactly {campaignId, operation}")
    operation = body.get("operation")
    if operation not in _BENCH_CAR_OPERATIONS:
        raise SilRefused("INVALID_BODY", f"operation must be one of {list(_BENCH_CAR_OPERATIONS)}")
    campaign_id = check_ascii_id(body.get("campaignId"), "campaignId")
    row = transitions._read_campaign(deps, campaign_id)
    if row.get("silRun") is not True:
        raise SilRefused("NOT_SIL_CAMPAIGN", "campaign is not a SiL bench campaign")
    cohort = row.get("cohort")
    vins = cohort.get("vins") if isinstance(cohort, dict) else None
    if not isinstance(vins, list) or len(vins) != 1 or not isinstance(vins[0], str) or not vins[0]:
        raise SilRefused("NOT_SIL_CAMPAIGN", "SiL campaign row does not hold exactly one cohort VIN")
    vin = bench_car.require_bench_vin(vins[0])
    car = deps.bench_car
    if car is None:
        raise SilRefused("NO_BENCH_CAR", "OTA API has no bench car configuration")
    now = deps.now_ms()
    out = {"campaignId": campaign_id, "vin": vin}

    if operation == "release":
        return dict(out, **car.release(vin, campaign_id, now))

    expires = row.get("expiresAtMs")
    if not transitions._is_int(expires) or now >= int(expires):
        raise SilRefused("CAMPAIGN_ENDED", "bench campaign has expired")
    expires = int(expires)   # DynamoDB returns a Decimal
    if row.get("status") != transitions.CAMPAIGN_RUNNING:
        raise SilRefused("CAMPAIGN_ENDED", f"bench campaign is {row.get('status')!r}, not RUNNING")
    das = min(car.watch_max_seconds, (expires - now) // 1000)
    if das < 1:
        raise SilRefused("CAMPAIGN_ENDED", "bench campaign has less than a second left")
    watch_until = car.session_watch_until(vin)
    # Near the expiry an activation reaches only ``now + das*1000`` (whole seconds), up to 999 ms short of
    # ``expires``; compare with ``expires - 1000`` so it isn't re-sent on every poll (review c1 W1).
    if watch_until is not None and watch_until >= min(now + bench_car.RENEW_MARGIN_MS, expires - 1000):
        return dict(out, state="ACTIVE", reason=None, watchUntilMs=watch_until)
    state, reason = car.activate(vin, das, now)
    return dict(out, state=state, reason=reason)
