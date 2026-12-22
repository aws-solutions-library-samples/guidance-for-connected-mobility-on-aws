#!/usr/bin/env bash
# `cdk deploy` for a stack that owns Managed Flink apps, with the per-app code check in between
# (spec 2026-12-21-flink-code-pins):
#   cdk_deploy_flink_checked.sh --check-stack <stack> [--check-stack <stack>...] -- <the cdk deploy arguments>
# 1. `cdk synth <args minus --require-approval>` to a temp assembly;
# 2. scripts/flink_code_check.py on each --check-stack in it; any app whose code would change without a plan stops here
#    (FLINK_ALLOW_CODE_CHANGE=<app>,<app> names the planned ones);
# 3. `cdk deploy --app <assembly> <args>`: exactly what was checked.
# Region and profile for the check: AWS_REGION / CDK_DEFAULT_REGION and AWS_PROFILE from the environment.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
checks=()
while [ $# -gt 0 ]; do
  case "$1" in
    --check-stack) [ $# -ge 2 ] || { echo "cdk_deploy_flink_checked.sh: --check-stack needs a stack name" >&2; exit 2; }
                   checks+=(--stack "$2"); shift 2 ;;
    --) shift; break ;;
    *) echo "cdk_deploy_flink_checked.sh: unknown option $1 (want --check-stack <s> ... -- <cdk deploy args>)" >&2; exit 2 ;;
  esac
done
[ ${#checks[@]} -gt 0 ] || { echo "cdk_deploy_flink_checked.sh: no --check-stack" >&2; exit 2; }
[ $# -gt 0 ] || { echo "cdk_deploy_flink_checked.sh: no cdk deploy arguments" >&2; exit 2; }
for arg in "$@"; do
  case "$arg" in --app|--app=*|-a|-a=*) echo "cdk_deploy_flink_checked.sh: --app is set here, don't pass it" >&2; exit 2 ;; esac
done

synth_args=()
skip=0
for arg in "$@"; do
  if [ $skip = 1 ]; then skip=0; continue; fi
  case "$arg" in
    --require-approval) skip=1 ;;
    --require-approval=*) ;;
    *) synth_args+=("$arg") ;;
  esac
done

region="${AWS_REGION:-${CDK_DEFAULT_REGION:-}}"
[ -n "$region" ] || { echo "cdk_deploy_flink_checked.sh: AWS_REGION or CDK_DEFAULT_REGION must be set" >&2; exit 2; }
profile_args=()
[ -n "${AWS_PROFILE:-}" ] && profile_args=(--profile "$AWS_PROFILE")

if [ -n "${FLINK_ALLOW_CODE_CHANGE:-}" ]; then
  echo "cdk_deploy_flink_checked.sh: FLINK_ALLOW_CODE_CHANGE=$FLINK_ALLOW_CODE_CHANGE: these apps may change code in this deploy; unset it afterwards" >&2
fi
out="$(mktemp -d "${TMPDIR:-/tmp}/cdk.out.flink-check.XXXXXX")"
trap 'rm -rf "$out"' EXIT
[ ${#synth_args[@]} -gt 0 ] || { echo "cdk_deploy_flink_checked.sh: nothing to synth (no stack named)" >&2; exit 2; }
cdk synth "${synth_args[@]}" -o "$out" -q
python3_bin="${here}/../.venv/bin/python"
[ -x "$python3_bin" ] || python3_bin=python3
"$python3_bin" "$here/flink_code_check.py" --assembly "$out" "${checks[@]}" --region "$region" ${profile_args[@]+"${profile_args[@]}"} \
  --allow-change "${FLINK_ALLOW_CODE_CHANGE:-}"
cdk deploy --app "$out" "$@"
