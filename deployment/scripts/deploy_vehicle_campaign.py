#!/usr/bin/env python3
"""Deploy a FleetWise collection-scheme campaign to a single vehicle.

WHY THIS EXISTS
---------------
A vehicle can be fully provisioned — IoT thing created, ACTIVE certificate,
``enrollmentStatus: ACTIVE``, healthy resident FWE agent — and still collect
**nothing**, because FleetWise Edge only collects CAN signals that an active
campaign (collection scheme) asks for. With no campaign the agent reads the bus
and discards every frame, reporting ``0 documents`` in its checkin.

That is a silent failure: a trip simulation runs, emits CAN frames, reaches
``status: completed``, and materialises zero trips and zero telemetry. Nothing
in the UI, the simulations table, or the vehicle record indicates a problem.
Found 2026-09-01 on MRDCW01H8PC00V7RD / MRDN0000000000012; see
``issues/2026-09-01-trip-simulation-zero-telemetry-no-campaign/``.

Campaign deployment is currently a MANUAL step. The v2 assignment design in
``modules/campaign_manager/campaign_assignment_lambda.py`` is **not deployed**
(no campaign Lambdas exist, and the ``VEHICLE_CAMPAIGNS_TABLE`` it requires was
never created), so nothing provisions a campaign when a vehicle is enrolled.
This script is the stopgap until that gap is closed structurally — see backlog
row ``Cert follows model`` P1, which makes the same argument for certificates:
if a vehicle is created, it should be created working.

THE NAME THAT MATTERS
---------------------
``--vehicle-name`` must be the name the FWE agent **registers under**, which is
the ``VEHICLE_NAME`` env var on its ECS task — NOT the ``thingName`` recorded in
``cms-{stage}-storage-vehicle-certificates``. On MRDCW01H8PC00V7RD those disagree:
the agent registers as ``MRDN0000000000012`` while the cert row still says
``1G1FY6S07N4100001``. Targeting the cert's value produces a campaign that is
never delivered, and nothing reports an error. Read the live value with:

    aws ecs describe-tasks --cluster cms-{stage}-simulation --tasks <taskId> \\
      --query 'tasks[0].overrides.containerOverrides[?name==`fwe-agent`]' \\
      --region <region>

Usage
-----
    # Dry-run (default — writes nothing):
    DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2 \\
      python3 deploy_vehicle_campaign.py --vehicle-name MRDN0000000000012

    # Apply:
    DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2 \\
      python3 deploy_vehicle_campaign.py --vehicle-name MRDN0000000000012 --apply

Idempotent: re-running with --apply overwrites the same campaignId with the same
content. Safe to re-run.
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timezone

import boto3

DEFAULT_TEMPLATE = "cms-fleet-gps-10s"


def _tables(stage: str, region: str, profile: str | None):
    """Return (campaigns, vehicles, model_manifest, decoder_manifest) tables."""
    session = boto3.Session(profile_name=profile, region_name=region) if profile \
        else boto3.Session(region_name=region)
    ddb = session.resource("dynamodb")
    return (
        ddb.Table(f"cms-{stage}-campaigns"),
        ddb.Table(f"cms-{stage}-storage-vehicles"),
        ddb.Table(f"cms-{stage}-model-manifest"),
        ddb.Table(f"cms-{stage}-decoder-manifest"),
    )


def _version_key(row: dict):
    """Sort key: integer versions rank above lexical ones."""
    v = row.get("modelManifestVersion", "")
    try:
        return (1, int(v), "")
    except (ValueError, TypeError):
        return (0, 0, str(v))


def _resolve_manifest_ref(model_tbl, decoder_tbl, vehicle: dict) -> tuple[str | None, str | None]:
    """Resolve a car's decoder manifest (spec 2026-12-07-retire-cms-fleet-model D2/D3).

    The car's model (``modelManifestName``) → its highest ACTIVE model row → that row's
    ``decoderManifestRef`` → a usable pointer (``DECODER#{ref}#1`` / ``CURRENT_BUILD`` with a
    ``syncId`` and a non-blank ``s3Key``). Any ``decoderManifestRef`` on the vehicle row is
    never read. Returns ``(ref, None)`` or ``(None, <D3 reason>)``; there is no fallback.
    """
    model_name = (vehicle.get("modelManifestName") or "").strip()
    if not model_name:
        return None, "no model"
    rows: list = []
    kwargs: dict = {}
    while True:
        resp = model_tbl.scan(**kwargs)
        rows.extend(resp.get("Items", []))
        lek = resp.get("LastEvaluatedKey")
        if not lek:
            break
        kwargs["ExclusiveStartKey"] = lek
    active = [r for r in rows
              if r.get("modelManifestName") == model_name and r.get("status") == "ACTIVE"]
    if not active:
        return None, f"unknown model {model_name}"
    ref = (max(active, key=_version_key).get("decoderManifestRef") or "").strip()
    if not ref:
        return None, "model has no decoderManifestRef"
    ptr = decoder_tbl.get_item(
        Key={"pk": f"DECODER#{ref}#1", "sk": "CURRENT_BUILD"}).get("Item")
    if not ptr or not ptr.get("syncId"):
        return None, f"{ref} not published"
    if not (ptr.get("s3Key") or "").strip():
        return None, "pointer has no s3Key"
    return ref, None


def _find_template(campaigns, name: str) -> dict:
    """Fetch the template row for a campaign name (targetArn == 'template')."""
    resp = campaigns.scan(
        FilterExpression="campaignName = :n AND targetArn = :t",
        ExpressionAttributeValues={":n": name, ":t": "template"},
    )
    items = resp.get("Items", [])
    if not items:
        raise SystemExit(
            f"ERROR: no template campaign named '{name}' (targetArn='template') in "
            f"{campaigns.name}.\nAvailable templates: "
            + ", ".join(sorted({
                i.get("campaignName", "?")
                for i in campaigns.scan().get("Items", [])
                if i.get("targetArn") == "template"
            }))
        )
    return items[0]


def _find_vehicle(vehicles, vehicle_name: str) -> dict | None:
    """Locate the vehicle record by VIN (the FWE VEHICLE_NAME is the VIN)."""
    resp = vehicles.scan(
        FilterExpression="vin = :v",
        ExpressionAttributeValues={":v": vehicle_name},
    )
    items = resp.get("Items", [])
    return items[0] if items else None


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--vehicle-name", required=True,
                   help="The FWE agent's VEHICLE_NAME (the VIN), NOT the cert row's thingName.")
    p.add_argument("--template", default=DEFAULT_TEMPLATE,
                   help=f"Template campaign name to derive from (default: {DEFAULT_TEMPLATE})")
    p.add_argument("--apply", action="store_true",
                   help="Write the campaign. Omit for a dry-run.")
    p.add_argument("--force", action="store_true",
                   help="Proceed even if the template's restrictToDecoderManifest pin does not "
                        "match the car's model's decoderManifestRef. Never overrides an "
                        "unresolved manifest.")
    args = p.parse_args()

    stage = os.environ.get("DEPLOYMENT_STAGE", "staging")
    region = os.environ.get("AWS_REGION", "us-west-2")
    profile = os.environ.get("AWS_PROFILE") or None

    campaigns, vehicles, model_tbl, decoder_tbl = _tables(stage, region, profile)
    mode = "APPLY" if args.apply else "DRY-RUN"
    print(f"[{mode}] stage={stage} region={region} vehicle={args.vehicle_name}")

    template = _find_template(campaigns, args.template)
    signals = template.get("signalsToCollect", [])
    scheme = template.get("collectionScheme", {})
    pin = (template.get("restrictToDecoderManifest") or "").strip()

    # Guard: refuse S&F, buffered (maxSampleCount>1), or malformed collectionScheme.
    # These templates must be assigned through data-processing /api/v1/campaigns/assign,
    # which runs the lake gate, per-car cap, and feature-gate checks.
    if "collectionScheme" in template:
        if not isinstance(scheme, dict):
            print(
                f"  ERROR: template '{args.template}' has a collectionScheme "
                f"that is not a dict (type={type(scheme).__name__!r}); "
                f"such a campaign must be assigned through the data-processing "
                f"/api/v1/campaigns/assign route."
            )
            return 1
        if "dataPartitions" in scheme:
            print(
                f"  ERROR: template '{args.template}' is a store-and-forward "
                f"(S&F) campaign (collectionScheme.dataPartitions present); "
                f"such a campaign must be assigned through the data-processing "
                f"/api/v1/campaigns/assign route."
            )
            return 1
        _opts = scheme.get("signalOptions") or []
        if isinstance(_opts, dict):
            _opts = list(_opts.values())
        _max_buf = 1
        for _o in _opts:
            if isinstance(_o, dict):
                _raw = _o.get("maxSampleCount")
                try:
                    _v = int(_raw) if _raw is not None else 1
                except (TypeError, ValueError):
                    _v = 1
                if _v > _max_buf:
                    _max_buf = _v
        if _max_buf > 1:
            print(
                f"  ERROR: template '{args.template}' has maxSampleCount={_max_buf} "
                f"in collectionScheme.signalOptions (a buffered scheme); "
                f"such a campaign must be assigned through the data-processing "
                f"/api/v1/campaigns/assign route."
            )
            return 1

    # Legacy decoderManifestId guard (spec 2026-12-07-retire-cms-fleet-model § D4).
    # A pin supersedes the legacy value; with no pin ANY non-blank value refuses.
    if not pin:
        legacy_dmid = (template.get("decoderManifestId") or "").strip()
        if legacy_dmid:
            print(
                f"  ERROR: template '{args.template}' has LEGACY_MANIFEST_ID: {legacy_dmid}. "
                "Remove it, or set restrictToDecoderManifest."
            )
            return 1

    print(f"  template        : {args.template} (pin={pin!r}, "
          f"{len(signals)} signals, scheme={scheme})")

    # Guard: the car's manifest must resolve (D2/D3), and a pin must name it.
    vehicle = _find_vehicle(vehicles, args.vehicle_name)
    if vehicle is None:
        print(f"  WARNING: no vehicle row with vin={args.vehicle_name} in {vehicles.name}. "
              f"Cannot verify decoder manifest match.")
        if not args.force:
            print("  Refusing without --force: a campaign for an unknown vehicle is "
                  "almost certainly a wrong --vehicle-name (see module docstring).")
            return 1
    else:
        v_model_ref, unresolved = _resolve_manifest_ref(model_tbl, decoder_tbl, vehicle)
        print(f"  vehicle         : {vehicle.get('vehicleId')} "
              f"(fleet={vehicle.get('fleetId')}, model={vehicle.get('modelManifestName')}, "
              f"modelRef={v_model_ref})")
        if unresolved:
            print(
                f"  ERROR: NOT_SENT: {unresolved}. The car's decoder manifest does not "
                "resolve, so no campaign would reach it; nothing written (--force does not "
                "override this)."
            )
            return 1
        if pin and pin != v_model_ref and not args.force:
            print(
                f"  ERROR: pin mismatch — the car's model uses '{v_model_ref}', "
                f"template pin is '{pin}'. "
                "The agent could not decode the requested signals. "
                "Re-run with --force only if you know this is safe."
            )
            return 1

    campaign_id = f"{args.template}-{args.vehicle_name}"
    target = f"vehicle:{args.vehicle_name}"
    existing = campaigns.get_item(Key={"campaignId": campaign_id}).get("Item")

    item = {
        "campaignId": campaign_id,
        "campaignName": args.template,
        "category": template.get("category", "telemetry"),
        "collectionScheme": scheme,
        "description": template.get("description", ""),
        "owner": template.get("owner", "oem"),
        "signalsToCollect": signals,
        "signalCount": len(signals),
        "status": "RUNNING",
        "syncStatus": "PENDING",
        "targetArn": target,
        "createdAt": (existing or {}).get(
            "createdAt", datetime.now(timezone.utc).isoformat()
        ),
        "updatedAt": datetime.now(timezone.utc).isoformat(),
        "source": "deploy_vehicle_campaign.py",
    }
    if pin:
        item["restrictToDecoderManifest"] = pin

    print(f"  campaignId      : {campaign_id}")
    print(f"  targetArn       : {target}")
    print(f"  status          : RUNNING  (syncStatus=PENDING; the campaign-sync "
          f"Flink app sets HEALTHY once delivered)")
    print(f"  already exists  : {'yes — will overwrite identically' if existing else 'no'}")

    if not args.apply:
        print("\nDRY-RUN — nothing written. Re-run with --apply to deploy.")
        return 0

    campaigns.put_item(Item=item)
    print("\n  wrote campaign row.")

    check = campaigns.get_item(Key={"campaignId": campaign_id}).get("Item")
    if not check or check.get("targetArn") != target or check.get("status") != "RUNNING":
        print("  ERROR: post-write verification failed.")
        return 1
    print(f"  verified: {campaign_id} status={check['status']} target={check['targetArn']}")
    print("\nNext: the campaign-sync Flink app pushes the scheme to the agent over MQTT. "
          "Confirm delivery by watching the agent's checkin document count go above zero:")
    print(f"  aws logs filter-log-events --log-group-name /ecs/cms-{stage}/fwe-agent \\\n"
          f"    --region {region} --filter-pattern 'Checkin data' --limit 5")
    print("A checkin reading 'with 0 documents: []' means the scheme has NOT arrived yet.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
