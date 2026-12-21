#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Build the web UI's runtimeConfig.json: the one place its keys are defined.

Two callers share this module, so neither keeps its own list of keys:

- ``make regenerate-runtime-config`` resolves every input in its recipe's shell and runs
  this file as a script, with each input in the environment under the names in
  ``INPUTS``. The script prints the document, which the recipe uploads.
- ``verify_served_runtime_config.py`` calls ``expected_shape()`` to learn which keys the
  generator writes for a stage, then checks the served file has them
  (issues/2026-10-22-served-runtime-config-guard/).

The values arrive through the environment, never spliced into Python source, so a value
can't run as code (FG5 security review cycle 1, W1, for the DMS inputs).

Runs under the recipe's ``python3``, which may be macOS's 3.9: stdlib only, no 3.10+
syntax.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys


def _load_sign_in_settings():
    """``stacks/cms_ui_sign_in.py`` by path (``stacks/__init__`` isn't imported, so no CDK is needed)."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "stacks", "cms_ui_sign_in.py")
    spec = importlib.util.spec_from_file_location("_cms_ui_sign_in", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


cms_ui_sign_in = _load_sign_in_settings()

# Every input the generator reads, by the environment name the recipe passes it under.
INPUTS = (
    "REGION",          # AWS_REGION
    "UI_POOL",         # cms-<stage>-ui UserPoolId
    "UI_CLIENT",       # cms-<stage>-ui UserPoolClientId
    "UI_IDPOOL",       # cms-<stage>-ui IdentityPoolId
    "UI_API",          # cms-<stage>-ui APIEndpoint
    "UI_WS",           # cms-<stage>-ui WebSocketEndpoint
    "UI_MAP",          # the region's Here map, else cms-<stage>-ui LocationServicesMapName
    "UI_PLACE",        # cms-<stage>-ui LocationServicesPlaceIndexName
    "UI_ROUTE",        # cms-<stage>-ui RouteCalculatorName
    "DP_API",          # cms-<stage>-data-processing APIEndpoint
    "SIM_API",         # cms-<stage>-simulation SimulationApiUrl
    "CMD_API",         # cms-<stage>-commands CommandsApiUrl
    "VSA_API",         # vsa-<stage>-api RestApiUrl
    "COG_DOMAIN",      # COGNITO_DOMAIN (environment, else config/<stage>.env)
    "DMS_API",         # DMS_API_ENDPOINT (environment, else config/<stage>.env)
    "DMS_UI_ORIGIN",   # DMS_UI_CALLBACK_ORIGIN (environment, else config/<stage>.env)
    "RESOLVED_AT",     # generation time, UTC
    "UNRESOLVED",      # space-separated keys whose stack exists but gave no output
)

# Inputs a stage may legitimately leave unset, and what makes each one set. Every other
# input is unconditional: the generator always fills it. The recipe resolves these the
# same way: a stack input counts when the stack exists (its `stack_exists` check), a
# setting when the environment or the stage's config file gives it a value.
OPTIONAL_INPUTS = {
    "DP_API": ("stack", "cms-{stage}-data-processing"),
    "SIM_API": ("stack", "cms-{stage}-simulation"),
    "CMD_API": ("stack", "cms-{stage}-commands"),
    "VSA_API": ("stack", "vsa-{stage}-api"),
    "DMS_API": ("setting", "DMS_API_ENDPOINT"),
    "DMS_UI_ORIGIN": ("setting", "DMS_UI_CALLBACK_ORIGIN"),
    # Resolved as the generator resolves it (quotes stripped, last line wins, `export ` allowed), not by the
    # recipe's `sed` (review p366 c1 W4).
    "UI_IDP": ("sign_in", "CMS_UI_IDENTITY_PROVIDER"),
}

# Inputs main() resolves itself (resolve_sign_in: environment, else the recipe's STAGE_FILE, else the default) and
# adds to the recipe's: SIGN_IN_LABEL (CMS_UI_SIGN_IN_LABEL) and UI_IDP (CMS_UI_IDENTITY_PROVIDER, "" when unset).
# build() falls back to the same defaults when they are missing.
RESOLVED_INPUTS = ("SIGN_IN_LABEL", "UI_IDP")


def build(inputs):
    """Return the runtimeConfig document for ``inputs`` (a mapping of every name in INPUTS).

    The key order is the order the recipe wrote before this module existed, so the
    uploaded bytes are unchanged.
    """
    region = inputs["REGION"]
    ui_map = inputs["UI_MAP"]
    return {
        "awsRegion": region,
        "mapAuth": {
            "identityPoolClient": f"cognito-idp.{region}.amazonaws.com/{inputs['UI_POOL']}",
            "mapName": ui_map,
            "identityPoolId": inputs["UI_IDPOOL"],
        },
        "locationServices": {
            "mapName": ui_map,
            "placeIndexName": inputs["UI_PLACE"],
            "routeCalculatorName": inputs["UI_ROUTE"],
            "region": region,
            "enabled": True,
        },
        "isDemoMode": "false",
        "apiEndpoint": inputs["UI_API"],
        "wsEndpoint": inputs["UI_WS"],
        "userPreferencesApiEndpoint": inputs["UI_API"],
        "awsCredentials": {
            "region": region,
            "identityPoolId": inputs["UI_IDPOOL"],
            "userPoolId": inputs["UI_POOL"],
            "userPoolWebClientId": inputs["UI_CLIENT"],
        },
        "dataProcessingApiEndpoint": inputs["DP_API"],
        "simulationApiEndpoint": inputs["SIM_API"],
        "commandsApiEndpoint": inputs["CMD_API"],
        "vsaApiEndpoint": inputs["VSA_API"],
        "cognitoDomain": inputs["COG_DOMAIN"],
        # Omitted when unset rather than written as "": the frontend tells absent
        # ("not configured") from present (issues/2026-10-02-regenerate-runtime-config-
        # drops-dms-api-endpoint/, issues/2026-09-25-diagnostics-view-ro-link-404/).
        **({"dmsApiEndpoint": inputs["DMS_API"]} if inputs["DMS_API"] else {}),
        **({"dmsUiOrigin": inputs["DMS_UI_ORIGIN"]} if inputs["DMS_UI_ORIGIN"] else {}),
        # The provider sign-in button (stacks/cms_ui_sign_in.py); UIStack writes the same two keys.
        "signInLabel": inputs.get("SIGN_IN_LABEL") or cms_ui_sign_in.DEFAULT_SIGN_IN_LABEL,
        **({"identityProvider": inputs["UI_IDP"]} if inputs.get("UI_IDP") else {}),
        "_resolved_at": inputs["RESOLVED_AT"],
        "_unresolved_endpoints": inputs["UNRESOLVED"].split(),
    }


def expected_shape(set_optional):
    """The document the generator writes for a stage, with placeholder values.

    ``set_optional`` names the OPTIONAL_INPUTS that are set for the stage. Every
    unconditional input, and each set optional one, gets a non-empty placeholder; an
    unset optional input gets "", exactly as the recipe passes it; UNRESOLVED gets ""
    (a complete document lists nothing as unresolved). A leaf that is a non-empty
    string here must be a non-empty string in the served file.
    """
    unknown = set(set_optional) - set(OPTIONAL_INPUTS)
    if unknown:
        raise ValueError(f"not optional inputs: {sorted(unknown)}")
    inputs = {}
    for name in INPUTS + RESOLVED_INPUTS:
        if name == "UNRESOLVED":
            inputs[name] = ""
        elif name in OPTIONAL_INPUTS and name not in set_optional:
            inputs[name] = ""
        else:
            inputs[name] = f"<{name}>"
    return build(inputs)


def resolve_sign_in(environ, stage_file_path, check_provider=False):
    """``{"SIGN_IN_LABEL": ..., "UI_IDP": ...}`` from the environment, else the stage file; a bad value raises.

    With ``check_provider`` (the generator), a provider must also be one the UI app client permits by the stage's own
    settings (``CLIENT_EXTRA_IDPS``, ``FEDERATE_OIDC_SECRET_ID``; environment, else the stage file), the rule UIStack
    enforces at synth (review p366 c1 W3). It reads settings, not the live pool."""
    stage_file = cms_ui_sign_in.read_stage_file(stage_file_path)
    label, provider = cms_ui_sign_in.resolve(environ=environ, stage_file=stage_file)
    if provider and check_provider:
        def setting(key):
            return (environ.get(key) or "").strip() or stage_file.get(key, "").strip()
        if not cms_ui_sign_in.provider_permitted(
                provider, extra_idps=setting(cms_ui_sign_in.EXTRA_IDPS_ENV_KEY),
                federate_created=bool(setting(cms_ui_sign_in.FEDERATE_SECRET_ENV_KEY))):
            raise ValueError(
                f"{cms_ui_sign_in.IDP_ENV_KEY}={provider!r} is not a provider the UI app client permits by this "
                f"stage's settings: add it to {cms_ui_sign_in.EXTRA_IDPS_ENV_KEY} (it must already exist on the pool)")
    return {"SIGN_IN_LABEL": label, "UI_IDP": provider or ""}


def main(environ=None):
    environ = os.environ if environ is None else environ
    # STAGE_FILE: config/<stage>.env, where the two sign-in settings are read when the environment doesn't set them.
    missing = [name for name in INPUTS + ("STAGE_FILE",) if name not in environ]
    if missing:
        print(f"build_runtime_config: the recipe did not pass {', '.join(missing)}", file=sys.stderr)
        return 1
    try:
        resolved = resolve_sign_in(environ, environ["STAGE_FILE"], check_provider=True)
    except ValueError as exc:
        print(f"build_runtime_config: {exc}", file=sys.stderr)
        return 1
    inputs = {name: environ[name] for name in INPUTS}
    inputs.update(resolved)
    print(json.dumps(build(inputs), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
