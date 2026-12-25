#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Migrate IoT certificate-to-thing bindings to exclusive association and scoped device policy.

Spec: .kiro/specs/2026-10-01-cms-iot-device-policy-vin-binding/spec.md § Design 3

Modes
-----
(default) dry run
    Prints the per-thing plan. Zero write calls.

--apply
    Per thing:
      1. Resolve vehicleId from DynamoDB vehicles table (vin-index).
      2. Set vehicleId thing attribute via update_thing.
      3. Detach the current certificate then re-attach as EXCLUSIVE_THING
         (T1.1: no in-place type change — must detach then re-attach).
      4. Attach CMS-Vehicle-IoT-Policy-Scoped and CMS-Vehicle-IoT-Policy-Sim (CMS stores
         the key for the car's simulators).  Broad policy stays attached.
    Refuses to start if any two things in the candidate set map to the same vehicleId.
    Records per-thing applied_at timestamp to --results when --results is given.

--verify
    Per thing: calls verify_vehicle() from iot_vin_binding_verify (lazy import) with
    the broad policy in skip_policies.  Writes per-thing results to --results.

--cutover
    Reads --results.  For each thing with passed=True and verified_at > applied_at,
    detaches CMS-Vehicle-IoT-Policy.  --results is required and must exist.

--rollback
    Re-attaches CMS-Vehicle-IoT-Policy to every thing.  If the policy no longer exists
    it is re-created from --broad-policy-doc (a committed JSON file).

Common options
--------------
--stage {staging,prod}          Required.
--things THING [THING ...]       Operate on these things only (default: discover all).
--results PATH                  JSON state file (written by --apply / --verify;
                                required by --cutover).
--region REGION                 Default: us-west-2.
--profile PROFILE               Default: default.
--broad-policy-doc PATH         Fallback document for --rollback re-creation.

Safety
------
* Dry run is the default; --apply / --verify / --cutover / --rollback must be explicit.
* Thing names are printed as last-4 characters only.
* Never deletes a thing, certificate, or policy.
* Idempotent on re-run.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import Optional

import boto3
from botocore.exceptions import ClientError

# Bounded paging shared with main_api (issue
# 2026-10-02-iot-create-path-list-things-loop-never-ends-on-mock): raises instead
# of looping on a list response it cannot page on.
_HANDLER_DIR = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "..", "..", "modules", "cms_ui", "source", "handlers", "main_api",
)
if _HANDLER_DIR not in sys.path:
    sys.path.insert(0, _HANDLER_DIR)
from iot_device_policy import collect_pages  # noqa: E402

_DEFAULT_REGION = "us-west-2"
_DEFAULT_STAGE = "staging"

SCOPED_POLICY_NAME = "CMS-Vehicle-IoT-Policy-Scoped"
# The {vin}-sim / {vin}-sim-* client IDs (issue 2026-12-17-device-policy-sim-client-ids-any-cert).
SIM_POLICY_NAME = "CMS-Vehicle-IoT-Policy-Sim"
BROAD_POLICY_NAME = "CMS-Vehicle-IoT-Policy"
# The legacy policies a certificate can be moved off (T3.3): the broad runtime policy,
# and the CDK-managed cms-device-policy that VEH-MICH-001 was on. Selected with
# --legacy-policy; --verify skips it, --cutover detaches it, --rollback restores it.
DEVICE_POLICY_NAME = "cms-device-policy"
LEGACY_POLICY_CHOICES = (BROAD_POLICY_NAME, DEVICE_POLICY_NAME)
# sha256 of the committed documents in the spec folder
# (legacy-policy-<name>.json). --rollback re-creates a missing policy only from
# the document pinned for that policy, unless --allow-unpinned-doc (security
# review T3.3: the shape check alone accepts an allow-all document).
LEGACY_POLICY_DOC_SHA256 = {
    BROAD_POLICY_NAME: "0b743d49dcc58ed68c4ce2755deea52117dcab1c844570997b096667a7d64c91",
    DEVICE_POLICY_NAME: "3954730820da777b3c5a3a5e66b44b0299ead987a3356fa2853c916ce4122546",
}


# ── VIN redaction ─────────────────────────────────────────────────────────

def _last4(s: str) -> str:
    """Return last 4 characters of s for safe printing (never embed full VINs)."""
    return s[-4:] if len(s) >= 4 else s


# ── State file ─────────────────────────────────────────────────────────────

def _load_results(path: str) -> dict:
    """Load the JSON state file; return empty dict if file does not exist or is empty."""
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as fh:
        content = fh.read().strip()
    if not content:
        return {}
    return json.loads(content)


def _save_results(path: str, data: dict) -> None:
    """Persist the state file atomically: write a sibling temp file, then rename.

    The file holds the cut-over records ``--rollback`` relies on, and is now
    rewritten after every thing, so a torn write must not be possible.
    """
    tmp = f"{path}.tmp-{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


