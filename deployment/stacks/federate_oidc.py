"""Amazon Federate OIDC settings for the CMS user pool, read from the deploy environment.

The client secret never passes through synth. ``ui_stack.py`` puts a CloudFormation dynamic
reference into ``AmazonFederateIdP`` ``ProviderDetails.client_secret``:

    {{resolve:secretsmanager:<FEDERATE_OIDC_SECRET_ID>:SecretString:client_secret::<version-id>}}

CloudFormation resolves it at deploy time, so the template (``GetTemplate``, the CDK assets
bucket, ``cdk.out``) carries the reference only. Before this module the template held the
secret as a literal: issues/2026-12-08-federate-secret-in-ui-template/.

Why the version id: CloudFormation re-reads a referenced secret only when the template
property changes. An unversioned reference would make the deploy after a rotation a no-op for
the IdP and leave Cognito on the old secret. The deploy recipes (``make phase1``,
``scripts/load-federate-creds.sh``) pass the AWSCURRENT version id as
``FEDERATE_OIDC_SECRET_VERSION_ID``, so a rotation changes the template and the next deploy
pushes the new secret to Cognito.

Environment contract:

* ``FEDERATE_CLIENT_ID`` (not secret) and ``FEDERATE_OIDC_SECRET_ID`` both set: Federate is
  managed by this stack. Either missing: it is not (``None``), and the provisioning guard
  decides whether that is allowed.
* ``FEDERATE_OIDC_SECRET_VERSION_ID``: optional; pins the reference. Unset gives an
  unversioned reference and a warning.
* ``FEDERATE_ISSUER``: optional, default the Federate integ issuer.
* ``FEDERATE_CLIENT_SECRET``: never read into the template. Set without
  ``FEDERATE_OIDC_SECRET_ID`` it is a configuration error (the operator expects the literal
  path that no longer exists); set alongside it, it is ignored with a warning.
"""
from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from typing import Mapping, Optional

from aws_cdk import SecretValue

DEFAULT_ISSUER = "https://idp-integ.federate.amazon.com"
SECRET_JSON_FIELD = "client_secret"

# A Secrets Manager secret name (letters, digits, /_+=.@-) or a full secret ARN. Anything
# else (spaces, braces, extra colons) would corrupt the {{resolve:...}} string.
_SECRET_ID_RE = re.compile(
    r"^(?:[A-Za-z0-9/_+=.@-]{1,512}"
    r"|arn:aws[a-z-]*:secretsmanager:[a-z0-9-]+:\d{12}:secret:[A-Za-z0-9/_+=.@-]+)$"
)
# Secrets Manager version ids are 32-64 characters (UUIDs in practice).
_VERSION_ID_RE = re.compile(r"^[A-Za-z0-9-]{32,64}$")


@dataclass(frozen=True)
class FederateOidcSettings:
    client_id: str
    issuer: str
    secret_id: str
    secret_version_id: Optional[str]


def federate_oidc_settings(env: Mapping[str, str]) -> Optional[FederateOidcSettings]:
    """Return the Federate settings from ``env``, or ``None`` when Federate is not configured.

    Raises ``ValueError`` on a literal ``FEDERATE_CLIENT_SECRET`` without a secret id, and on a
    malformed secret id or version id.
    """
    literal = (env.get("FEDERATE_CLIENT_SECRET") or "").strip()
    client_id = (env.get("FEDERATE_CLIENT_ID") or "").strip()
    secret_id = (env.get("FEDERATE_OIDC_SECRET_ID") or "").strip()
    version_id = (env.get("FEDERATE_OIDC_SECRET_VERSION_ID") or "").strip() or None
    issuer = (env.get("FEDERATE_ISSUER") or "").strip() or DEFAULT_ISSUER

    if literal and not secret_id:
        raise ValueError(
            "FEDERATE_CLIENT_SECRET is set but FEDERATE_OIDC_SECRET_ID is not. The stack no "
            "longer writes the Federate client secret into the template, where anyone with "
            "cloudformation:GetTemplate could read it "
            "(issues/2026-12-08-federate-secret-in-ui-template/). Store "
            '{"client_id", "client_secret", "oidc_issuer"} in a Secrets Manager secret, set '
            "FEDERATE_OIDC_SECRET_ID to its name and FEDERATE_CLIENT_ID to the client id, and "
            "unset FEDERATE_CLIENT_SECRET."
        )
    if literal:
        print(
            "WARNING: FEDERATE_CLIENT_SECRET is ignored; the template references "
            f"Secrets Manager secret {secret_id!r} instead.",
            file=sys.stderr,
        )
    if not (client_id and secret_id):
        return None
    if not _SECRET_ID_RE.match(secret_id):
        raise ValueError(
            f"FEDERATE_OIDC_SECRET_ID={secret_id!r} is not a Secrets Manager secret name or ARN."
        )
    if version_id is not None and not _VERSION_ID_RE.match(version_id):
        raise ValueError(
            f"FEDERATE_OIDC_SECRET_VERSION_ID={version_id!r} is not a Secrets Manager version id."
        )
    if version_id is None:
        print(
            f"WARNING: Federate client secret reference to {secret_id!r} is not pinned to a "
            "version (FEDERATE_OIDC_SECRET_VERSION_ID unset). CloudFormation re-reads it only "
            "when the reference changes, so deploy through `make phase1`, which pins it.",
            file=sys.stderr,
        )
    return FederateOidcSettings(
        client_id=client_id, issuer=issuer, secret_id=secret_id, secret_version_id=version_id
    )


def client_secret_reference(settings: FederateOidcSettings) -> str:
    """The ``{{resolve:secretsmanager:...}}`` string for ``ProviderDetails.client_secret``."""
    return SecretValue.secrets_manager(
        settings.secret_id,
        json_field=SECRET_JSON_FIELD,
        version_id=settings.secret_version_id,
    ).unsafe_unwrap()
