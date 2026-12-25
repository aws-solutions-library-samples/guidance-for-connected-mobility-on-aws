# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""`make regenerate-runtime-config` writes the CMS UI's sign-in button settings (prompt 366).

`signInLabel` is always written: CMS_UI_SIGN_IN_LABEL from the environment, else `config/<stage>.env`, else
`stacks/cms_ui_sign_in.DEFAULT_SIGN_IN_LABEL`, which names no provider. `identityProvider` is written only when
CMS_UI_IDENTITY_PROVIDER is set. A malformed value stops the recipe before the upload.

Runs the whole recipe with a fake `aws`, using the harness of test_regenerate_runtime_config_dms_origin.py.
"""

import importlib.util
import pathlib

import pytest

_HERE = pathlib.Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location(
    "_rrc_dms_origin", _HERE / "test_regenerate_runtime_config_dms_origin.py")
_h = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_h)

_cus_spec = importlib.util.spec_from_file_location(
    "_cms_ui_sign_in", _h.DEPLOYMENT_DIR / "stacks" / "cms_ui_sign_in.py")
cus = importlib.util.module_from_spec(_cus_spec)
_cus_spec.loader.exec_module(cus)

STAGE = "p366signin"


@pytest.fixture(autouse=True)
def _no_sign_in_env(monkeypatch):
    for key in cus.ENV_KEYS + cus.PROVIDER_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


def _stage(tmp_path, text):
    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "config" / f"{STAGE}.env").write_text(text)
    return STAGE


def test_default_label_names_no_provider_and_no_provider_is_written(tmp_path):
    r = _h._run(tmp_path)
    assert r.proc.returncode == 0, r.proc.stderr
    assert r.uploaded["signInLabel"] == cus.DEFAULT_SIGN_IN_LABEL == "Sign in with single sign-on"
    assert "identityProvider" not in r.uploaded


def test_the_stage_file_gives_both_quoted_values(tmp_path):
    stage = _stage(tmp_path, 'CMS_UI_SIGN_IN_LABEL="Sign in with Example SSO"\nCMS_UI_IDENTITY_PROVIDER=ExampleIdP\n'
                             'CLIENT_EXTRA_IDPS=ExampleIdP\n')
    r = _h._run(tmp_path, stage=stage, cwd=tmp_path)
    assert r.proc.returncode == 0, r.proc.stderr
    assert r.uploaded["signInLabel"] == "Sign in with Example SSO"
    assert r.uploaded["identityProvider"] == "ExampleIdP"


def test_the_environment_wins_over_the_stage_file(tmp_path, monkeypatch):
    stage = _stage(tmp_path, 'CMS_UI_SIGN_IN_LABEL="From the file"\nCMS_UI_IDENTITY_PROVIDER=FileIdP\n'
                             'CLIENT_EXTRA_IDPS=FileIdP\n')
    monkeypatch.setenv("CLIENT_EXTRA_IDPS", "FileIdP,EnvIdP")
    monkeypatch.setenv("CMS_UI_SIGN_IN_LABEL", "From the env")
    monkeypatch.setenv("CMS_UI_IDENTITY_PROVIDER", "EnvIdP")
    r = _h._run(tmp_path, stage=stage, cwd=tmp_path)
    assert r.proc.returncode == 0, r.proc.stderr
    assert (r.uploaded["signInLabel"], r.uploaded["identityProvider"]) == ("From the env", "EnvIdP")


@pytest.mark.parametrize("line", [
    'CMS_UI_SIGN_IN_LABEL="<img src=x onerror=alert(1)>"',
    'CMS_UI_SIGN_IN_LABEL="' + "x" * 65 + '"',
    "CMS_UI_IDENTITY_PROVIDER=COGNITO",
    "CMS_UI_IDENTITY_PROVIDER=a&b=c",
])
def test_a_malformed_value_stops_before_the_upload(tmp_path, line):
    stage = _stage(tmp_path, line + "\n")
    r = _h._run(tmp_path, stage=stage, cwd=tmp_path)
    assert r.proc.returncode != 0
    assert r.uploaded is None
    assert "build_runtime_config:" in r.proc.stderr


def test_the_real_staging_config_keeps_todays_button(tmp_path):
    # Staging's served button must stay what it was before prompt 366 (review p366 c1 C1: compare to the literal,
    # not to whatever staging.env says). staging.env is excluded from the public mirror (.publish-exclude); skip there.
    if not _h.STAGING_ENV.is_file():
        pytest.skip("deployment/config/staging.env not present")
    r = _h._run(tmp_path, stage="staging")
    assert r.proc.returncode == 0, r.proc.stderr
    assert r.uploaded["signInLabel"] == "Sign in with Amazon (Federate)"
    assert r.uploaded["identityProvider"] == "AmazonFederate"


def test_a_provider_the_stage_settings_do_not_permit_stops_before_the_upload(tmp_path):
    stage = _stage(tmp_path, "CMS_UI_IDENTITY_PROVIDER=ExampleIdP\nCLIENT_EXTRA_IDPS=cognito-only\n")
    r = _h._run(tmp_path, stage=stage, cwd=tmp_path)
    assert r.proc.returncode != 0
    assert r.uploaded is None
    assert "not a provider the UI app client permits" in r.proc.stderr


def test_the_created_provider_is_permitted_by_the_federate_setting(tmp_path):
    stage = _stage(tmp_path, "CMS_UI_IDENTITY_PROVIDER=AmazonFederate\nFEDERATE_OIDC_SECRET_ID=example/secret\n")
    r = _h._run(tmp_path, stage=stage, cwd=tmp_path)
    assert r.proc.returncode == 0, r.proc.stderr
    assert r.uploaded["identityProvider"] == "AmazonFederate"


# ── stacks/cms_ui_sign_in.py ─────────────────────────────────────────────────

def test_resolve_order_is_env_then_file():
    file_ = {cus.LABEL_ENV_KEY: "File label", cus.IDP_ENV_KEY: "FileIdP"}
    env = {cus.LABEL_ENV_KEY: "Env label", cus.IDP_ENV_KEY: "EnvIdP"}
    assert cus.resolve(environ=env, stage_file=file_) == ("Env label", "EnvIdP")
    assert cus.resolve(environ={cus.LABEL_ENV_KEY: "  "}, stage_file=file_) == ("File label", "FileIdP")
    assert cus.resolve(environ={}, stage_file={}) == (cus.DEFAULT_SIGN_IN_LABEL, None)


def test_no_cdk_context_key():
    # Review p366 c1 W2: the regenerate reads no context, so a context-only value would be overwritten after phase1.
    src = (_h.DEPLOYMENT_DIR / "stacks" / "cms_ui_sign_in.py").read_text()
    assert "try_get_context" not in src and "context_get" not in src


def test_a_bad_first_value_raises_instead_of_falling_through():
    with pytest.raises(ValueError):
        cus.resolve(environ={cus.IDP_ENV_KEY: "cognito-only"}, stage_file={cus.IDP_ENV_KEY: "GoodIdP"})


@pytest.mark.parametrize("provider, extra, federate, permitted", [
    ("AmazonFederate", "", True, True),
    ("AmazonFederate", "", False, False),
    ("AmazonFederate", "AmazonFederate", False, True),
    ("ExampleIdP", "Other, ExampleIdP", False, True),
    ("ExampleIdP", "cognito-only", True, False),
    ("ExampleIdP", "", True, False),
])
def test_provider_permitted_matches_the_client_rule(provider, extra, federate, permitted):
    assert cus.provider_permitted(provider, extra_idps=extra, federate_created=federate) is permitted


def test_the_default_label_names_no_provider():
    assert not any(word in cus.DEFAULT_SIGN_IN_LABEL.lower() for word in ("amazon", "federate"))


@pytest.mark.parametrize("raw", ['"Sign in with Example SSO"', "'Sign in with Example SSO'", " Sign in with Example SSO "])
def test_one_pair_of_surrounding_quotes_is_dropped_from_any_source(raw):
    # Review p366 c2 W1: synth tests load config/<stage>.env into the environment with split("=", 1), keeping quotes.
    assert cus.resolve(environ={cus.LABEL_ENV_KEY: raw}, stage_file={})[0] == "Sign in with Example SSO"
    assert cus.resolve(environ={}, stage_file={cus.LABEL_ENV_KEY: raw})[0] == "Sign in with Example SSO"


def test_a_staging_env_loaded_without_quote_stripping_resolves(tmp_path):
    # The loader shape of stacks/test_client_idp_config.py and four other synth suites.
    if not _h.STAGING_ENV.is_file():
        pytest.skip("deployment/config/staging.env not present")
    env = {}
    for line in _h.STAGING_ENV.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip()
    assert cus.resolve(environ=env, stage_file={}) == ("Sign in with Amazon (Federate)", "AmazonFederate")


def test_unmatched_or_inner_quotes_are_still_refused():
    for raw in ('"Sign in', 'Say "hi"'):
        with pytest.raises(ValueError):
            cus.parse_label(raw)
