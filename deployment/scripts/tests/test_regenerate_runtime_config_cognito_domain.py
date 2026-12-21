# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""`make regenerate-runtime-config` derives cognitoDomain from the UI user pool.

Before 2026-12-10 the target refused to run whenever COGNITO_DOMAIN was unset in
both the environment and config/<stage>.env. That file is .publish-exclude'd, so
every first deploy from the public mirror failed `make deploy-all` at this step
(issues/2026-12-10-clean-deploy-sources-primary-stage-env/).

The guard it replaced protects one property: a user pool that HAS a hosted-UI
domain must never be written as `"cognitoDomain": ""`
(issues/2026-09-14-regenerate-runtime-config-strips-cognito-domain/). These tests
pin that property and the new fresh-deploy path. Same harness as
test_regenerate_runtime_config_dms_origin.py: `make -n` prints the recipe and
`sh` runs it with a fake `aws` first on PATH and no AWS credentials.
"""

import json
import os
import pathlib
import stat
import subprocess

import pytest

DEPLOYMENT_DIR = pathlib.Path(__file__).resolve().parents[2]
MAKEFILE = DEPLOYMENT_DIR / "Makefile"
STAGE = "no-such-stage-cogdom"

FAKE_AWS = """#!/bin/sh
case "$*" in
  *"cognito-idp describe-user-pool"*)
    [ -n "$FAKE_POOL_FAIL" ] && exit 254
    printf '%s\\t%s\\n' "${FAKE_POOL_CUSTOM:-None}" "${FAKE_POOL_PREFIX:-None}" ;;
  *"describe-stacks"*"StackStatus"*) echo CREATE_COMPLETE ;;
  *"describe-stacks"*) printf 'stub-%s' "$(printf '%s' "$*" | sed -n "s/.*OutputKey==[\\`']\\([A-Za-z]*\\)[\\`'].*/\\1/p")" ;;
  *"list-stack-resources"*"S3::Bucket"*) echo stub-bucket ;;
  *"list-stack-resources"*"CloudFront"*) echo STUBDIST ;;
  *"location list-maps"*) echo None ;;
  *"s3 cp"*) cp "$3" "$FAKE_UPLOAD" ;;
  *"create-invalidation"*) echo INV123 ;;
