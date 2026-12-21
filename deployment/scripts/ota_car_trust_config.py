#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Print the OTA trust-key part of a car's OTA config from the deployed ``cms-<stage>-ota`` stack (read-only).

The OTA API signs with two KMS keys (SDV OTA spec C1.2; issue
``2026-12-14-ota-one-key-manifests-and-authorizations``):

- the **release key** (stack output ``OtaSigningKeyArn``) signs bundle manifests and software headers. Its public key
  is the car's ``install.manifestTrustAnchorsSpkiDerBase64`` (and every bootloader's header trust anchor, D9);
- the **wave-authorization key** (stack output ``OtaAuthorizationKeyArn``) signs wave authorizations. Its public key
  is the car's ``authorizationPublicKeySpkiDerBase64``.

The car refuses a config where the authorization key equals a manifest trust anchor (SDV R8), and so does this
script. Output (JSON, to stdout), to merge into the car's OTA config::

    {"authorizationPublicKeySpkiDerBase64": "<base64 DER SPKI>",
     "install": {"manifestTrustAnchorsSpkiDerBase64": ["<base64 DER SPKI>"]}}

Each value is the raw ``kms:GetPublicKey`` ``PublicKey`` bytes (DER SubjectPublicKeyInfo), base64-encoded. Only
``cloudformation:DescribeStacks`` and ``kms:GetPublicKey`` are called; nothing is written.

Usage:
    python3 deployment/scripts/ota_car_trust_config.py --stage staging --region us-west-2
"""
from __future__ import annotations

import argparse
import base64
import json
import sys

RELEASE_OUTPUT = "OtaSigningKeyArn"
AUTHORIZATION_OUTPUT = "OtaAuthorizationKeyArn"
EXPECTED_KEY_SPEC = "ECC_NIST_P256"
EXPECTED_KEY_USAGE = "SIGN_VERIFY"
EXPECTED_ALGORITHM = "ECDSA_SHA_256"


class TrustConfigError(RuntimeError):
    """The stack or a key is not in the shape the car needs; nothing is printed."""


def stack_outputs(cloudformation, stack_name: str) -> dict[str, str]:
    stacks = cloudformation.describe_stacks(StackName=stack_name).get("Stacks") or []
    if len(stacks) != 1:
        raise TrustConfigError(f"stack {stack_name} not found")
    return {o["OutputKey"]: o["OutputValue"] for o in stacks[0].get("Outputs") or []}


def public_key_spki(kms, key_arn: str) -> bytes:
    """The key's DER SPKI, after checking it is a P-256 ECDSA SHA-256 signing key."""
    resp = kms.get_public_key(KeyId=key_arn)
    if resp.get("KeySpec") != EXPECTED_KEY_SPEC or resp.get("KeyUsage") != EXPECTED_KEY_USAGE:
        raise TrustConfigError(f"{key_arn}: expected {EXPECTED_KEY_SPEC}/{EXPECTED_KEY_USAGE}, got "
                               f"{resp.get('KeySpec')}/{resp.get('KeyUsage')}")
    if EXPECTED_ALGORITHM not in (resp.get("SigningAlgorithms") or []):
        raise TrustConfigError(f"{key_arn}: {EXPECTED_ALGORITHM} is not among its signing algorithms")
    spki = resp.get("PublicKey") or b""
    if not spki:
        raise TrustConfigError(f"{key_arn}: no public key returned")
    return bytes(spki)


def trust_config(cloudformation, kms, stack_name: str) -> dict:
    outs = stack_outputs(cloudformation, stack_name)
    missing = [k for k in (RELEASE_OUTPUT, AUTHORIZATION_OUTPUT) if not outs.get(k)]
    if missing:
        raise TrustConfigError(f"stack {stack_name} has no output {', '.join(missing)} (deploy the two-key OtaStack)")
    release_arn, authorization_arn = outs[RELEASE_OUTPUT], outs[AUTHORIZATION_OUTPUT]
    if release_arn == authorization_arn:
        raise TrustConfigError("the release key and the wave-authorization key are the same key (C1.2, R8)")
    release, authorization = public_key_spki(kms, release_arn), public_key_spki(kms, authorization_arn)
    if release == authorization:
        raise TrustConfigError("the release key's and the wave-authorization key's public keys are equal (R8)")
    return {"authorizationPublicKeySpkiDerBase64": base64.b64encode(authorization).decode("ascii"),
            "install": {"manifestTrustAnchorsSpkiDerBase64": [base64.b64encode(release).decode("ascii")]}}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    ap.add_argument("--stage", required=True, help="deployment stage, e.g. staging")
    ap.add_argument("--region", required=True, help="the OTA stack's Region, e.g. us-west-2")
    args = ap.parse_args(argv)
    import boto3  # noqa: PLC0415  (lazy: tests pass fakes)
    try:
        doc = trust_config(boto3.client("cloudformation", region_name=args.region),
                           boto3.client("kms", region_name=args.region), f"cms-{args.stage}-ota")
    except TrustConfigError as e:
        print(f"ota_car_trust_config: {e}", file=sys.stderr)
        return 2
    print(json.dumps(doc, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
