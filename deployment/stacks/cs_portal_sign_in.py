# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Deploy settings for how the Connected Services portal signs in (issue 2026-12-15-cs-portal-signin-runbook-override).

Two settings, each resolved once in ``app.py`` from CDK context, then the environment, then
``deployment/config/<stage>.env`` (the first non-empty value wins and is validated; a bad value fails synth, it never
falls through to the next source):

``CS_PORTAL_COGNITO_CLIENT_ID`` (context ``csPortalClientId``)
    The app client every backend that pins the portal's tokens accepts: main_api, Fleet Intelligence and the Command
    Center (UIStack), data processing, simulation, subscriptions and OTA. Unset (the normal case): each backend reads
    the portal's client (UIStack's construct, or the export ``cms-<stage>-ui-cs-portal-client-id``) and the templates
    are what they were before this setting existed. Set: each backend gets this literal id and no stack imports the
    export, which is what lets the export change (turning the portal client on, or removing it) and what a rollback to
    the shared client needs. ``make deploy-connected-services`` reads the same variable for the portal itself.

``CS_PORTAL_IDENTITY_PROVIDER`` (context ``csPortalIdentityProvider``)
    The Cognito identity provider the portal's provider-only app client permits. Default
    ``DEFAULT_IDENTITY_PROVIDER``, the provider UIStack creates itself; a deployment whose own provider has another
    name sets it here (and lists it in ``CLIENT_EXTRA_IDPS`` so the pool client permits it too).

The retired context ``otaUserClientId`` (OTA only) fails synth with a pointer to ``csPortalClientId``: on its own it
rolled back OTA and left every other pinned backend on the portal client.
"""
from __future__ import annotations

import re
from typing import Callable, Mapping

CLIENT_CONTEXT_KEY = "csPortalClientId"
CLIENT_ENV_KEY = "CS_PORTAL_COGNITO_CLIENT_ID"
LEGACY_OTA_CONTEXT_KEY = "otaUserClientId"
# An override taken from the shell environment alone (not the stage file, not context) needs this set to 1: a stale
# `export` left from a rollback session would otherwise drop the pin on every later deploy (security p355 c1 S1).
ENV_ACK_KEY = "CS_PORTAL_OVERRIDE_FROM_ENV"

IDP_CONTEXT_KEY = "csPortalIdentityProvider"
IDP_ENV_KEY = "CS_PORTAL_IDENTITY_PROVIDER"
DEFAULT_IDENTITY_PROVIDER = "AmazonFederate"

_CLIENT_ID_RE = re.compile(r"[a-z0-9]{1,128}")
# Cognito ProviderName is 1-32 characters. Narrower here: letters, digits, '.', '_' and '-', starting with a letter
# or digit, so the name is safe on a shell command line and in a URL parameter.
_PROVIDER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,31}")
_RESERVED_PROVIDERS = {"cognito", "cognito-only"}


def parse_client_id(value) -> str | None:
    """``None`` for unset or blank, else a Cognito app client id; anything else raises ``ValueError``."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if not _CLIENT_ID_RE.fullmatch(text):
        raise ValueError(f"{CLIENT_ENV_KEY} / {CLIENT_CONTEXT_KEY} must be a Cognito app client id (got {text!r})")
    return text


def parse_identity_provider(value) -> str | None:
    """``None`` for unset or blank, else a provider name; ``COGNITO``, ``cognito-only`` or a malformed name raise."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if not _PROVIDER_RE.fullmatch(text) or text.lower() in _RESERVED_PROVIDERS:
        raise ValueError(f"{IDP_ENV_KEY} / {IDP_CONTEXT_KEY} must name a federated identity provider (got {text!r})")
    return text


def _first(sources, parse: Callable):
    for source, value in sources:
        if value is not None and str(value).strip() != "":
            return parse(value), source
    return None, None


def resolve_client_override(*, context_get: Callable[[str], object], environ: Mapping[str, str],
                            stage_file_value: str | None) -> tuple[str | None, str | None]:
    """``(client_id, source)`` from context, env, then the stage file; ``(None, None)`` when unset everywhere.

    A value from the environment that the stage file doesn't also carry (make targets source the file with
    ``set -a``, so the file's value reaches the environment too) is refused unless ``CS_PORTAL_OVERRIDE_FROM_ENV=1``."""
    if context_get(LEGACY_OTA_CONTEXT_KEY) not in (None, ""):
        raise ValueError(
            f"context {LEGACY_OTA_CONTEXT_KEY} was retired: use -c {CLIENT_CONTEXT_KEY}=<id> or {CLIENT_ENV_KEY} "
            f"(config/<stage>.env), which every backend that pins the CS portal client reads, not only OTA")
    value, source = _first(((f"context {CLIENT_CONTEXT_KEY}", context_get(CLIENT_CONTEXT_KEY)),
                            (f"env {CLIENT_ENV_KEY}", environ.get(CLIENT_ENV_KEY)),
                            (f"config/<stage>.env {CLIENT_ENV_KEY}", stage_file_value)), parse_client_id)
    if source == f"env {CLIENT_ENV_KEY}":
        if parse_client_id(stage_file_value) == value:
            source = f"config/<stage>.env {CLIENT_ENV_KEY}"
        elif environ.get(ENV_ACK_KEY) != "1":
            raise ValueError(
                f"{CLIENT_ENV_KEY}={value} is set in the environment but not in config/<stage>.env: every backend "
                f"that pins the CS portal client would accept that client. Put it in the stage file (the runbook's "
                f"way), pass -c {CLIENT_CONTEXT_KEY}=<id>, or set {ENV_ACK_KEY}=1 for this run; or unset it")
    return value, source


def resolve_identity_provider(*, context_get: Callable[[str], object], environ: Mapping[str, str],
                              stage_file_value: str | None) -> str | None:
    """The portal client's provider name from context, env, then the stage file; ``None`` when unset everywhere
    (UIStack then uses ``DEFAULT_IDENTITY_PROVIDER``, and only an explicit name can fail synth)."""
    name, _ = _first(((IDP_CONTEXT_KEY, context_get(IDP_CONTEXT_KEY)),
                      (IDP_ENV_KEY, environ.get(IDP_ENV_KEY)),
                      (IDP_ENV_KEY, stage_file_value)), parse_identity_provider)
    return name
