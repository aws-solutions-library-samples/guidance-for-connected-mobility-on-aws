#!/usr/bin/env python3
"""Stage-scoped cleanup of what a CMS teardown used to leave behind (issue 2026-12-16-teardown-leaves-vehicle-identities-and-retained-resources).

Used by both ``teardown_region_force.py`` and ``teardown_region.py``, after every tier stack is deleted and no
``cms-<stage>-*`` stack is left in the Region (the same gate as their log-group and table sweeps).

1. **Per-vehicle IoT identities.** ``main_api`` mints a certificate per vehicle, creates (or reuses) an IoT thing named
   by the VIN with attribute ``vehicleId``, attaches the Region's ``CMS-Vehicle-IoT-Policy-Scoped`` and
   ``CMS-Vehicle-IoT-Policy-Sim`` and stores the key material in the secret ``cms/<stage>/vehicle-cert/<vehicleId>``;
   the row goes to ``cms-<stage>-storage-vehicle-certificates``. None of this belongs to a stack, and the things' names carry no stage.
   Stage scope comes from the stage's own records, read **before** any stack is deleted (``collect_identities``): the
   certificate table's rows (current, rotation and superseded certificate ARNs, and ``thingName``) and the secret names
   under ``cms/<stage>/vehicle-cert/``. A thing is deleted only when
     - its ``vehicleId`` attribute is one of those vehicles,
     - it is named in one of the stage's rows or holds at least one of the stage's recorded certificates, and
     - every principal attached to it is one of the stage's recorded certificates.
   A certificate is deleted only when it is a recorded one and attached to no thing that is kept. Policies are only
   detached, every one attached (both CMS device policies are shared by the Region). A vehicle's secret is force-deleted only when nothing of that
   vehicle was left in place or failed, so a re-run (and the audit) can still attribute what is left. Any listing error
   leaves that vehicle in place and makes the run report failure.
2. **Retained Cognito user pools and S3 buckets** (``sweep_stage_pools_and_buckets``): CDK's ``UserPool`` defaults to
   ``Retain``, and a retained pool or bucket from an earlier teardown belongs to no stack any more. The sweep deletes
   user pools in the Region named ``cms-<stage>-*`` and S3 buckets located in the Region named ``cms-<stage>-*``.
   Stack-owned buckets are also deleted with their stack (``teardown_region_force.empty_buckets_in_stack``).
3. **The OTA audit-trail bucket is kept** (``cms-<stage>-ota-audit-<region>-<account>``, ``stacks/ota_detection``):
   it is the record of who released what to which cars (the kind of record UN R156 expects an OEM to keep), so both
   the stack step and the sweep report and keep it unless ``--delete-ota-audit-trail`` is passed (PO 2026-12-16).
"""

from __future__ import annotations

import json
import re
import time

import boto3
from botocore.exceptions import ClientError

RETRY_ATTEMPTS = 6        # as main_api's vehicle_iot_teardown (detach is eventually consistent)
RETRY_DELAY_SECS = 1.0
_sleep = time.sleep       # tests replace this


def log(msg: str, emoji: str = "") -> None:
    ts = time.strftime("%H:%M:%S")
    print(f"[{ts}] {emoji + ' ' if emoji else ''}{msg}", flush=True)


def vehicle_cert_secret_prefix(stage: str) -> str:
    return f"cms/{stage}/vehicle-cert/"


def certificate_table(stage: str) -> str:
    return f"cms-{stage}-storage-vehicle-certificates"


OTA_AUDIT_FLAG = "--delete-ota-audit-trail"


def is_ota_audit_bucket(name: str, stage: str | None) -> bool:
    """True for the stage's OTA audit-trail bucket, ``stacks.ota_detection.audit_bucket_name`` (any Region); with
    ``stage`` None, any stage's (a stack's own bucket list: the stack already scopes it)."""
    st = re.escape(stage) if stage is not None else "[a-z0-9-]+"
    return re.fullmatch(rf"cms-{st}-ota-audit-[a-z]{{2,4}}(-[a-z]+)+-\d+-\d{{12}}", name) is not None  # _REGION_RE shape