# ── IoT read helpers ───────────────────────────────────────────────────────

def _list_cert_arns(iot, thing_name: str) -> list[str]:
    """Return every certificate principal attached to thing_name (all pages)."""
    principals = collect_pages(iot.list_thing_principals, "principals", thingName=thing_name)
    return [p for p in principals if ":cert/" in p]


def _get_cert_arn(iot, thing_name: str) -> Optional[str]:
    """Return the thing's only certificate ARN, or None (with the reason printed).

    Review Group 2 W16: a re-enrollment mints a second certificate on an existing
    thing. Acting on "the first" certificate could cut a thing over while another
    certificate keeps the broad policy, so a thing with more than one certificate
    is refused until the extra certificate is retired (decisions.md, 2026-10-02).
    """
    try:
        certs = _list_cert_arns(iot, thing_name)
    except ClientError as exc:
        print(f"  [SKIP] ...{_last4(thing_name)}: list_thing_principals failed: {exc}", file=sys.stderr)
        return None
    if len(certs) == 1:
        return certs[0]
    if not certs:
        print(f"  [SKIP] ...{_last4(thing_name)}: no certificate attached", file=sys.stderr)
    else:
        print(
            f"  [REFUSE] ...{_last4(thing_name)}: {len(certs)} certificates attached; "
            "retire the extra certificate(s) first, then re-run",
            file=sys.stderr,
        )
    return None


_POLICY_PAGES_MAX = 50


def _principal_policy_names(iot, cert_arn: str) -> set[str]:
    """Every policy attached to cert_arn, following ``nextMarker`` to the end.

    Security review T3.3: a single page could miss a legacy policy, and the cutover's
    "nothing legacy still attached" check would then pass wrongly. Raises
    ``RuntimeError`` on a repeated marker or too many pages instead of looping.
    """
    names: set[str] = set()
    seen: set = set()
    kwargs: dict = {"principal": cert_arn}
    for _ in range(_POLICY_PAGES_MAX):
        resp = iot.list_principal_policies(**kwargs)
        names |= {p["policyName"] for p in resp.get("policies", [])}
        marker = resp.get("nextMarker")
        if not marker:
            return names
        if not isinstance(marker, str) or marker in seen:
            raise RuntimeError("list_principal_policies returned an unusable nextMarker")
        seen.add(marker)
        kwargs["marker"] = marker
    raise RuntimeError(f"list_principal_policies ran past {_POLICY_PAGES_MAX} pages")


def _is_policy_attached(iot, cert_arn: str, policy_name: str) -> bool:
    """Return True if policy_name is currently attached to cert_arn."""
    try:
        return policy_name in _principal_policy_names(iot, cert_arn)
    except (ClientError, RuntimeError):
        return False


def _is_exclusive(iot, thing_name: str, cert_arn: str) -> bool:
    """Return True if cert_arn is attached to thing_name as EXCLUSIVE_THING."""
    try:
        resp = iot.list_thing_principals_v2(thingName=thing_name)
        for obj in resp.get("thingPrincipalObjects", []):
            if obj.get("principal") == cert_arn:
                return obj.get("thingPrincipalType") == "EXCLUSIVE_THING"
        return False
    except ClientError:
        return False


def _get_thing_attribute(iot, thing_name: str, attr_name: str) -> Optional[str]:
    """Return the named attribute value from the IoT thing, or None."""
    try:
        resp = iot.describe_thing(thingName=thing_name)
        return resp.get("attributes", {}).get(attr_name)
    except ClientError:
        return None


# ── DynamoDB helper ────────────────────────────────────────────────────────

def _resolve_vehicle_id(ddb, stage: str, vin: str) -> Optional[str]:
    """Query the vehicles table vin-index for vehicleId.  Returns None if not found."""
    try:
        resp = ddb.query(
            TableName=f"cms-{stage}-storage-vehicles",
            IndexName="vin-index",
            KeyConditionExpression="vin = :v",
            ExpressionAttributeValues={":v": {"S": vin}},
            ProjectionExpression="vehicleId",
        )
        items = resp.get("Items", [])
        if not items:
            return None
        vid = items[0].get("vehicleId")
        # DDB client returns {"S": "..."} typed values
        if isinstance(vid, dict):
            return vid.get("S")
        return vid if isinstance(vid, str) else None
    except ClientError as exc:
        print(f"  [ERROR] DDB vin-index query ...{_last4(vin)}: {exc}", file=sys.stderr)
        return None


# ── Discovery ──────────────────────────────────────────────────────────────

def _discover_things(iot) -> list[str]:
    """Return all thing names from IoT (paginated)."""
    return [t["thingName"] for t in collect_pages(iot.list_things, "things")]


