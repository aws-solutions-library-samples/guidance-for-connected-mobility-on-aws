#!/usr/bin/env bash
# `cdk synth|check|diff|deploy` for cms-<stage>-flink with the environment the live stack was deployed with, and the
# per-app Flink code check before any deploy (spec 2026-12-21-flink-code-pins). Promoted from prompt 451's
# .kiro/specs/2026-12-19-flink-alarm-actions/flink-cdk.sh.
#   bash scripts/flink-cdk.sh synth    -> cloud assembly in $OUT
#   bash scripts/flink-cdk.sh check    -> flink_code_check.py on $OUT (read-only)
#   bash scripts/flink-cdk.sh diff     -> cdk diff against the live stack, from $OUT
#   bash scripts/flink-cdk.sh deploy   -> check, then exactly what diff showed, from $OUT
# FLINK_ALLOW_CODE_CHANGE=<app>,<app> names the apps whose code this deploy is meant to change.
#
# Why not `make deploy-flink`: the live staging stack reaches MSK and Redis through Fn::ImportValue (synthesized with
# MSK_CLUSTER_ARN unset). `make deploy-flink` exports MSK_CLUSTER_ARN/MSK_VPC_ID/... and renders literals, which
# changes every AWS::KinesisAnalyticsV2::Application and restarts all apps. Only BOOTSTRAP_SERVERS is exported here.
set -euo pipefail
MODE="${1:?synth|check|diff|deploy}"
case "$MODE" in synth|check|diff|deploy) ;; *) echo "unknown mode: $MODE (synth|check|diff|deploy)" >&2; exit 2 ;; esac
STAGE="${DEPLOYMENT_STAGE:-staging}"
cd "$(git -C "$(dirname "$0")" rev-parse --show-toplevel)/deployment"
OUT="${OUT:-$PWD/cdk.out.flink}"   # beside the checkout, so an assembly from another tree isn't picked up
ZIP=../modules/flink/target/cms-telemetry-processor-1.0.0.zip
# synth runs `rm -rf "$OUT"`: refuse anything that isn't a cdk.out* directory this script made (security review c1 S2).
case "$(basename "$OUT")" in cdk.out*) ;; *) echo "OUT=$OUT: the name must start with cdk.out" >&2; exit 2 ;; esac
if [ -e "$OUT" ] && [ ! -f "$OUT/manifest.json" ]; then echo "OUT=$OUT exists and is not a cdk assembly" >&2; exit 2; fi
# What this assembly is built from; check, diff and deploy refuse an assembly with a different stamp.
md5of() { md5 -q 2>/dev/null || md5sum | cut -d' ' -f1; }
stamp() { echo "head=$(git rev-parse HEAD) zip=$(md5of < "$ZIP") tree=$(git status --porcelain -- . | md5of)"; }

bash scripts/require_main_ancestor.sh
.venv/bin/python scripts/check_cdk_pin.py --requirements requirements.txt
export PATH="$PWD/scripts:$PATH"   # the cdk shim make puts on PATH

[ -f "$ZIP" ] || { echo "JAR zip missing: $ZIP" >&2; exit 1; }
if [ "$MODE" != synth ]; then
  [ -f "$OUT/manifest.json" ] && [ -f "$OUT/flink-cdk-stamp" ] || { echo "no assembly at $OUT; run synth first" >&2; exit 1; }
  [ "$(cat "$OUT/flink-cdk-stamp")" = "$(stamp)" ] || { echo "assembly at $OUT is from another HEAD, zip or tree; re-run synth" >&2; exit 1; }
fi
GUARD="$(make -s --no-print-directory DEPLOYMENT_STAGE="$STAGE" print-guard-ctx-flags)"
[ -n "$GUARD" ] || { echo "no context flags" >&2; exit 1; }
set -a; . "config/$STAGE.env"; set +a
. scripts/load-federate-creds.sh
REGION="${AWS_REGION:-us-west-2}"

check() {
  [ -z "${FLINK_ALLOW_CODE_CHANGE:-}" ] || echo "FLINK_ALLOW_CODE_CHANGE=$FLINK_ALLOW_CODE_CHANGE: these apps may change code in this deploy; unset it afterwards" >&2
  .venv/bin/python scripts/flink_code_check.py --assembly "$OUT" --stack "cms-$STAGE-flink" --region "$REGION" \
    --allow-change "${FLINK_ALLOW_CODE_CHANGE:-}"
}

if [ "$MODE" = synth ]; then
  cluster="$(aws cloudformation describe-stacks --stack-name "cms-$STAGE-msk" \
    --query "Stacks[0].Outputs[?OutputKey=='MSKClusterArn'].OutputValue" --output text)"
  [ -n "$cluster" ] && [ "$cluster" != None ] || { echo "MSK cluster ARN empty" >&2; exit 1; }
  BOOTSTRAP_SERVERS="$(aws kafka get-bootstrap-brokers --cluster-arn "$cluster" \
    --query BootstrapBrokerStringSaslIam --output text)"
  [ -n "$BOOTSTRAP_SERVERS" ] && [ "$BOOTSTRAP_SERVERS" != None ] || { echo "BOOTSTRAP_SERVERS empty" >&2; exit 1; }
  export BOOTSTRAP_SERVERS
fi
unset MSK_CLUSTER_ARN MSK_VPC_ID MSK_SECURITY_GROUP_ID MSK_SUBNET_IDS REDIS_ENDPOINT

account="$(aws sts get-caller-identity --query Account --output text)"
[ -n "$account" ] || { echo "no caller account" >&2; exit 1; }
export CDK_DEFAULT_ACCOUNT="$account" CDK_DEFAULT_REGION="$REGION" DEPLOYMENT_STAGE="$STAGE"
source .venv/bin/activate

case "$MODE" in
  # $GUARD unquoted on purpose: it is a list of -c flags.
  synth)  rm -rf "$OUT"; cdk synth "cms-$STAGE-flink" --exclusively -o "$OUT" $GUARD -q; stamp > "$OUT/flink-cdk-stamp" ;;
  check)  check ;;
  diff)   cdk diff --app "$OUT" "cms-$STAGE-flink" --exclusively ;;
  deploy) check; cdk deploy --app "$OUT" "cms-$STAGE-flink" --exclusively --require-approval never ;;
esac