def keep_ota_audit_bucket(name: str, stage: str | None, delete_ota_audit: bool) -> bool:
    """True (and logs it) when ``name`` is an OTA audit-trail bucket to keep: any stage's, unless the flag is passed
    and it is ``stage``'s own (``stage`` None: the caller already scoped it, e.g. a stack's own bucket). The flag never
    reaches another stage's record that a ``cms-<stage>-`` prefix overlaps (review c6 S1)."""
    if not is_ota_audit_bucket(name, None):
        return False
    if delete_ota_audit and (stage is None or is_ota_audit_bucket(name, stage)):
        return False
    log(f"  keeping OTA audit-trail bucket {name} (the OTA release record; pass {OTA_AUDIT_FLAG} to delete it)",
        "  ℹ️ ")
    return True


def _code(e: Exception) -> str:
    return getattr(e, "response", {}).get("Error", {}).get("Code", "") if isinstance(e, ClientError) else ""


def _retrying(call, retry_codes: tuple, **kwargs) -> None:
    """Call; not-found counts as done; the codes IoT's eventual consistency returns are retried."""
    for attempt in range(RETRY_ATTEMPTS):
        try:
            call(**kwargs)
            return
        except ClientError as e:
            if _code(e) == "ResourceNotFoundException":
                return
            if _code(e) in retry_codes and attempt < RETRY_ATTEMPTS - 1:
                _sleep(RETRY_DELAY_SECS)
                continue
            raise


# Certificate-table attributes that name a certificate of the vehicle (main_api, rotate_vehicle_certs.py, revin_iot.py).
_CERT_ATTRS = ("certificateArn", "rotationOldCertificateArn", "oldCertificateArn", "pendingCertificateArn")
_CERT_LIST_ATTR = "retiredSupersededArns"  # a JSON list in a string (rotate_vehicle_certs.py retire)


def _row_certs(item: dict) -> set[str]:
    out = {(item.get(a) or {}).get("S") for a in _CERT_ATTRS} - {None, ""}
    sup = item.get(_CERT_LIST_ATTR) or {}
    values: list = []
    if "S" in sup:
        try:
            values = json.loads(sup["S"])
        except ValueError:
            values = []
    elif "SS" in sup:
        values = sup["SS"]
    elif "L" in sup:
        values = [v.get("S") for v in sup["L"]]
    out |= {v for v in values if isinstance(v, str) and v.startswith("arn:")}
    return out


# ------------------------------------------------------------------ collect (read-only, before any stack goes)
def collect_identities(region: str, stage: str) -> tuple[dict, str | None]:
    """The stage's own vehicle identities: ``{"vehicles": {vehicleId: {"things": set, "certs": set}},
    "secrets": [names]}`` and an error text (None when both listings were complete).

    Any listing error returns the error; the caller then deletes no identity (fail closed): a partial record set would
    make the "all its certificates are ours" check pass on a thing whose other certificate was just not read."""
    vehicles: dict[str, dict] = {}
    secrets: list[str] = []
    ddb = boto3.client("dynamodb", region_name=region)
    table = certificate_table(stage)
    try:
        for page in ddb.get_paginator("scan").paginate(
                TableName=table, ProjectionExpression="vehicleId, thingName, " + ", ".join(_CERT_ATTRS + (_CERT_LIST_ATTR,))):
            for item in page.get("Items", []) or []:
                vid = (item.get("vehicleId") or {}).get("S")
                if not vid:
                    continue
                v = vehicles.setdefault(vid, {"things": set(), "certs": set()})
                thing = (item.get("thingName") or {}).get("S")
                if thing:
                    v["things"].add(thing)
                v["certs"] |= _row_certs(item)
    except ClientError as e:
        if _code(e) != "ResourceNotFoundException":
            return {"vehicles": {}, "secrets": []}, f"scan {table}: {e}"
    prefix = vehicle_cert_secret_prefix(stage)
    sm = boto3.client("secretsmanager", region_name=region)
    try:
        for page in sm.get_paginator("list_secrets").paginate(
                Filters=[{"Key": "name", "Values": [prefix]}], IncludePlannedDeletion=True):
            for s in page.get("SecretList", []) or []:
                name = s.get("Name", "")
                if not name.startswith(prefix) or len(name) == len(prefix):
                    continue
                secrets.append(name)
                vehicles.setdefault(name[len(prefix):], {"things": set(), "certs": set()})
    except ClientError as e:
        return {"vehicles": {}, "secrets": []}, f"list_secrets {prefix}*: {e}"
    return {"vehicles": vehicles, "secrets": sorted(set(secrets))}, None


