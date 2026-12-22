#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Print the app client the Connected Services portal signs in with, whether it allows password sign-in, and its provider.

Used by ``make deploy-connected-services`` (spec ``.kiro/specs/2026-12-14-cs-portal-federate-client/``). The client id
comes from the UI stack export ``cms-<stage>-ui-cs-portal-client-id``, the same export OtaStack's
``OTA_USER_CLIENT_ID`` imports, so the portal and the OTA user-route binding cannot drift apart. Override with env
``CS_PORTAL_COGNITO_CLIENT_ID`` (or the same line in ``config/<stage>.env``, which the make target sources): the one
override every pinned backend also reads (``stacks/cs_portal_sign_in.py``; runbook ``docs/DEPLOYMENT.md``
§ Connected Services portal).

Password sign-in is read from the client itself (``ALLOW_USER_PASSWORD_AUTH``, or the legacy ``USER_PASSWORD_AUTH``,
in ``ExplicitAuthFlows``), so the portal shows the email/password form only when Cognito would accept it.

The identity provider the portal names in its Hosted UI redirect (``identity_provider``) is read from the client too:
``CS_PORTAL_IDENTITY_PROVIDER`` when the client permits it (refused otherwise), else the client's only provider other
than ``COGNITO``, else ``-`` (none: the Hosted UI offers every provider the client permits). A client that permits
no password sign-in and no provider at all is refused, because nobody could sign in.

Refuses when the live OTA API (``cms-<stage>-ota-api``) accepts a different client (``OTA_USER_CLIENT_ID``): the
portal's Software screens would then get 403 ``WRONG_CLIENT`` (p255 review c1 S4). Deploy ``cms-<stage>-ota`` first
(with the same ``CS_PORTAL_COGNITO_CLIENT_ID`` when overriding), or set ``CS_PORTAL_ALLOW_OTA_MISMATCH=1`` to deploy
anyway. A stage without the OTA API skips the check.

Output (stdout): ``<client_id> <true|false> <provider|->``. Exits 1 with a message on stderr when the export is
missing, the client is not in the pool, or the provider check fails.

    .venv/bin/python scripts/resolve_cs_portal_client.py --stage staging --pool-id us-west-2_xxx --region us-west-2
