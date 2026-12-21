#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Provision an IoT certificate for one existing CMS vehicle (operator CLI).

Spec: ``.kiro/specs/2026-10-09-provision-vehicle-certificate/spec.md`` D8. Replaces
``backfill_veh_vo_001_cert.py``, which exited "Nothing to do" for any vehicle that already
had a model manifest and defaulted to the retired ``CMS-Fleet-Default`` manifest.

It makes exactly the checks and writes ``POST /api/v1/vehicles/{vehicleId}/certificate``
makes (``vehicle_cert_provision.provision_vehicle_certificate``): the key goes to Secrets
Manager only, the certificate is bound to the vehicle's thing (EXCLUSIVE_THING) with the
scoped policy, the row holds metadata only, and a vehicle that already has a certificate
is refused. A vehicle with no model manifest needs ``--model-manifest-name``.

Usage::

    # Dry run (read-only, guarded): prints the checks and what would be written.
    python3 deployment/scripts/provision_vehicle_certificate.py --vehicle-id <VEHICLE_ID>

    # Provision.
    python3 deployment/scripts/provision_vehicle_certificate.py --vehicle-id <VEHICLE_ID> \\
        [--vin <VIN>] [--model-manifest-name <NAME>] --apply --account-id <ACCOUNT_ID>

Exit codes: 0 done (or dry run passed), 1 refused by a check (the JSON says why),
2 argument, account or VIN mismatch, 3 an unexpected AWS or local error (its type is printed).

Never prints key material: only ids, names and counts.
"""

from __future__ import annotations

import argparse
import json
import os
import sys

_SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
_HANDLER_DIR = os.path.join(_SCRIPTS_DIR, "..", "..", "modules", "cms_ui", "source", "handlers",
                            "main_api")
for _p in (_SCRIPTS_DIR, _HANDLER_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import readonly_guard  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--vehicle-id", dest="vehicle_id", required=True,
                        help="The vehicle's vehicleId (vehicles-table key).")
    parser.add_argument("--vin", default=None,
                        help="Optional cross-check: refuse unless the vehicle row carries this VIN.")
    parser.add_argument("--model-manifest-name", dest="model_manifest_name", default=None,
                        help="Required only when the vehicle has no model manifest.")
    parser.add_argument("--allow-cloud-telemetry", dest="allow_cloud_telemetry", action="store_true",
                        help="Also admit a cloud-telemetry vehicle (the Connected Services portal "
                             "simulator, docs/cs-portal-simulator-path-b.md). Its dataSource is "
                             "left as it is.")
    parser.add_argument("--stage", default=os.environ.get("DEPLOYMENT_STAGE", "staging"))
    parser.add_argument("--region", default=os.environ.get("AWS_REGION", "us-west-2"))
    parser.add_argument("--profile", default=None, help="AWS profile (default: the environment's).")
    parser.add_argument("--apply", action="store_true", help="Write. Without it: dry run.")
    parser.add_argument("--account-id", dest="account_id", default=None,
                        help="Required with --apply; must match the caller's account (STS).")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.apply and not args.account_id:
        print("REFUSED: --apply needs --account-id", file=sys.stderr)
        return 2
    if not args.apply:
        # First, before any session or client exists: the dry run cannot write.
        readonly_guard.install_process_guard()

    import boto3  # noqa: PLC0415
    from vehicle_cert_provision import ProvisionError, provision_for_operator  # noqa: PLC0415

    session = boto3.Session(profile_name=args.profile, region_name=args.region)
    if args.apply:
        account = session.client("sts").get_caller_identity()["Account"]
        if account != args.account_id:
            print(f"REFUSED: credentials are for account {account}, not --account-id "
                  f"{args.account_id}", file=sys.stderr)
            return 2

    def run(dry_run: bool):
        return provision_for_operator(session, stage=args.stage, vehicle_id=args.vehicle_id,
                                      model_manifest_name=args.model_manifest_name,
                                      allow_cloud_telemetry=args.allow_cloud_telemetry,
                                      dry_run=dry_run, log=print)

    try:
        plan = run(dry_run=True)
    except ProvisionError as refusal:
        print(json.dumps({"status": refusal.status, **refusal.body()}))
        return 1
    except Exception as exc:  # noqa: BLE001 - e.g. AccessDenied, a wrong --stage's missing table
        print(json.dumps({"status": "error", "type": type(exc).__name__}))
        return 3
    if args.vin is not None and plan["vin"] != args.vin:
        print(f"REFUSED: vehicle {args.vehicle_id} has a different VIN than --vin", file=sys.stderr)
        return 2
    print(json.dumps({"plan": plan}))
    if not args.apply:
        print("Dry run: nothing was written. Pass --apply --account-id <ACCOUNT_ID> to provision.")
        return 0

    try:
        result = run(dry_run=False)
    except ProvisionError as refusal:
        print(json.dumps({"status": refusal.status, **refusal.body()}))
        return 1
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"status": "error", "type": type(exc).__name__}))
        return 3
    print(json.dumps({"provisioned": result}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
