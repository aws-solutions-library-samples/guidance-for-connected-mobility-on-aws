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


def _run(tmp_path, cognito_domain=None, pool_prefix=None, pool_custom=None, pool_fail=False):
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
    args = ["make", "-n", "-f", str(MAKEFILE), "regenerate-runtime-config",
            f"DEPLOYMENT_STAGE={STAGE}", "AWS_REGION=ap-northeast-1"]
    if cognito_domain is not None:
        args.append(f"COGNITO_DOMAIN={cognito_domain}")
    recipe = subprocess.run(args, cwd=DEPLOYMENT_DIR, env=env, capture_output=True,
                            text=True, check=True).stdout
    proc = subprocess.run(["sh", "-c", recipe], cwd=DEPLOYMENT_DIR, env=env,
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