# ── --apply ────────────────────────────────────────────────────────────────

#: Backoff between re-attach attempts after DetachThingPrincipal, which the API
#: reference calls asynchronous ("might take several seconds to propagate").
_REATTACH_DELAYS = (1, 2, 4, 8, 8, 8)
_sleep = time.sleep


def _attach_with_retry(iot, thing_name: str, cert_arn: str, principal_type: str) -> bool:
    """attach_thing_principal with bounded retries. Returns True on success."""
    for attempt, delay in enumerate((0,) + _REATTACH_DELAYS):
        if delay:
            _sleep(delay)
        try:
            iot.attach_thing_principal(
                thingName=thing_name,
                principal=cert_arn,
                thingPrincipalType=principal_type,
            )
            return True
        except ClientError as exc:
            print(
                f"  [RETRY] ...{_last4(thing_name)}: attach {principal_type} attempt "
                f"{attempt + 1} failed: {exc.response['Error'].get('Code')}",
                file=sys.stderr,
            )
    return False


def _apply_thing(
    iot,
    thing_name: str,
    vehicle_id: str,
    dry_run: bool,
) -> bool:
    """Apply exclusive binding + scoped policy for one thing.

    Steps (all idempotent):
      1. Get the cert ARN.
      2. Set vehicleId thing attribute (update_thing) unless already correct.
      3. Detach then re-attach cert as EXCLUSIVE_THING unless already exclusive.
      4. Attach CMS-Vehicle-IoT-Policy-Scoped, then CMS-Vehicle-IoT-Policy-Sim, each
         unless already attached.

    Returns True on success (or dry-run preview).
    """
    pfx = "[DRY-RUN] " if dry_run else ""

    # Step 1 — cert ARN
    cert_arn = _get_cert_arn(iot, thing_name)
    if not cert_arn:
        print(
            f"  [SKIP] ...{_last4(thing_name)}: no certificate attached",
            file=sys.stderr,
        )
        return False

    # Step 2 — vehicleId attribute
    existing_vid = _get_thing_attribute(iot, thing_name, "vehicleId")
    if existing_vid == vehicle_id:
        print(f"  ...{_last4(thing_name)}: vehicleId attribute already set — skip")
    else:
        print(f"  {pfx}...{_last4(thing_name)}: set vehicleId={vehicle_id}")
        if not dry_run:
            iot.update_thing(
                thingName=thing_name,
                attributePayload={"attributes": {"vehicleId": vehicle_id}, "merge": True},
            )

    # Step 3 — exclusive association (detach then re-attach; no in-place change)
    if _is_exclusive(iot, thing_name, cert_arn):
        print(f"  ...{_last4(thing_name)}: cert already EXCLUSIVE_THING — skip re-attach")
    else:
        print(f"  {pfx}...{_last4(thing_name)}: detach then re-attach as EXCLUSIVE_THING")
        if not dry_run:
            iot.detach_thing_principal(thingName=thing_name, principal=cert_arn)
            if not _attach_with_retry(iot, thing_name, cert_arn, "EXCLUSIVE_THING"):
                # Put the certificate back where it was, so the vehicle keeps
                # working on the broad policy and can be found through its thing.
                restored = _attach_with_retry(iot, thing_name, cert_arn, "NON_EXCLUSIVE_THING")
                print(
                    f"  [ERROR] ...{_last4(thing_name)}: EXCLUSIVE_THING re-attach failed; "
                    f"previous attachment {'restored' if restored else 'NOT restored — fix by hand'}",
                    file=sys.stderr,
                )
                return False

    # Step 4 — the two CMS device policies (scoped, then sim)
    for policy_name in (SCOPED_POLICY_NAME, SIM_POLICY_NAME):
        if _is_policy_attached(iot, cert_arn, policy_name):
            print(f"  ...{_last4(thing_name)}: {policy_name} already attached — skip")
        else:
            print(f"  {pfx}...{_last4(thing_name)}: attach {policy_name}")
            if not dry_run:
                iot.attach_principal_policy(policyName=policy_name, principal=cert_arn)

    return True