def _paged(call, key: str, **kwargs) -> list:
    out, token = [], None
    while True:
        resp = call(**kwargs, **({"nextToken": token} if token else {}))
        out += resp.get(key, []) or []
        token = resp.get("nextToken")
        if not isinstance(token, str) or not token:
            return out


def plan_vehicle_identities(region: str, identities: dict) -> tuple[list[dict], dict[str, list[str]], list[str]]:
    """Read-only: which things and certificates are the stage's to delete.

    Returns ``(plan, skipped, foreign)``:
      - ``plan`` = ``[{"vehicleId", "thing" (None for certificates on no deleted thing), "certs": [arn]}]``;
      - ``skipped`` = vehicleId -> reasons something **of the stage's** is left, or couldn't be read (fails the run);
      - ``foreign`` = notes on things that are not the stage's (another vehicle's, another stage's); left alone and
        reported, they don't fail the run (review c2 W2: they would make it never finish clean).
    A thing with the vehicle's ``vehicleId`` that holds both a recorded certificate and one this stage didn't record
    (shared with another stage) is kept, but the stage's certificate is detached from it and deleted."""
    iot = boto3.client("iot", region_name=region)
    vehicles = identities.get("vehicles", {})
    ours = {c: vid for vid, v in vehicles.items() for c in v["certs"]}
    plan: list[dict] = []
    skipped: dict[str, list[str]] = {}
    foreign: list[str] = []
    shared: set[str] = set()   # kept things the stage's certificates may be detached from

    def skip(vid: str, reason: str) -> None:
        skipped.setdefault(vid, []).append(reason)

    seen: set[str] = set()
    for vid, rec in sorted(vehicles.items()):
        names = set(rec["things"])
        try:
            names |= {t["thingName"] for t in _paged(iot.list_things, "things",
                                                      attributeName="vehicleId", attributeValue=vid)}
        except ClientError as e:
            skip(vid, f"vehicle {vid}: list_things failed ({e})")
            continue
        for name in sorted(names - seen):
            try:
                desc = iot.describe_thing(thingName=name)
            except ClientError as e:
                if _code(e) != "ResourceNotFoundException":
                    skip(vid, f"thing {name}: describe failed ({e})")
                continue
            try:
                principals = _paged(iot.list_thing_principals, "principals", thingName=name)
            except ClientError as e:
                skip(vid, f"thing {name}: list_thing_principals failed ({e})")
                continue
            mine = [p for p in principals if p in ours]
            others = [p for p in principals if p not in ours]
            attr = (desc.get("attributes") or {}).get("vehicleId")
            if attr != vid:
                if mine and not others and (not attr or attr in vehicles):
                    # A mid-revin old thing (revin_iot step 2 clears vehicleId before step 4 detaches the old
                    # certificate), or another of the stage's vehicles' things: every principal is the stage's.
                    seen.add(name)
                    plan.append({"vehicleId": attr or vid, "thing": name, "certs": sorted(principals)})
                elif mine:  # the stage's certificate on another vehicle's thing: the stage's residue stays
                    skip(vid, f"thing {name}: holds this stage's certificate but its vehicleId is not {vid}")
                else:
                    foreign.append(f"thing {name}: vehicleId attribute is not {vid}")
                continue
            if others:
                if mine:
                    shared.add(name)
                    log(f"  thing {name} (vehicleId {vid}) also holds {len(others)} principal(s) this stage didn't "
                        "record: only this stage's certificate is removed; check the others are not this stage's",
                        "  ⚠️ ")
                else:
                    foreign.append(f"thing {name}: holds only principals this stage didn't record")
                continue
            if name not in rec["things"] and not principals:
                foreign.append(f"thing {name}: no recorded certificate and not named in a {vid} row")
                continue
            seen.add(name)
            plan.append({"vehicleId": vid, "thing": name, "certs": sorted(principals)})
    # A recorded certificate on no deleted thing (a half-finished provision, a retired rotation, or on a shared
    # thing) is still the stage's.
    planned = {c for t in plan for c in t["certs"]}
    for arn in sorted(set(ours) - planned):
        plan.append({"vehicleId": ours[arn], "thing": None, "certs": [arn]})
    # A certificate also attached to another thing: that thing is the stage's too when every principal on it is a
    # recorded certificate and its vehicleId is empty (mid-revin, after revin_iot step 2) or one of the stage's
    # vehicles; it is then deleted as well. Otherwise the certificate stays and that thing keeps working.
    deleting = {t["thing"] for t in plan if t["thing"]}

    def stage_owned(thing: str) -> tuple[bool | None, str | None, list[str]]:
        try:
            attr = (iot.describe_thing(thingName=thing).get("attributes") or {}).get("vehicleId")
            principals = _paged(iot.list_thing_principals, "principals", thingName=thing)
        except ClientError as e:
            return (False if _code(e) == "ResourceNotFoundException" else None), None, []
        owned = bool(principals) and all(p in ours for p in principals) and (not attr or attr in vehicles)
        return owned, attr, principals

    for entry in list(plan):
        if entry["vehicleId"] in skipped:   # a read error on this vehicle: delete nothing more of it
            continue
        for arn in entry["certs"]:
            try:
                attached = set(_paged(iot.list_principal_things, "things", principal=arn))
            except ClientError:
                continue   # handled in the pass below
            for thing in sorted(attached - deleting - shared):
                owned, attr, principals = stage_owned(thing)
                if owned:
                    deleting.add(thing)
                    plan.append({"vehicleId": attr or entry["vehicleId"], "thing": thing, "certs": [],
                                 "principals": principals})
    for entry in plan:
        keep = []
        for arn in entry["certs"]:
            short = arn.rsplit("/", 1)[-1][:12]
            try:
                attached = set(_paged(iot.list_principal_things, "things", principal=arn))
            except ClientError as e:
                if _code(e) == "ResourceNotFoundException":
                    continue   # already deleted (e.g. a retired rotation certificate): nothing to do
                skip(entry["vehicleId"], f"certificate {short}: list_principal_things failed ({e})")
                if entry["thing"]:  # can't tell whether the thing's cert is shared: keep the thing too
                    entry["keep_thing"] = True
                continue
            others = attached - deleting - shared
            if others:
                skip(entry["vehicleId"], f"certificate {short}: also attached to {sorted(others)}")
                if entry["thing"]:
                    entry["keep_thing"] = True
                continue
            keep.append(arn)
        entry["certs"] = keep
    # A rescued thing whose principal is kept (not in any entry's certs) can't be deleted: keep it instead of
    # retrying a delete IoT refuses (review c4 S2).
    deleted_certs = {c for e in plan for c in e["certs"]}
    for entry in plan:
        if entry.get("principals") and not set(entry["principals"]) <= deleted_certs:
            entry["keep_thing"] = True
            skip(entry["vehicleId"], f"thing {entry['thing']}: a certificate on it is kept")
    return plan, skipped, foreign