esac
exit 0
"""


def _run(tmp_path, cognito_domain=None, pool_prefix=None, pool_custom=None, pool_fail=False, env_domain=None, stage=STAGE):
    """*cognito_domain* goes on the make command line (make exports it to the recipe, so the printed recipe
    gets it in its environment too); *env_domain* only in the environment, as `set -a; . config/<stage>.env`
    delivers it."""
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    fake = bindir / "aws"
    fake.write_text(FAKE_AWS)
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    upload = tmp_path / "uploaded.json"
    env = {k: v for k, v in os.environ.items()
           if k not in ("COGNITO_DOMAIN", "DMS_UI_CALLBACK_ORIGIN", "DMS_API_ENDPOINT", "AWS_PROFILE",
                        "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")}
    env.update(PATH=f"{bindir}:{os.environ['PATH']}", FAKE_UPLOAD=str(upload),
               AWS_CONFIG_FILE=os.devnull, AWS_SHARED_CREDENTIALS_FILE=os.devnull,
               AWS_EC2_METADATA_DISABLED="true")
    if pool_prefix:
        env["FAKE_POOL_PREFIX"] = pool_prefix
    if pool_custom:
        env["FAKE_POOL_CUSTOM"] = pool_custom
    if pool_fail:
        env["FAKE_POOL_FAIL"] = "1"
    if env_domain is not None:
        env["COGNITO_DOMAIN"] = env_domain
    args = ["make", "-n", "-f", str(MAKEFILE), "regenerate-runtime-config",
            f"DEPLOYMENT_STAGE={stage}", "AWS_REGION=ap-northeast-1"]
    if cognito_domain is not None:
        args.append(f"COGNITO_DOMAIN={cognito_domain}")
    recipe = subprocess.run(args, cwd=DEPLOYMENT_DIR, env=env, capture_output=True,
                            text=True, check=True).stdout
    sh_env = dict(env)
    if cognito_domain is not None:
        sh_env["COGNITO_DOMAIN"] = cognito_domain
    proc = subprocess.run(["sh", "-c", recipe], cwd=DEPLOYMENT_DIR, env=sh_env,
                          capture_output=True, text=True)
    uploaded = json.loads(upload.read_text()) if upload.exists() else None
    return proc, uploaded


def test_explicit_cognito_domain_wins_over_the_pool(tmp_path):
    proc, up = _run(tmp_path, cognito_domain="given.auth.example.test", pool_prefix="other")
    assert proc.returncode == 0, proc.stderr
    assert up["cognitoDomain"] == "given.auth.example.test"


def test_pool_with_a_prefix_domain_is_never_written_empty(tmp_path):
    proc, up = _run(tmp_path, pool_prefix="cms-rehearsal")
    assert proc.returncode == 0, proc.stderr
    assert up["cognitoDomain"] == "cms-rehearsal.auth.ap-northeast-1.amazoncognito.com"


def test_pool_custom_domain_is_preferred_over_the_prefix(tmp_path):
    proc, up = _run(tmp_path, pool_prefix="cms-rehearsal", pool_custom="login.example.test")
    assert proc.returncode == 0, proc.stderr
    assert up["cognitoDomain"] == "login.example.test"


def test_pool_without_a_domain_writes_empty_and_succeeds(tmp_path):
    proc, up = _run(tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert up["cognitoDomain"] == ""
    assert "has no hosted-UI domain" in proc.stdout


def test_unreadable_pool_refuses_and_uploads_nothing(tmp_path):
    proc, up = _run(tmp_path, pool_fail=True)
    assert proc.returncode != 0
    assert up is None
    assert "could not be read" in proc.stderr


# ── The environment value is data, not make text (issues/2026-09-25-makefile-env-values-expanded-by-make/) ──
#
# The Makefile used to resolve COGNITO_DOMAIN_RESOLVED = $(strip $(if $(strip $(COGNITO_DOMAIN)),...)) and paste it
# unquoted into the recipe (COG_DOMAIN=$(COGNITO_DOMAIN_RESOLVED);). A $(shell ...) in the environment value ran
# when make expanded it, even under make -n, and a `;` ran a shell command. Same test shape as
# test_regenerate_runtime_config_dms_origin.py: a canary file that must not appear.

HOSTILE_DOMAINS = [
    "$(shell touch {canary})",
    "login.example.test$(shell touch {canary})",
    "login.example.test; touch {canary}",
    "login.example.test`touch {canary}`",
    "login.example.test$(touch {canary})",
]


@pytest.mark.parametrize("template", HOSTILE_DOMAINS)
def test_environment_cognito_domain_is_never_executed(tmp_path, template):
    canary = tmp_path / "canary"
    value = template.format(canary=canary)
    proc, up = _run(tmp_path, env_domain=value, pool_prefix="unused")
    assert not canary.exists(), f"COGNITO_DOMAIN={value!r} ran a command"
    assert proc.returncode == 0, proc.stderr
    assert up["cognitoDomain"] == value, "the value reaches runtimeConfig.json unchanged, as data"


def test_environment_cognito_domain_wins_over_the_stage_file_and_pool(tmp_path):
    proc, up = _run(tmp_path, env_domain="env.auth.example.test", pool_prefix="other")
    assert proc.returncode == 0, proc.stderr
    assert up["cognitoDomain"] == "env.auth.example.test"


def test_make_no_longer_references_cognito_domain_as_make_text():
    text = MAKEFILE.read_text(encoding="utf-8")
    code = "\n".join(ln for ln in text.splitlines() if not ln.lstrip("\t @").startswith("#"))
    assert "$(COGNITO_DOMAIN)" not in code
    assert "COGNITO_DOMAIN_RESOLVED" not in code


def test_stage_file_value_is_used_when_the_environment_has_none(tmp_path):
    stage = f"p390-cogdom-{os.getpid()}"
    cfg = DEPLOYMENT_DIR / "config" / f"{stage}.env"
    cfg.write_text("COGNITO_DOMAIN=file.auth.example.test\n")
    try:
        proc, up = _run(tmp_path, pool_prefix="other", stage=stage)
        assert proc.returncode == 0, proc.stderr
        assert up["cognitoDomain"] == "file.auth.example.test"
        proc, up = _run(tmp_path, pool_prefix="other", stage=stage, env_domain="env.auth.example.test")
        assert up["cognitoDomain"] == "env.auth.example.test", "the environment wins over the stage file"
    finally:
        cfg.unlink()


def test_blank_environment_value_falls_through_to_the_pool(tmp_path):
    """make's $(strip) used to turn "   " into empty; the shell resolution must too (review p390 c1 W2), or the
    target writes "cognitoDomain": "   " and the Federate button disappears."""
    proc, up = _run(tmp_path, env_domain="   ", pool_prefix="poolpfx")
    assert proc.returncode == 0, proc.stderr
    assert up["cognitoDomain"] == "poolpfx.auth.ap-northeast-1.amazoncognito.com"


def test_surrounding_whitespace_is_trimmed_from_both_sources(tmp_path):
    proc, up = _run(tmp_path, env_domain="  env.auth.example.test \t", pool_prefix="other")
    assert up["cognitoDomain"] == "env.auth.example.test"
    stage = f"p390-cogdom-ws-{os.getpid()}"
    cfg = DEPLOYMENT_DIR / "config" / f"{stage}.env"
    cfg.write_text("COGNITO_DOMAIN=file.auth.example.test  \n")
    try:
        proc, up = _run(tmp_path, pool_prefix="other", stage=stage)
        assert proc.returncode == 0, proc.stderr
        assert up["cognitoDomain"] == "file.auth.example.test"
    finally:
        cfg.unlink()