def cmd_apply(
    iot,
    ddb,
    stage: str,
    things: list[str],
    results: dict,
    dry_run: bool,
    save=lambda: None,
) -> int:
    """Execute apply (or dry-run) for the given things.  Returns 0 on success."""
    from collections import Counter

    # Resolve vehicleIds for all candidate things
    vid_map: dict[str, str] = {}
    for thing_name in things:
        # Primary source: DDB vin-index
        vid = _resolve_vehicle_id(ddb, stage, thing_name)
        if vid is None:
            # Fallback: vehicleId attribute may already be set (partial prior run)
            vid = _get_thing_attribute(iot, thing_name, "vehicleId")
        if vid is None:
            print(
                f"  [WARN] ...{_last4(thing_name)}: vehicleId not found — skip",
                file=sys.stderr,
            )
            continue
        vid_map[thing_name] = vid

    # Duplicate vehicleId check — refuse before touching anything
    counts = Counter(vid_map.values())
    duplicates = {
        vid: [t for t, v in vid_map.items() if v == vid]
        for vid, cnt in counts.items()
        if cnt > 1
    }
    if duplicates:
        print(
            "[ERROR] Refusing: multiple things share a vehicleId:",
            file=sys.stderr,
        )
        for vid, lst in duplicates.items():
            print(
                f"  vehicleId={vid}: things=[{', '.join('...' + _last4(t) for t in lst)}]",
                file=sys.stderr,
            )
        return 1

    errors = 0
    for thing_name, vehicle_id in vid_map.items():
        ok = _apply_thing(iot, thing_name, vehicle_id, dry_run)
        if not dry_run:
            entry = results.setdefault(thing_name, {})
            if ok:
                entry["applied_at"] = time.time()
                entry["cert_arn"] = _get_cert_arn(iot, thing_name)
                entry.pop("apply_error", None)
            else:
                entry["apply_error"] = time.time()
            save()  # after every thing, so an abort leaves an accurate file
        if not ok:
            errors += 1

    return 0 if errors == 0 else 1


# ── --verify ───────────────────────────────────────────────────────────────

def cmd_verify(
    iot,
    stage: str,
    region: str,
    account: str,
    things: list[str],
    results: dict,
    dry_run: bool,
    post_cutover: bool = False,
    save=lambda: None,
    b_pool: Optional[list[str]] = None,
    legacy_policy: str = BROAD_POLICY_NAME,
) -> int:
    """Run TestAuthorization matrix per vehicle (lazy import of verify_vehicle).

    Pre-cutover (default): one other vehicle as B, broad policy skipped, so the
    scoped policy is checked alone. Results go in ``passed``/``verified_at``,
    which ``--cutover`` reads.

    ``post_cutover=True`` (T3.2 Accept 6): nothing skipped and every other
    vehicle as B, so any remaining broad grant shows up as a DENIED row coming
    back ALLOWED. Results go in ``post_cutover_passed``/``post_cutover_verified_at``
    so they never gate or overwrite the pre-cutover result.

    Returns 0 when all things pass.
    """
    # Lazy import — T2.2a writes this module; another agent is working on it now.
    _SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
    if _SCRIPTS_DIR not in sys.path:
        sys.path.insert(0, _SCRIPTS_DIR)
    try:
        from iot_vin_binding_verify import Vehicle, verify_vehicle  # noqa: E402
    except ImportError as exc:
        print(f"[ERROR] Cannot import iot_vin_binding_verify: {exc}", file=sys.stderr)
        return 1

    def _invalidate(thing_name: str, reason: str) -> None:
        # Review Group 2 W20: a vehicle this run could not verify must not keep
        # an older passing entry that --cutover would act on.
        if dry_run or post_cutover:
            return
        entry = results.setdefault(thing_name, {})
        entry.update({"passed": False, "verified_at": time.time(), "verify_error": reason})
        save()

    errors = 0
    for thing_name in things:
        cert_arn = _get_cert_arn(iot, thing_name)
        if not cert_arn:
            _invalidate(thing_name, "no single certificate")
            errors += 1
            continue

        vehicle_id = _get_thing_attribute(iot, thing_name, "vehicleId")
        if not vehicle_id:
            print(
                f"  [SKIP] ...{_last4(thing_name)}: vehicleId attribute missing",
                file=sys.stderr,
            )
            _invalidate(thing_name, "vehicleId attribute missing")
            errors += 1
            continue

        # Pick any other migrated thing as "B" for the matrix
        # B comes from every known thing, so verifying one canary with
        # --things CANARY still has a second vehicle for the DENIED rows.
        others = [t for t in (b_pool or things) if t != thing_name]
        if not others:
            print(
                f"  [WARN] ...{_last4(thing_name)}: only one thing; cannot build matrix pair",
                file=sys.stderr,
            )
            _invalidate(thing_name, "no second vehicle for the matrix")
            errors += 1
            continue

        a = Vehicle(thing_name=thing_name, vehicle_id=vehicle_id)

        if dry_run:
            print(f"  [DRY-RUN] Would verify ...{_last4(thing_name)}")
            continue

        b_names = others if post_cutover else others[:1]
        skip = [] if post_cutover else [legacy_policy]
        passed = True
        exclusive = True
        rows: list = []
        verify_failed = False
        for b_name in b_names:
            b_vehicle_id = _get_thing_attribute(iot, b_name, "vehicleId") or "UNKNOWN"
            b = Vehicle(thing_name=b_name, vehicle_id=b_vehicle_id)
            try:
                vresult = verify_vehicle(
                    iot=iot,
                    stage=stage,
                    region=region,
                    account=account,
                    a=a,
                    b=b,
                    cert_arn=cert_arn,
                    skip_policies=skip,
                    # --apply attached the sim policy; a cert without it fails the -sim rows.
                    sim_clients=True,
                )
            except Exception as exc:  # throttling, network: a failed verify, not a stale pass
                print(f"  [ERROR] ...{_last4(thing_name)}: verify raised: {exc}", file=sys.stderr)
                _invalidate(thing_name, f"verify raised: {type(exc).__name__}")
                verify_failed = True
                break
            passed = passed and bool(vresult.get("passed", False))
            exclusive = exclusive and bool(vresult.get("exclusive", False))
            rows.extend(vresult.get("rows", []))
        if verify_failed:
            errors += 1
            continue
        if post_cutover:
            results.setdefault(thing_name, {}).update(
                {
                    "post_cutover_passed": passed,
                    "post_cutover_verified_at": time.time(),
                    "post_cutover_rows": rows,
                }
            )
        else:
            entry = results.setdefault(thing_name, {})
            entry.pop("verify_error", None)
            entry.update(
                {
                    "passed": passed,
                    "verified_at": time.time(),
                    "cert_arn": cert_arn,
                    "rows": rows,
                    "exclusive": exclusive,
                }
            )
        save()  # after every thing, so an abort keeps this run's results
        verdict = "PASS" if passed else "FAIL"
        print(f"  ...{_last4(thing_name)}: {verdict}")
        if not passed:
            errors += 1

    return 0 if errors == 0 else 1