def delete_vehicle_identities(region: str, stage: str, identities: dict, dry_run: bool) -> bool:
    """Delete the stage's planned certificates and things, then the secrets of vehicles left with nothing.

    Returns False when anything was left in place or failed (the caller reports it)."""
    plan, skipped, foreign = plan_vehicle_identities(region, identities)
    for note in foreign:
        log(f"  not this stage's, left alone: {note}", "  ℹ️ ")
    for reasons in skipped.values():
        for reason in reasons:
            log(f"  left in place: {reason}", "  ⚠️ ")
    failed: set[str] = set(skipped)
    iot = boto3.client("iot", region_name=region)
    n_things = sum(1 for t in plan if t["thing"] and not t.get("keep_thing"))
    n_certs = sum(len(t["certs"]) for t in plan)
    log(f"  {n_things} IoT thing(s), {n_certs} certificate(s), up to {len(identities.get('secrets', []))} "
        f"{vehicle_cert_secret_prefix(stage)}* secret(s) of stage {stage}", "  🔑")
    for entry in plan:
        thing, vid = entry["thing"], entry["vehicleId"]
        for arn in entry["certs"]:
            cert_id = arn.rsplit("/", 1)[-1]
            log(f"  deleting certificate {cert_id[:12]}…" + (f" (thing {thing})" if thing else ""), "  🔑")
            if dry_run:
                continue
            try:
                for p in _paged(iot.list_attached_policies, "policies", target=arn):
                    iot.detach_policy(policyName=p["policyName"], target=arn)
                for t in _paged(iot.list_principal_things, "things", principal=arn):
                    iot.detach_thing_principal(thingName=t, principal=arn)
                iot.update_certificate(certificateId=cert_id, newStatus="INACTIVE")
                _retrying(iot.delete_certificate, ("DeleteConflictException",), certificateId=cert_id)
            except ClientError as e:
                if _code(e) != "ResourceNotFoundException":
                    log(f"  certificate {cert_id[:12]}…: {e}", "  ⚠️ ")
                    failed.add(vid)
        if thing and not entry.get("keep_thing"):
            log(f"  deleting IoT thing {thing}", "  🔑")
            if dry_run:
                continue
            try:
                _retrying(iot.delete_thing, ("InvalidRequestException", "DeleteConflictException"), thingName=thing)
            except ClientError as e:
                log(f"  thing {thing}: {e}", "  ⚠️ ")
                failed.add(vid)
    sm = boto3.client("secretsmanager", region_name=region)
    prefix = vehicle_cert_secret_prefix(stage)
    for name in identities.get("secrets", []):
        if not name.startswith(prefix) or len(name) == len(prefix):  # re-checked before a force delete
            continue
        vid = name[len(prefix):]
        if vid in failed:
            log(f"  keeping secret {name}: vehicle {vid} still has IoT residue (re-run to retry)", "  ⚠️ ")
            continue
        log(f"  force-deleting secret {name}", "  🔑")
        if dry_run:
            continue
        try:
            sm.delete_secret(SecretId=name, ForceDeleteWithoutRecovery=True)
        except ClientError as e:
            if _code(e) != "ResourceNotFoundException":
                log(f"  secret {name}: {e}", "  ⚠️ ")
                failed.add(vid)
    return not failed


