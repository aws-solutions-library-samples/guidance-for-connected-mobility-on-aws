# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Deploy settings for the CMS web UI's provider sign-in button (prompt 366; the CS portal's are
``stacks/cs_portal_sign_in.py``).

``CMS_UI_SIGN_IN_LABEL``
    The text of the button that sends the user to the Cognito Hosted UI. Default ``DEFAULT_SIGN_IN_LABEL``, which
    names no provider.

``CMS_UI_IDENTITY_PROVIDER``
    The Cognito identity provider the button asks the Hosted UI for (its ``identity_provider`` parameter). It must be
    one the UI app client permits (``provider_permitted``): UIStack fails synth and the regenerate refuses otherwise.
    Unset: the parameter is left out and the Hosted UI shows its own choice of sign-in.

Each resolves from the environment, then ``deployment/config/<stage>.env``; the first non-empty value wins and is
validated, and a bad value fails (it never falls through). There is no CDK context key on purpose: two writers put the
values in ``runtimeConfig.json``, ``UIStack`` (``make phase1``) and ``scripts/build_runtime_config.py``
(``make regenerate-runtime-config``, which phase1 runs right after its deploy), and a context value only the first one
saw would be overwritten by the second (review p366 c1 W2). The regenerate loads this file by path, so it stays
stdlib-only and Python 3.9-safe.
"""
from __future__ import annotations

import re
from typing import Callable, Mapping, Optional, Tuple

LABEL_ENV_KEY = "CMS_UI_SIGN_IN_LABEL"
IDP_ENV_KEY = "CMS_UI_IDENTITY_PROVIDER"
# The provider settings the UI app client's provider list comes from (ui_stack.py): CLIENT_EXTRA_IDPS names providers
# already on the pool; FEDERATE_OIDC_SECRET_ID (with FEDERATE_CLIENT_ID) makes the stack create FEDERATE_PROVIDER.
EXTRA_IDPS_ENV_KEY = "CLIENT_EXTRA_IDPS"
FEDERATE_SECRET_ENV_KEY = "FEDERATE_OIDC_SECRET_ID"
FEDERATE_PROVIDER = "AmazonFederate"
ENV_KEYS = (LABEL_ENV_KEY, IDP_ENV_KEY)
PROVIDER_ENV_KEYS = (EXTRA_IDPS_ENV_KEY, FEDERATE_SECRET_ENV_KEY)

DEFAULT_SIGN_IN_LABEL = "Sign in with single sign-on"

# Same character sets as the CS portal's settings: the label is shown as text, the provider goes in a URL parameter.
# The frontend checks both again (src/auth/signInSettings.ts) and falls back if either doesn't match.
_LABEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ()'.,&/:_-]{0,63}")
_PROVIDER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,31}")
_RESERVED_PROVIDERS = {"cognito", "cognito-only"}


def _text(value) -> Optional[str]:
    """Blank-stripped text, ``None`` when blank. One matching pair of surrounding quotes is dropped first: the stage
    files quote the label (``CMS_UI_SIGN_IN_LABEL="..."``), and several synth tests load them into the environment
    with a plain ``split("=", 1)`` that keeps the quotes (review p366 c2 W1)."""
    if value is None:
        return None
    text = str(value).strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        text = text[1:-1].strip()
    return text or None


def parse_label(value) -> Optional[str]:
    """``None`` for unset or blank, else the label; a label outside 1-64 of ``A-Za-z0-9 ()'.,&/:_-`` raises."""
    text = _text(value)
    if text is None:
        return None
    if not _LABEL_RE.fullmatch(text):
        raise ValueError(f"{LABEL_ENV_KEY} must be 1-64 letters, digits, spaces or ()'.,&/:_- "
                         f"(got {text!r})")
    return text


def parse_identity_provider(value) -> Optional[str]:
    """``None`` for unset or blank, else a provider name; ``COGNITO``, ``cognito-only`` or a malformed name raise."""
    text = _text(value)
    if text is None:
        return None
    if not _PROVIDER_RE.fullmatch(text) or text.lower() in _RESERVED_PROVIDERS:
        raise ValueError(f"{IDP_ENV_KEY} must name a federated identity provider (got {text!r})")
    return text


def _first(values, parse: Callable):
    for value in values:
        if _text(value) is not None:
            return parse(value)
    return None


def resolve(*, environ: Mapping[str, str], stage_file: Mapping[str, str]) -> Tuple[str, Optional[str]]:
    """``(label, provider)``: the label falls back to ``DEFAULT_SIGN_IN_LABEL``, the provider to ``None``."""
    label = _first((environ.get(LABEL_ENV_KEY), stage_file.get(LABEL_ENV_KEY)), parse_label)
    provider = _first((environ.get(IDP_ENV_KEY), stage_file.get(IDP_ENV_KEY)), parse_identity_provider)
    return label or DEFAULT_SIGN_IN_LABEL, provider


def provider_permitted(provider: str, *, extra_idps: str, federate_created: bool) -> bool:
    """Does the UI app client permit *provider*? The same rule as ui_stack.py's client provider list: the provider the
    stack creates when its Federate settings are set, or one named in ``CLIENT_EXTRA_IDPS`` (not with the
    ``cognito-only`` sentinel)."""
    names = [p.strip() for p in (extra_idps or "").split(",") if p.strip()]
    if [n.lower() for n in names] == ["cognito-only"]:
        names = []
    return (provider == FEDERATE_PROVIDER and federate_created) or provider in names


def read_stage_file(path: str) -> dict:
    """The sign-in and provider settings (``ENV_KEYS``, ``PROVIDER_ENV_KEYS``) from a stage env file (plain ``KEY=value`` lines, quotes stripped); ``{}`` when the
    file is missing. The same parsing as ``aspects.provisioning_guards._stage_env_values``."""
    out: dict = {}
    try:
        fh = open(path, encoding="utf-8")
    except FileNotFoundError:
        return out
    with fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            if key.startswith("export "):
                key = key[len("export "):].strip()
            if key in ENV_KEYS + PROVIDER_ENV_KEYS:
                out[key] = value.strip().strip('"').strip("'")
    return out
