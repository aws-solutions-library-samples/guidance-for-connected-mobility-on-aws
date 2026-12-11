"""Resolve the real IAM principal running an operator script.

WHY THIS MODULE EXISTS
----------------------
``force_event.py`` and ``reinject_demo_dtcs.py`` invoke the simulation Lambda
directly rather than going through API Gateway, so there is no Cognito authorizer
to populate ``requestContext.authorizer.claims``. Both scripts synthesise that
block to self-authorize, and both used a hardcoded placeholder email
(``operator@force_event.py``). The simulation Lambda records whatever it finds
there as ``issuedBy``, so every fault injected by a script was attributed to a
string naming the *script* and not the *human*.

CloudTrail retains the real actor, but the application's own audit tables did not,
which means answering "who injected this fault?" required correlating two systems
instead of reading the row. Found by the Groups 5-7 security review, Warning 2
(spec ``2026-09-29-dtc-clear-and-injection-truth-model``).

This does not make the forged claim legitimate — it still self-asserts
``platform-admin``, which is only acceptable because invoking the Lambda already
requires IAM permission to do so, and IAM is the real authorization boundary here.
What it fixes is **attribution**: the audit row now names the principal AWS
actually authenticated.
"""
from __future__ import annotations

import functools
import os

import boto3


_FALLBACK = "unknown-principal"


@functools.lru_cache(maxsize=1)
def real_caller_identity() -> str:
    """Return a short identifier for the IAM principal running this script.

    Resolution order:
      1. ``CMS_SCRIPT_OPERATOR`` env var, if set — lets an operator record a
         human-meaningful identity (e.g. their Amazon alias) explicitly.
      2. ``sts:GetCallerIdentity``'s ARN tail — the role-session or user name.
      3. ``'unknown-principal'`` if STS is unreachable.

    Never raises: an attribution helper must not be able to fail an injection.
    Cached because it is called once per vehicle in a loop.
    """
    explicit = (os.environ.get("CMS_SCRIPT_OPERATOR") or "").strip()
    if explicit:
        return explicit[:128]

    try:
        arn = boto3.client("sts").get_caller_identity().get("Arn", "")
    except Exception:
        return _FALLBACK

    if not arn:
        return _FALLBACK

    # arn:aws:sts::123:assumed-role/RoleName/SessionName  -> SessionName
    # arn:aws:iam::123:user/opalias                      -> opalias
    tail = arn.rstrip("/").split("/")[-1]
    return (tail or _FALLBACK)[:128]


def script_claims(script_name: str, groups: str = "platform-admin") -> dict:
    """Build the synthesised authorizer claims for a direct Lambda invoke.

    ``email`` carries the REAL principal alongside the script name, so the
    ``issuedBy`` value the simulation Lambda records identifies the human and the
    tool, not the tool alone.
    """
    return {
        "cognito:groups": groups,
        "custom:fleetIds": "",
        "email": f"{real_caller_identity()}+{script_name}@script.cms.internal",
        "sub": f"script-{script_name}-{real_caller_identity()}",
    }