# ── --cutover ──────────────────────────────────────────────────────────────

def cmd_cutover(iot, things: list[str], results: dict, dry_run: bool, save=lambda: None,
                legacy_policy: str = BROAD_POLICY_NAME) -> int:
    """Detach the broad policy only where it is safe (review Group 2 C4, W15).

    For each thing, all must hold for the thing's current certificate:
      * a ``passed: true`` pre-cutover verify entry recorded for that certificate;
      * ``applied_at`` present and earlier than ``verified_at``;
      * the scoped policy attached and the binding ``EXCLUSIVE_THING`` now.
    Records ``cut_over_at`` and ``cut_over_cert_arn``, which ``--rollback`` uses.

    Returns 0 on success.
    """
    pfx = "[DRY-RUN] " if dry_run else ""
    errors = 0

    for thing_name in things:
        entry = results.get(thing_name, {})
        tag = f"...{_last4(thing_name)}"

        if entry.get("passed") is not True:
            print(f"  [SKIP] {tag}: verify not passed")
            continue
        applied_at = entry.get("applied_at")
        verified_at = entry.get("verified_at")
        if not applied_at or not verified_at or float(verified_at) <= float(applied_at):
            print(f"  [SKIP] {tag}: needs --apply then a later --verify")
            continue

        cert_arn = _get_cert_arn(iot, thing_name)
        if not cert_arn:
            errors += 1
            continue
        if entry.get("cert_arn") != cert_arn:
            print(f"  [SKIP] {tag}: current certificate is not the one that was verified")
            continue
        try:
            attached = _principal_policy_names(iot, cert_arn)
        except (ClientError, RuntimeError) as exc:
            # Never record a cut-over the script couldn't confirm.
            print(f"  [ERROR] {tag}: could not read attached policies: {exc}", file=sys.stderr)
            errors += 1
            continue
        missing = [p for p in (SCOPED_POLICY_NAME, SIM_POLICY_NAME) if p not in attached]
        if missing:
            print(f"  [SKIP] {tag}: {', '.join(missing)} not attached")
            continue
        if not _is_exclusive(iot, thing_name, cert_arn):
            print(f"  [SKIP] {tag}: binding is not EXCLUSIVE_THING")
            continue

        broad_on = legacy_policy in attached
        if not broad_on:
            if entry.get("cut_over_at"):
                # Review T3.3 cycle 3 W1: an earlier cut-over's record is what
                # --rollback uses. Never rewrite it from a later run.
                print(f"  {tag}: already cut over — record left unchanged")
                continue
            print(f"  {tag}: {legacy_policy} already detached — idempotent skip")
        else:
            print(f"  {pfx}{tag}: detach {legacy_policy}")
            if dry_run:
                continue
            try:
                iot.detach_principal_policy(policyName=legacy_policy, principal=cert_arn)
            except ClientError as exc:
                print(f"  [ERROR] {tag}: {exc}", file=sys.stderr)
                errors += 1
                continue
        # Review T3.3 cycle 3 W1: never record a cut-over while any legacy policy is
        # still attached (e.g. --legacy-policy left at its default for VEH-MICH-001).
        still_on = sorted((attached - {legacy_policy}) & set(LEGACY_POLICY_CHOICES))
        if still_on:
            print(f"  [ERROR] {tag}: {', '.join(still_on)} still attached; no cut-over recorded "
                  "(pass --legacy-policy for it)", file=sys.stderr)
            errors += 1
            continue
        if not dry_run:
            entry["cut_over_at"] = time.time()
            entry["cut_over_cert_arn"] = cert_arn
            entry["cut_over_policy"] = legacy_policy
            save()

    return 0 if errors == 0 else 1