"""
from __future__ import annotations

import argparse
import os
import re
import sys

_CLIENT_ID_RE = re.compile(r"^[a-z0-9]{1,128}$")


def export_name(stage: str) -> str:
    return f"cms-{stage}-ui-cs-portal-client-id"


def find_export(cfn, name: str) -> str | None:
    for page in cfn.get_paginator("list_exports").paginate():
        for exp in page.get("Exports", []):
            if exp.get("Name") == name:
                return exp.get("Value")
    return None


_PASSWORD_FLOWS = ("ALLOW_USER_PASSWORD_AUTH", "USER_PASSWORD_AUTH")
_PROVIDER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")


def sign_in_provider(client: dict, configured: str = "") -> str:
    """The provider the portal redirects to: *configured* if the client permits it, else the client's only non-COGNITO
    provider, else ``""``. Raises ``SystemExit`` when *configured* is malformed or not permitted by the client."""
    providers = [p for p in (client.get("SupportedIdentityProviders") or []) if p != "COGNITO"]
    configured = (configured or "").strip()
    if configured:
        if not _PROVIDER_RE.match(configured):
            raise SystemExit(f"CS_PORTAL_IDENTITY_PROVIDER {configured!r} is not a provider name")
        if configured not in providers:
            raise SystemExit(
                f"client {client.get('ClientId')} does not permit provider {configured!r} (it permits "
                f"{providers or 'none'}): set CS_PORTAL_IDENTITY_PROVIDER to one of those, or deploy cms-<stage>-ui "
                "with it first")
        return configured
    if len(providers) == 1 and _PROVIDER_RE.match(providers[0]):
        return providers[0]
    return ""


def ota_user_client_id(lam, stage: str) -> str | None:
    """``OTA_USER_CLIENT_ID`` of the live OTA API function (``""`` when unset), or ``None`` when the stage has no OTA
    API."""
    try:
        cfg = lam.get_function_configuration(FunctionName=f"cms-{stage}-ota-api")
    except Exception as e:  # noqa: BLE001 - only "not found" means "no OTA API"
        code = getattr(e, "response", {}).get("Error", {}).get("Code", "")
        if code == "ResourceNotFoundException":
            return None
        raise SystemExit(f"reading cms-{stage}-ota-api for the OTA client check: {type(e).__name__} {code}".rstrip())
    # An OTA API with an empty value refuses every token; "" then fails the mismatch check below (security p295 c1 S3).
    return (cfg.get("Environment", {}).get("Variables", {}).get("OTA_USER_CLIENT_ID") or "").strip()


def resolve(*, stage: str, pool_id: str, cfn, idp, lam=None, override: str = "",
            allow_ota_mismatch: bool = False) -> tuple[str, bool]:
    """``(client_id, password_sign_in)``; see :func:`resolve_sign_in` for the provider as well."""
    client_id, password, _ = resolve_sign_in(stage=stage, pool_id=pool_id, cfn=cfn, idp=idp, lam=lam,
                                             override=override, allow_ota_mismatch=allow_ota_mismatch,
                                             require_a_way_in=False)
    return client_id, password


def resolve_sign_in(*, stage: str, pool_id: str, cfn, idp, lam=None, override: str = "",
                    allow_ota_mismatch: bool = False, identity_provider: str = "",
                    require_a_way_in: bool = True) -> tuple[str, bool, str]:
    """``(client_id, password_sign_in, provider)``; *provider* is ``""`` when the portal names none."""
    client_id = (override or "").strip()
    if not client_id:
        client_id = (find_export(cfn, export_name(stage)) or "").strip()
        if not client_id:
            raise SystemExit(
                f"export {export_name(stage)} not found: deploy cms-{stage}-ui first, or set "
                "CS_PORTAL_COGNITO_CLIENT_ID to the client the portal should use")
    if not _CLIENT_ID_RE.match(client_id):
        raise SystemExit(f"client id {client_id!r} is not a Cognito app client id")
    client = idp.describe_user_pool_client(UserPoolId=pool_id, ClientId=client_id)["UserPoolClient"]
    flows = client.get("ExplicitAuthFlows") or []
    if lam is not None and not allow_ota_mismatch:
        ota = ota_user_client_id(lam, stage)
        if ota is not None and ota != client_id:
            raise SystemExit(
                f"cms-{stage}-ota-api accepts client {ota}, not {client_id}: the portal's Software screens would get "
                f"403 WRONG_CLIENT. Deploy cms-{stage}-ota first (with CS_PORTAL_COGNITO_CLIENT_ID={client_id} when "
                f"overriding), or set "
                "CS_PORTAL_ALLOW_OTA_MISMATCH=1")
    password = any(f in flows for f in _PASSWORD_FLOWS)
    provider = sign_in_provider(client, identity_provider)
    # With no provider named, the Hosted UI offers every provider the client permits (COGNITO is its own form), so
    # only a client with no provider at all and no password flow leaves nobody a way in.
    if require_a_way_in and not password and not (client.get("SupportedIdentityProviders") or []):
        raise SystemExit(f"client {client_id} permits neither password sign-in nor any identity provider: nobody "
                         "could sign in to the portal")
    return client_id, password, provider


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--stage", required=True)
    ap.add_argument("--pool-id", required=True)
    ap.add_argument("--region", required=True)
    ap.add_argument("--profile", default=None)
    args = ap.parse_args(argv)

    import boto3

    session = boto3.Session(profile_name=args.profile or None, region_name=args.region)
    try:
        client_id, password, provider = resolve_sign_in(
            stage=args.stage, pool_id=args.pool_id,
            cfn=session.client("cloudformation"), idp=session.client("cognito-idp"), lam=session.client("lambda"),
            override=os.environ.get("CS_PORTAL_COGNITO_CLIENT_ID", ""),
            allow_ota_mismatch=os.environ.get("CS_PORTAL_ALLOW_OTA_MISMATCH", "") == "1",
            identity_provider=os.environ.get("CS_PORTAL_IDENTITY_PROVIDER", ""))
    except SystemExit as e:
        print(f"resolve_cs_portal_client: {e}", file=sys.stderr)
        return 1
    except Exception as e:  # noqa: BLE001 - one line, no request echo
        code = getattr(e, "response", {}).get("Error", {}).get("Code", "")
        print(f"resolve_cs_portal_client: {type(e).__name__} {code}".rstrip(), file=sys.stderr)
        return 1
    print(f"{client_id} {'true' if password else 'false'} {provider or '-'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
