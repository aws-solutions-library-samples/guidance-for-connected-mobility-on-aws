#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
#
# Dry run of the CS portal client override (docs/DEPLOYMENT.md § Connected Services portal; issue
# 2026-12-15-cs-portal-signin-runbook-override). For each stack whose Lambdas pin the portal's app client
# (ui, data-processing, simulation, subscriptions, ota): `cdk diff --method template` (read-only, no change set)
# once without and once with CS_PORTAL_COGNITO_CLIENT_ID=<client-id>, then the delta between the two runs.
#
# The delta is what setting the override changes: it should be only CS_PORTAL_CLIENT_ID / OTA_USER_CLIENT_ID. The
# full per-stack diffs (<out-dir>/<stack>-set.log) also show anything else a deploy of that stack would ship from this
# checkout; read them before deploying. The UI diff here carries GUARD_CTX_FLAGS only, not every flag `make phase1`
# adds, so its full diff can show context drift that phase1 would not ship; the delta is unaffected.
#
# Usage (from deployment/; `make diff-cs-portal-backends` wraps it):
#   bash scripts/diff_cs_portal_backends.sh <stage> <client-id> <out-dir>
set -uo pipefail
stage="${1:?stage}"; client="${2:?client id}"; out="${3:?out dir}"
case "$client" in *[!a-z0-9]*|"") echo "client id must be a Cognito app client id" >&2; exit 2;; esac
mkdir -p "$out"
set -a; [ -f "config/$stage.env" ] && . "config/$stage.env"; set +a
# Each run below sets the override explicitly. app.py also reads it from the stage file, so a line there would make
# the "unset" run a "set" run: refuse instead (same forms app.py's reader accepts).
unset CS_PORTAL_COGNITO_CLIENT_ID
if grep -Eq '^[[:space:]]*(export[[:space:]]+)?CS_PORTAL_COGNITO_CLIENT_ID[[:space:]]*=' "config/$stage.env" 2>/dev/null; then
  echo "config/$stage.env already sets CS_PORTAL_COGNITO_CLIENT_ID: remove the line first, or the unset run isn't one" >&2
  exit 2
fi
. scripts/load-federate-creds.sh
source .venv/bin/activate
export CDK_DEFAULT_ACCOUNT; CDK_DEFAULT_ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
export CDK_DEFAULT_REGION="${AWS_REGION:-us-west-2}" DEPLOYMENT_STAGE="$stage"
export DEPLOY_SIMULATION=true DEPLOY_SUBSCRIPTIONS=true SIM_IMAGE_ALLOW_STALE=1
# GUARD_CTX_FLAGS, as every deploy target passes it (make 3.81 has no --eval, so a wrapper makefile).
printf 'include Makefile\n_print_guard_ctx:\n\t@echo $(GUARD_CTX_FLAGS)\n' > "$out/print-ctx.mk"
ctx=$(make -s --no-print-directory -f "$out/print-ctx.mk" _print_guard_ctx DEPLOYMENT_STAGE="$stage")
rc=0
for s in ui data-processing simulation subscriptions ota; do
  failed=""
  for mode in unset set; do
    # bash 3.2: no empty arrays under `set -u`, so a harmless variable stands in for "unset".
    if [ "$mode" = set ]; then ov="CS_PORTAL_COGNITO_CLIENT_ID=$client"; else ov="CS_PORTAL_DIFF_RUN=unset"; fi
    # CS_PORTAL_OVERRIDE_FROM_ENV=1: this run passes the override in the environment on purpose.
    # shellcheck disable=SC2086
    if ! env "$ov" CS_PORTAL_OVERRIDE_FROM_ENV=1 cdk diff "cms-$stage-$s" --exclusively --method template $ctx \
         -c otaCriticalEvents="${OTA_CRITICAL_EVENTS:-false}" > "$out/$s-$mode.log" 2>&1; then
      echo "cdk diff cms-$stage-$s ($mode) failed: see $out/$s-$mode.log" >&2; rc=1; failed="$out/$s-$mode.log"
    fi
    sed 's/\x1b\[[0-9;]*m//g' "$out/$s-$mode.log" \
      | grep -vE '\.zip|asset\.|\.json"|S3Key|aws:asset|WARNING|deprecated|logGroup|major release|notice|pip|wrapt|CDK-nag|override in effect|BOOTSTRAP_SERVERS|stagingGateKeyGroupId|SIM_IMAGE_ALLOW_STALE|^ *$' \
      > "$out/$s-$mode.clean"
  done
  echo "=== cms-$stage-$s: what the override changes"
  if [ -n "$failed" ]; then echo "(diff failed, see $failed)"; continue; fi
  delta=$(diff "$out/$s-unset.clean" "$out/$s-set.clean" | grep '^[<>]' || true)
  if [ -n "$delta" ]; then echo "$delta"; else echo "(nothing)"; fi
done
exit $rc