# ── --rollback ─────────────────────────────────────────────────────────────

def cmd_rollback(
    iot,
    things: list[str],
    dry_run: bool,
    broad_policy_doc_path: Optional[str] = None,
    results: Optional[dict] = None,
    explicit: bool = False,
    save=lambda: None,
    legacy_policy: str = BROAD_POLICY_NAME,
    allow_unpinned_doc: bool = False,
) -> int:
    """Re-attach the legacy policy (``--legacy-policy``, default the broad one).
    Re-creates it from the committed document if it no longer exists (T3.3 records
    both legacy documents before retirement).

    Review Group 2 W17: rollback is the inverse of cutover. By default it acts only
    on certificates recorded as cut over in the results file. ``explicit=True``
    (``--things`` or ``--all``) acts on the named things' certificates instead.

    Returns 0 on success.
    """
    results = results if results is not None else {}
    unresolved = 0
    if explicit:
        targets = []
        for thing_name in things:
            cert = _get_cert_arn(iot, thing_name)
            if cert:
                targets.append((thing_name, cert))
            else:
                unresolved += 1  # review Group 2 W23: a skipped thing is not a success
    else:
        targets = [
            (t, e["cut_over_cert_arn"])
            for t, e in results.items()
            if e.get("cut_over_at") and e.get("cut_over_cert_arn")
            # Entries from before T3.3 carry no cut_over_policy: they were cut over
            # from the broad policy.
            and e.get("cut_over_policy", BROAD_POLICY_NAME) == legacy_policy
        ]
        if not targets:
            print(
                "[ERROR] --rollback found no cut-over entries in --results; "
                "name vehicles with --things, or pass --all",
                file=sys.stderr,
            )
            return 1
    pfx = "[DRY-RUN] " if dry_run else ""

    # Ensure the broad policy exists first
    broad_exists = True
    try:
        iot.get_policy(policyName=legacy_policy)
    except ClientError as exc:
        code = exc.response["Error"]["Code"]
        if code == "ResourceNotFoundException":
            broad_exists = False
        else:
            print(f"  [ERROR] get_policy({legacy_policy}): {exc}", file=sys.stderr)
            return 1

    if not broad_exists:
        if not broad_policy_doc_path or not os.path.exists(broad_policy_doc_path):
            print(
                f"[ERROR] Policy {legacy_policy!r} not found and no --broad-policy-doc "
                "supplied (or file missing). Commit the broad policy document first (T3.3).",
                file=sys.stderr,
            )
            return 1

        with open(broad_policy_doc_path, encoding="utf-8") as fh:
            doc_str = fh.read()
        # Security review Group 2 S2: this file becomes a trusted policy, so check
        # its shape and print its digest for the operator to compare with the
        # copy committed in the spec folder (T3.3).
        try:
            parsed = json.loads(doc_str)
            ok_shape = (
                isinstance(parsed, dict)
                and parsed.get("Version") == "2012-10-17"
                and isinstance(parsed.get("Statement"), list)
                and parsed["Statement"]
                and all(st.get("Effect") == "Allow" for st in parsed["Statement"])
                and len("".join(doc_str.split())) < 2048
            )
        except ValueError:
            ok_shape = False
        if not ok_shape:
            print(f"[ERROR] {broad_policy_doc_path} is not a valid IoT policy document.", file=sys.stderr)
            return 1
        import hashlib
        digest = hashlib.sha256(doc_str.encode()).hexdigest()
        print(f"  {legacy_policy} document sha256={digest}")
        if digest != LEGACY_POLICY_DOC_SHA256.get(legacy_policy) and not allow_unpinned_doc:
            print(
                f"[ERROR] {broad_policy_doc_path} is not the committed {legacy_policy} document "
                "(sha256 mismatch). Use the spec folder's legacy-policy file, or pass "
                "--allow-unpinned-doc if you mean to install a different document.",
                file=sys.stderr,
            )
            return 1
        print(f"  {pfx}Re-creating {legacy_policy} from {broad_policy_doc_path}")
        if not dry_run:
            try:
                iot.create_policy(
                    policyName=legacy_policy,
                    policyDocument=doc_str,
                )
            except ClientError as exc:
                code = exc.response["Error"]["Code"]
                if code != "ResourceAlreadyExistsException":
                    print(
                        f"  [ERROR] create_policy({legacy_policy}): {exc}",
                        file=sys.stderr,
                    )
                    return 1

    errors = unresolved
    for thing_name, cert_arn in targets:
        if _is_policy_attached(iot, cert_arn, legacy_policy):
            print(
                f"  ...{_last4(thing_name)}: {legacy_policy} already attached — idempotent skip"
            )
            continue

        print(f"  {pfx}...{_last4(thing_name)}: attach {legacy_policy}")
        if not dry_run:
            try:
                iot.attach_principal_policy(
                    policyName=legacy_policy, principal=cert_arn
                )
                results.setdefault(thing_name, {})["rolled_back_at"] = time.time()
                save()
            except ClientError as exc:
                print(
                    f"  [ERROR] ...{_last4(thing_name)}: {exc}",
                    file=sys.stderr,
                )
                errors += 1

    return 0 if errors == 0 else 1


