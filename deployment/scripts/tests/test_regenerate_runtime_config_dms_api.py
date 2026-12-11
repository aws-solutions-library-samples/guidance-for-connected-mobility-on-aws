# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""`make regenerate-runtime-config` keeps `dmsApiEndpoint` when the shell has not
exported DMS_API_ENDPOINT.

Issue issues/2026-10-02-regenerate-runtime-config-drops-dms-api-endpoint/: the
target read DMS_API_ENDPOINT from the environment only, so a plain
`make phase1 DEPLOYMENT_STAGE=staging` published a runtimeConfig.json without
`dmsApiEndpoint` (seen live 2026-10-02, about four minutes). No CMS frontend code
reads the key today (034a86c0), so the served file just stopped matching
`config/<stage>.env`. It now falls back to `config/<stage>.env`, as
DMS_UI_CALLBACK_ORIGIN does.

A file fallback makes the value attacker-adjacent in the same way the origin
was (FG5 security review cycle 1, W1): the value used to be spliced into Python
source inside single quotes. So it is validated as an https URL and handed to
Python through the environment, never interpolated. The hostile values below
are the origin suite's, run through both the file and the environment.

Reuses the origin suite's harness, which runs the whole printed recipe with a
fake `aws` first on PATH and no AWS credentials.
"""

import importlib.util
import pathlib

import pytest

_HERE = pathlib.Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location(
    "_dms_origin_harness", _HERE / "test_regenerate_runtime_config_dms_origin.py")
_h = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_h)

GOOD = "https://abc123.execute-api.us-west-2.amazonaws.com/staging/"


def _stage_file(tmp_path, value):
    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "config" / "dmsapitest.env").write_text(f"DMS_API_ENDPOINT={value}\n")
    return "dmsapitest"


# ── Resolution ────────────────────────────────────────────────────────────────

def test_falls_back_to_the_stage_config_file(tmp_path):
    r = _h._run(tmp_path, stage=_stage_file(tmp_path, GOOD), cwd=tmp_path)
    assert r.proc.returncode == 0, r.proc.stderr
    assert r.uploaded["dmsApiEndpoint"] == GOOD


def test_environment_value_wins_over_the_config_file(tmp_path):
    env_value = "https://env.example.test/prod"
    r = _h._run(tmp_path, stage=_stage_file(tmp_path, GOOD), cwd=tmp_path, dms_api=env_value)
    assert r.proc.returncode == 0, r.proc.stderr
    assert r.uploaded["dmsApiEndpoint"] == env_value


def test_value_is_published_exactly_as_configured(tmp_path):
    # The served file had the trailing slash before the 2026-10-02 drop; keep it.
    r = _h._run(tmp_path, dms_api=GOOD)
    assert r.proc.returncode == 0, r.proc.stderr
    assert r.uploaded["dmsApiEndpoint"] == GOOD


def test_unset_everywhere_leaves_the_key_out(tmp_path):
    r = _h._run(tmp_path)
    assert r.proc.returncode == 0, r.proc.stderr
    assert "dmsApiEndpoint" not in r.uploaded


def test_the_real_staging_config_resolves(tmp_path):
    # staging.env is excluded from the public mirror (.publish-exclude); skip there.
    if not _h.STAGING_ENV.exists():
        pytest.skip("deployment/config/staging.env not present")
    lines = [l for l in _h.STAGING_ENV.read_text().splitlines() if l.startswith("DMS_API_ENDPOINT=")]
    if not lines:
        pytest.skip("staging.env carries no DMS_API_ENDPOINT")
    r = _h._run(tmp_path, stage="staging")
    assert r.proc.returncode == 0, r.proc.stderr
    assert r.uploaded["dmsApiEndpoint"] == lines[0].split("=", 1)[1].strip()


# ── Refusals ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("value", [
    "http://dms.example.test/staging/",
    "javascript:alert(1)",
    "https://dms.example.test/staging; echo injected",
    "https://dms.example.test/st aging/",
    "https://good.test\nhttps://good.test",
    "https://good.test\r",
    "https://.", "https://a..b/x",
])
def test_a_refused_value_uploads_nothing(tmp_path, value):
    r = _h._run(tmp_path, dms_api=value)
    assert r.proc.returncode != 0
    assert r.uploaded is None, f"{value!r} was refused but a file was still uploaded"
    assert "injected" not in r.proc.stdout


@pytest.mark.parametrize("template", _h.HOSTILE)
def test_a_hostile_config_file_value_runs_nothing(tmp_path, template):
    canary = tmp_path / "OWNED"
    r = _h._run(tmp_path, stage=_stage_file(tmp_path, template.format(canary=canary)), cwd=tmp_path,
                canary=canary)
    assert not canary.exists(), "the DMS API value was executed"
    assert r.proc.returncode != 0
    assert r.uploaded is None


@pytest.mark.parametrize("template", _h.HOSTILE)
def test_a_hostile_environment_value_runs_nothing(tmp_path, template):
    canary = tmp_path / "OWNED"
    r = _h._run(tmp_path, dms_api=template.format(canary=canary), canary=canary)
    assert r.canary_after_make is False, "the value was executed while make printed the recipe"
    assert not canary.exists(), "the DMS API value was executed"
    assert r.proc.returncode != 0
    assert r.uploaded is None



# ── Defence in depth ──────────────────────────────────────────────────────────

def test_the_value_reaches_python_through_the_environment_not_the_source(tmp_path):
    """The https check refuses every hostile value above, so those tests pass even
    if the recipe went back to splicing the value into the Python source. This
    pins the second layer on its own: the printed recipe hands the value to the
    generator as an environment variable, and carries no Python source of its own.
    The generator is scripts/build_runtime_config.py, which reads only its
    environment (issues/2026-10-22-served-runtime-config-guard/ moved it out of an
    inline `python3 -c`)."""
    r = _h._run(tmp_path, dms_api=GOOD)
    assert "python3 -c" not in r.recipe, "Python source is back in the recipe"
    start = r.recipe.index('DMS_API="$DMS_API"')
    generator = r.recipe[start:r.recipe.index('> "$RC_FILE"', start)]
    assert "/scripts/build_runtime_config.py" in generator
    assert "export DMS_API;" in r.recipe
    assert r.uploaded["dmsApiEndpoint"] == GOOD