# ------------------------------------------------------------------ retained user pools and buckets
def _delete_user_pool(idp, pool: dict) -> None:
    pid = pool["Id"]
    for domain in {pool.get("Domain"), pool.get("CustomDomain")} - {None, ""}:
        idp.delete_user_pool_domain(Domain=domain, UserPoolId=pid)
    if pool.get("DeletionProtection") == "ACTIVE":
        idp.update_user_pool(UserPoolId=pid, DeletionProtection="INACTIVE")
    idp.delete_user_pool(UserPoolId=pid)


def _stack_made(s3, bucket: str, stage: str) -> tuple[bool | None, str]:
    """(True, stack) when the bucket's ``aws:cloudformation:stack-name`` tag names a ``cms-<stage>-*`` stack; (False,
    why) when it doesn't (no tags, another stack); (None, error) when the tags couldn't be read."""
    try:
        tags = {t["Key"]: t["Value"] for t in s3.get_bucket_tagging(Bucket=bucket).get("TagSet", [])}
    except ClientError as e:
        if _code(e) == "NoSuchTagSet":
            return False, "no tags (not made by a stack)"
        return None, f"get_bucket_tagging failed ({e})"
    stack = tags.get("aws:cloudformation:stack-name", "")
    if stack.startswith(f"cms-{stage}-"):
        return True, stack
    return False, f"stack tag {stack!r}" if stack else "no aws:cloudformation:stack-name tag (not made by a stack)"