# ── Main entry point ───────────────────────────────────────────────────────

def run(args: argparse.Namespace) -> int:
    """Execute the mode selected by args.  Returns exit code."""
    stage: str = args.stage
    region: str = getattr(args, "region", _DEFAULT_REGION) or _DEFAULT_REGION
    profile: Optional[str] = getattr(args, "profile", None)

    mode_apply: bool = getattr(args, "apply", False)
    mode_verify: bool = getattr(args, "verify", False)
    mode_cutover: bool = getattr(args, "cutover", False)
    mode_rollback: bool = getattr(args, "rollback", False)
    post_cutover: bool = getattr(args, "post_cutover", False) is True

    results_path: Optional[str] = getattr(args, "results", None)

    # Validate --cutover requires --results
    if mode_cutover and not results_path:
        print("[ERROR] --cutover requires --results <path>.", file=sys.stderr)
        return 1
    if mode_cutover and not os.path.exists(results_path):
        print(f"[ERROR] --results file not found: {results_path!r}", file=sys.stderr)
        return 1

    dry_run = not any([mode_apply, mode_verify, mode_cutover, mode_rollback])

    session = boto3.Session(
        profile_name=profile or None,
        region_name=region,
    )
    iot = session.client("iot")
    ddb = session.client("dynamodb")

    # STS account lookup only needed for --verify
    account = "000000000000"
    if mode_verify:
        try:
            account = session.client("sts").get_caller_identity()["Account"]
        except Exception as exc:
            # Fail closed: TestAuthorization against a made-up account would
            # report every row as denied, which reads as a policy failure.
            print(f"[ERROR] STS GetCallerIdentity failed; cannot build ARNs: {exc}", file=sys.stderr)
            return 1

    # Determine thing list
    explicit_things: Optional[list[str]] = getattr(args, "things", None)
    all_things: bool = getattr(args, "all", False) is True
    if mode_rollback and not (explicit_things or all_things or results_path):
        print("[ERROR] --rollback needs --results (cut-over entries), --things, or --all.", file=sys.stderr)
        return 1
    thing_names: list[str] = explicit_things or _discover_things(iot)

    # Load existing results (if the file exists)
    results: dict = {}
    if results_path and os.path.exists(results_path):
        results = _load_results(results_path)

    def save() -> None:
        if results_path:
            _save_results(results_path, results)

    # T3.3: which legacy policy --verify skips, --cutover detaches and --rollback
    # restores. Anything but the two legacy names is refused before any call.
    legacy_policy = getattr(args, "legacy_policy", None)
    if not isinstance(legacy_policy, str):
        legacy_policy = BROAD_POLICY_NAME
    if legacy_policy not in LEGACY_POLICY_CHOICES:
        print(f"[ERROR] --legacy-policy must be one of {LEGACY_POLICY_CHOICES}", file=sys.stderr)
        return 1

    mode_label = (
        "--apply" if mode_apply
        else "--verify" if mode_verify
        else "--cutover" if mode_cutover
        else "--rollback" if mode_rollback
        else "dry-run"
    )
    print(
        f"migrate_iot_vin_binding.py  mode={mode_label}  "
        f"stage={stage}  things={len(thing_names)}"
    )

    if mode_apply:
        rc = cmd_apply(iot, ddb, stage, thing_names, results, dry_run=False, save=save)
    elif mode_verify:
        rc = cmd_verify(
            iot, stage, region, account, thing_names, results,
            dry_run=False, post_cutover=post_cutover, save=save,
            b_pool=sorted(set(_discover_things(iot)) | set(thing_names)) if explicit_things else None,
            legacy_policy=legacy_policy,
        )
    elif mode_cutover:
        rc = cmd_cutover(iot, thing_names, results, dry_run=False, save=save,
                         legacy_policy=legacy_policy)
    elif mode_rollback:
        broad_doc: Optional[str] = getattr(args, "broad_policy_doc", None)
        rc = cmd_rollback(
            iot, thing_names, dry_run=False, broad_policy_doc_path=broad_doc,
            results=results, explicit=bool(explicit_things or all_things), save=save,
            legacy_policy=legacy_policy,
            allow_unpinned_doc=getattr(args, "allow_unpinned_doc", False) is True,
        )
    else:
        # Dry run
        rc = cmd_apply(iot, ddb, stage, thing_names, results, dry_run=True)

    # Persist results after any mode that changes them (the modes also save
    # incrementally, after each thing).
    if results_path and (mode_apply or mode_verify or mode_cutover or mode_rollback) and results:
        _save_results(results_path, results)

    return rc


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Migrate IoT certificate-to-thing bindings to exclusive association "
            "and scoped device policy.\n\n"
            "Spec: .kiro/specs/2026-10-01-cms-iot-device-policy-vin-binding/spec.md § Design 3\n\n"
            "Dry run is the default; pass --apply / --verify / --cutover / --rollback to act."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--stage",
        required=True,
        choices=["staging", "prod"],
        help="Deployment stage.",
    )

    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--apply",
        action="store_true",
        default=False,
        help=(
            "Execute writes: set vehicleId attribute, re-attach cert as EXCLUSIVE_THING, "
            "attach CMS-Vehicle-IoT-Policy-Scoped and CMS-Vehicle-IoT-Policy-Sim.  "
            "Broad policy stays attached."
        ),
    )
    mode_group.add_argument(
        "--verify",
        action="store_true",
        default=False,
        help=(
            "Run TestAuthorization matrix per vehicle (via iot_vin_binding_verify) "
            "with the broad policy in skip_policies.  Writes results to --results."
        ),
    )
    mode_group.add_argument(
        "--cutover",
        action="store_true",
        default=False,
        help=(
            "Detach CMS-Vehicle-IoT-Policy from things with passed=True in --results, "
            "verified after their last --apply.  Requires --results."
        ),
    )
    mode_group.add_argument(
        "--rollback",
        action="store_true",
        default=False,
        help=(
            "Re-attach CMS-Vehicle-IoT-Policy.  Re-creates it from --broad-policy-doc "
            "if the policy no longer exists."
        ),
    )

    parser.add_argument(
        "--legacy-policy",
        dest="legacy_policy",
        choices=LEGACY_POLICY_CHOICES,
        default=BROAD_POLICY_NAME,
        help=(
            "Legacy policy to move off (default: %(default)s). --verify skips it, "
            "--cutover detaches it, --rollback re-attaches it (re-creating it from "
            "--broad-policy-doc if it no longer exists). Use cms-device-policy for "
            "VEH-MICH-001 (T3.3)."
        ),
    )
    parser.add_argument(
        "--allow-unpinned-doc",
        dest="allow_unpinned_doc",
        action="store_true",
        default=False,
        help=(
            "With --rollback: accept a --broad-policy-doc whose sha256 is not the committed "
            "document for the selected legacy policy."
        ),
    )
    parser.add_argument(
        "--all",
        dest="all",
        action="store_true",
        default=False,
        help="With --rollback: act on every discovered thing, not only recorded cut-over entries.",
    )
    parser.add_argument(
        "--post-cutover",
        dest="post_cutover",
        action="store_true",
        default=False,
        help=(
            "With --verify: skip no policies and check every other vehicle as B. "
            "Run after cutover; before cutover the broad policy makes DENIED rows fail."
        ),
    )
    parser.add_argument(
        "--results",
        metavar="PATH",
        default=None,
        help=(
            "JSON state file.  Written by --apply (applied_at) and --verify "
            "(verified_at, passed, rows).  Required by --cutover."
        ),
    )
    parser.add_argument(
        "--things",
        nargs="+",
        metavar="THING",
        default=None,
        help="Operate on these thing names only (default: discover all via ListThings).",
    )
    parser.add_argument(
        "--region",
        default=_DEFAULT_REGION,
        help=f"AWS region (default: {_DEFAULT_REGION}).",
    )
    parser.add_argument(
        "--profile",
        default=None,
        help="AWS named profile (default: use environment/instance credentials).",
    )
    parser.add_argument(
        "--broad-policy-doc",
        dest="broad_policy_doc",
        metavar="PATH",
        default=None,
        help=(
            "Path to committed broad-policy JSON document for --rollback re-creation "
            "(T3.3 commits this before retiring the policy)."
        ),
    )

    args = parser.parse_args()
    sys.exit(run(args))


if __name__ == "__main__":
    main()