def sweep_stage_pools_and_buckets(region: str, stage: str, dry_run: bool, delete_ota_audit: bool = False) -> bool:
    """Delete the Region's user pools named ``cms-<stage>-*``, and the S3 buckets in the Region named ``cms-<stage>-*``
    that a ``cms-<stage>-*`` stack made (its ``aws:cloudformation:stack-name`` tag, which a Retain keeps).

    Only call once no ``cms-<stage>-*`` stack is left in the Region: then every such pool or stack-made bucket is
    residue (retained, from this run or an earlier one). A bucket no stack made (e.g. the operator's
    ``cms-<stage>-device-farm-ipa-<account>``, ``preflight_region_clean._is_operator_owned``) is reported and kept, and
    so is the OTA audit-trail bucket unless ``delete_ota_audit``. Returns False on a listing, read or delete error."""
    import preflight_region_clean as preflight  # noqa: PLC0415 (sibling script; operator-owned bucket names)

    prefix = f"cms-{stage}-"
    ok = True
    idp = boto3.client("cognito-idp", region_name=region)
    pools: list[dict] = []
    try:
        token = None
        while True:
            resp = idp.list_user_pools(MaxResults=60, **({"NextToken": token} if token else {}))
            pools += [p for p in resp.get("UserPools", []) or [] if p.get("Name", "").startswith(prefix)]
            token = resp.get("NextToken")
            if not isinstance(token, str) or not token:
                break
    except ClientError as e:
        log(f"  list_user_pools: {e}; no pool deleted", "  ⚠️ ")
        ok = False
        pools = []
    for p in pools:
        try:
            pool = idp.describe_user_pool(UserPoolId=p["Id"])["UserPool"]
        except ClientError as e:
            if _code(e) != "ResourceNotFoundException":
                log(f"  user pool {p['Id']}: describe failed ({e})", "  ⚠️ ")
                ok = False
            continue
        log(f"  deleting retained user pool {pool['Name']} ({pool['Id']})", "  👥")
        if dry_run:
            continue
        try:
            _delete_user_pool(idp, pool)
        except ClientError as e:
            if _code(e) != "ResourceNotFoundException":
                log(f"  user pool {pool['Id']}: {e}", "  ⚠️ ")
                ok = False
    s3 = boto3.client("s3", region_name=region)
    try:
        buckets = [b["Name"] for b in s3.list_buckets(Prefix=prefix, BucketRegion=region).get("Buckets", [])
                   if b["Name"].startswith(prefix)]
    except ClientError as e:
        log(f"  list_buckets: {e}; no bucket deleted", "  ⚠️ ")
        return False
    for name in buckets:
        try:
            loc = s3.get_bucket_location(Bucket=name).get("LocationConstraint") or "us-east-1"
        except ClientError as e:
            if _code(e) != "NoSuchBucket":
                log(f"  bucket {name}: get_bucket_location failed ({e})", "  ⚠️ ")
                ok = False
            continue
        # Any stage's audit bucket the cms-<stage>- prefix reaches (e.g. a hyphenated stage's) is kept: the safe side;
        # the flag deletes only this stage's.
        if loc != region or keep_ota_audit_bucket(name, stage, delete_ota_audit):
            continue
        made, why = _stack_made(s3, name, stage)
        if made is None:
            log(f"  bucket {name}: {why}; kept", "  ⚠️ ")
            ok = False
            continue
        if not made or preflight._is_operator_owned(name):
            log(f"  keeping bucket {name}: {why if not made else 'operator-owned'}", "  ℹ️ ")
            continue
        log(f"  deleting retained bucket {name} (stack {why})", "  🪣")
        if dry_run:
            continue
        try:
            for page in s3.get_paginator("list_object_versions").paginate(Bucket=name):
                objs = [{"Key": v["Key"], "VersionId": v["VersionId"]}
                        for v in (page.get("Versions") or []) + (page.get("DeleteMarkers") or [])]
                for i in range(0, len(objs), 1000):
                    s3.delete_objects(Bucket=name, Delete={"Objects": objs[i:i + 1000]})
            s3.delete_bucket(Bucket=name)
        except ClientError as e:
            if _code(e) != "NoSuchBucket":
                log(f"  bucket {name}: {e}", "  ⚠️ ")
                ok = False
    return ok
