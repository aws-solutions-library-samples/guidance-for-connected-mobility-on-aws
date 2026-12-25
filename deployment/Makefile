# CMS Simplified Deployment Makefile
.PHONY: help install bootstrap deploy deploy-all clean clean-logs infrastructure check-docker check-bootstrap \
	build-ui build-commands data-processing \
	phase1 phase2 phase3 phase3b phase4 phase5 phase-foundation phase-streaming phase-seeds phase-services phase-finish phase-staging-demo-data \
	deploy-simulation deploy-commands deploy-ws-fanout deploy-fleetwise deploy-campaign-status deploy-flink deploy-bedrock-agents deploy-connector \
	drain-stale-fwe-agents publish-public-ecr \
	configure-msk configure-flink configure-pipeline validate-flink-deployment \
	fw-processor-own-key fw-processor-shared-key vss-units-preflight vss-fetch \
	regenerate-runtime-config verify-served-runtime-config status \
	seed-all-demo-data seed-drivers seed-driver-users seed-demo-personas seed-first-run-fleet seed-fleet-enrollment seed-generic-fleets seed-signal-catalog seed-event-catalog \
	seed-vehicle-lifecycle seed-trip-history seed-service-warranty seed-fleetwise-templates seed-manifest \
	seed-decoder-rows publish-model-manifests activate-vehicle-models \
	seed-vfo-actions seed-decision-journal sync-manifests \
	inject-everything inject-derived-only inject-warranty-only \
	preflight-demo verify-demo-data bootstrap-demo

# Default target
.DEFAULT_GOAL := help

# Colors for output
RED := \033[0;31m
GREEN := \033[0;32m
YELLOW := \033[0;33m
BLUE := \033[0;34m
NC := \033[0m # No Color

# --- cdk-shim PATH prepend ---------------------------------------------------
# Routes all `cdk` invocations made via `make` through deployment/scripts/cdk,
# a wrapper that refuses to run when the clean-deploy harness holds the
# .cdk-harness-lock and the caller is NOT a descendant of the lock holder.
#
# Closes the bidirectional gap left by run_clean_deploy_test.sh's lock
# (which only catches at orchestrator startup): now any concurrent cdk
# invocation FROM another shell, IDE, or automation that goes through
# `make` is also blocked while the harness is in flight.
#
# Surfaced by clean-deploy run 19 (2026-06-05T19-16-42Z): a separate
# cdk process started mid-run and CDK CLI's internal "Another CLI is
# currently synthing to cdk.out" lock killed the harness.
#
# Limitation: raw `cdk` invocations from another shell session that don't
# go through `make` bypass this shim unless the user prepends scripts/
# to their shell PATH (or uses direnv). P4 follow-up.
MAKEFILE_DIR := $(dir $(realpath $(firstword $(MAKEFILE_LIST))))
export PATH := $(MAKEFILE_DIR)scripts:$(PATH)

# Configuration
AWS_REGION ?= $(shell aws configure get region --profile $(AWS_PROFILE) 2>/dev/null || echo "us-west-2")
# Public ECR registry for published simulation images. TEMPORARY self-hosted
# namespace; override to publish/pull elsewhere, e.g. PUBLIC_ECR_REGISTRY=public.ecr.aws/yourns
PUBLIC_ECR_REGISTRY ?= public.ecr.aws/o0q5e8r2
# Images published by `make publish-public-ecr`. Both by default; override to
# narrow (see the rationale block on that target).
PUBLISH_IMAGES ?= cms-sim-service cms-fwe-agent
DEPLOYMENT_STAGE ?= $(shell echo $${DEPLOYMENT_STAGE:-dev})
# deploy-all's last step gives FleetManager@example.com a fleet of 3 cars; FIRST_RUN_FLEET=0 skips it.
FIRST_RUN_FLEET ?= 1
# Interpreter `make install` builds deployment/.venv with. The pinned CDK needs Python 3.10+; Amazon Linux 2023's
# python3 is 3.9, so there run `make install PYTHON=python3.12` (README Prerequisites).
PYTHON ?= python3
# COGNITO_DOMAIN for `regenerate-runtime-config` is resolved in that recipe's shell (COG_DOMAIN=...):
# environment first, else the stage env file, the same order DMS_UI_CALLBACK_ORIGIN uses below. It used to be
# resolved here as COGNITO_DOMAIN_RESOLVED = $(strip $(if $(strip $(COGNITO_DOMAIN)),...)), which made make
# expand the environment value as make text: a value holding $(shell ...) ran at parse time, even under
# make -n (issues/2026-09-25-makefile-env-values-expanded-by-make/). In the shell the value is only data.
# Leading and trailing whitespace is trimmed from both sources (make's $(strip) did it before; verify-served-runtime-config
# trims the same way): a blank COGNITO_DOMAIN falls through to the
# stage file and then to the user pool rather than being written as "cognitoDomain": " ".
#
# Environment wins (the `source config/<stage>.env && make ...` path), else read
# it out of the stage env file directly — the same thing `phase1` already does
# for UI_CUSTOM_DOMAIN, WAF_WEB_ACL_ARN and the rest of that block.
#
# Why this exists: five targets chain `$(MAKE) regenerate-runtime-config` and NONE
# passed COGNITO_DOMAIN, so the target's fail-closed guard fired every single time
# and each call site swallowed the non-zero exit with `|| echo`. The refresh step
# had a 100% failure rate from every chained caller while the parents still printed
# a green success line. Measured across all three staging deploys on 2026-09-23.
# See issues/2026-09-22-regenerate-runtime-config-never-runs-from-chained-callers/.
#
# This does NOT weaken the guard. clean-deploy.env and smoke-test-email.env carry
# `COGNITO_DOMAIN=` (empty), so those resolve to empty and the target still refuses
# rather than writing `"cognitoDomain": ""` and silently removing the Federate
# login button — the defect that guard was added for.

# DMS console origin for `regenerate-runtime-config` → runtimeConfig.dmsUiOrigin,
# which CMS uses to deep-link a dispatched session to DMS's repair-order page
# (utils/dmsLinks.ts). Resolved in the RECIPE'S SHELL, not by make: environment
# DMS_UI_CALLBACK_ORIGIN first, then the stage's config file, where the key
# already exists for the Cognito callback allowlist. make must never expand the
# value: an environment variable referenced as $(VAR) is recursively expanded,
# so a value containing $(shell …) would run at parse time, even under make -n
# (FG5 security review cycle 2, W2). In the shell the value is only data.
# Empty on stages without DMS; the key is then omitted and CMS shows the
# repair-order id without a link. Before FG5 the target never wrote the key, so
# CMS built a relative link that opened its own 404 page
# (issues/2026-09-25-diagnostics-view-ro-link-404/).

# VSA Cognito pool — sourced from deployment/cdk.json's `context` block so
# the same value is used by both CDK synth (`self.node.try_get_context('vsaUserPoolId')`
# at deployment/stacks/ui_stack.py:778) and the seed-driver-users target.
# Single source of truth. Empty string if absent — seed_driver_users.py
# fail-closes with a clear error in that case.
VSA_USER_POOL_ID := $(shell python3 -c "import json,os; p=os.path.join(os.path.dirname('$(MAKEFILE_LIST)'),'cdk.json'); ctx=json.load(open('cdk.json')).get('context',{}) if os.path.exists('cdk.json') else {}; print(ctx.get('vsaUserPoolId',''))")

# AWS Profile Selection
AWS_PROFILES := $(shell aws configure list-profiles 2>/dev/null || echo "default")
PROFILE_COUNT := $(shell echo $(AWS_PROFILES) | wc -w)

# Auto-select profile if only one exists
ifeq ($(PROFILE_COUNT),1)
    AWS_PROFILE := $(AWS_PROFILES)
else
    ifndef AWS_PROFILE
        AWS_PROFILE := default
    endif
endif

# ── Alias-guard context flags (issue 2026-06-19-cms-nonphase1-targets-missing-domain-context) ──
# The prod/staging UI custom-domain alias guard (app.py -> aspects/domain_alias_guard.py)
# runs on EVERY cdk synth, app-wide, regardless of which stack is the deploy target.
# So every `cdk deploy`/`cdk diff` must carry the UI custom-domain context (+ the
# prod/staging demo map-auth flag), or synth aborts with RuntimeError. phase1 builds
# these inline; this variable supplies the SAME flags to all other phase targets,
# sourced from config/<stage>.env (single source of truth). Empty for stages with no
# UI custom domain (e.g. dev). prod => map-auth on, self-signup OFF (admin-create seeding).
# API_ACCESS_LOGS -> apiAccessLogs: the cms-<stage>-ui API stage access log (issue 2026-12-14-command-center-latency-client).
# VSS_UNITS_SWITCH_MS -> vssUnitsSwitchMs (VSS 6.1 review g3d4b cycle 2 W3): every target that redeploys
# cms-<stage>-ui must keep main_api's switch time; phase1 also passes it. (data-processing no longer redeploys ui:
# it passes --exclusively since readiness R23.)
GUARD_CTX_FLAGS := $(shell cfg=config/$(DEPLOYMENT_STAGE).env; flags=""; if [ -f "$$cfg" ]; then d=$$(sed -n 's/^UI_CUSTOM_DOMAIN=//p' "$$cfg"); c=$$(sed -n 's/^UI_CUSTOM_DOMAIN_CERT_ARN=//p' "$$cfg"); r=$$(sed -n 's/^UI_CUSTOM_DOMAIN_REGION=//p' "$$cfg"); n=$$(sed -n 's/^UI_CUSTOM_DOMAIN_MANAGE_DNS=//p' "$$cfg"); if [ -n "$$d" ] && [ -n "$$c" ]; then flags="-c uiCustomDomain=$$d -c uiCustomDomainCertArn=$$c -c uiCustomDomainRegion=$${r:-$(AWS_REGION)} -c uiCustomDomainManageDns=$${n:-false}"; fi; fi; db=$$(sed -n 's/^DMS_EVENT_BUS_NAME=//p' "$$cfg"); da=$$(sed -n 's/^DMS_API_ENDPOINT=//p' "$$cfg"); aa=$$(sed -n 's/^AVX_API_ENDPOINT=//p' "$$cfg"); dco=$$(sed -n 's/^DMS_UI_CALLBACK_ORIGIN=//p' "$$cfg"); csco=$$(sed -n 's/^CONNECTED_SERVICES_UI_CALLBACK_ORIGIN=//p' "$$cfg"); oid=$$(sed -n 's/^OEM1_PARTNER_INTAKE_DISABLED=//p' "$$cfg"); vsw=$$(sed -n 's/^VSS_UNITS_SWITCH_MS=//p' "$$cfg"); gwp=$$(sed -n 's/^GEOFENCES_WRITE_POLICY=//p' "$$cfg" 2>/dev/null); if [ -z "$$gwp" ]; then gwp=false; elif [ "$$gwp" != true ] && [ "$$gwp" != false ]; then gwp=invalid; fi; flags="$$flags -c geofencesWritePolicy=$$gwp"; if [ -n "$$db" ]; then flags="$$flags -c dmsEventBusName=$$db"; fi; if [ -n "$$da" ]; then flags="$$flags -c dmsApiEndpoint=$$da"; fi; if [ -n "$$aa" ]; then flags="$$flags -c avxApiEndpoint=$$aa"; fi; if [ -n "$$dco" ]; then flags="$$flags -c dmsUiCallbackOrigin=$$dco"; fi; if [ -n "$$csco" ]; then flags="$$flags -c connectedServicesUiCallbackOrigin=$$csco"; fi; if [ -n "$$oid" ]; then flags="$$flags -c oem1PartnerIntakeDisabled=$$oid"; fi; if [ -n "$$vsw" ]; then flags="$$flags -c vssUnitsSwitchMs=$$vsw"; fi; aal=$$(sed -n 's/^API_ACCESS_LOGS=//p' "$$cfg"); if [ -n "$$aal" ]; then flags="$$flags -c apiAccessLogs=$$aal"; fi; sor=$$(sed -n 's/^CMS_STAGE_OWNER_REGION=//p' "$$cfg"); if [ -n "$$sor" ]; then flags="$$flags -c stageOwnerRegion=$$sor"; fi; if [ "$(DEPLOYMENT_STAGE)" = "staging" ]; then flags="$$flags -c cms.allow_unauth_map_auth=true"; elif [ "$(DEPLOYMENT_STAGE)" = "prod" ]; then flags="$$flags -c cms.allow_unauth_map_auth=true"; fi; echo $$flags)

.PHONY: init shared-check
init: ## Initialise the shared/ submodule (once per clone or worktree)
	$(MAKE) -C .. init

shared-check: ## Fail unless shared/ is the pinned submodule checkout
	@$(PYTHON) shared_guard.py

# Spec 2026-12-17-platform-core-modules D7: read every declared extension key and synth-time core key from SSM into
# cdk.out/platform-context.<stage>.<region>.json (never committed; CmsPlatform refuses a file over an hour old).
# Synth and deploy targets gain it as a prerequisite in G3, when the first stack reads the file.
.PHONY: platform-context refuse-test-templates
platform-context: shared-check ## Write cdk.out/platform-context.<stage>.<region>.json from SSM
	$(PYTHON) ../shared/tools/platform_context.py write --stage $(DEPLOYMENT_STAGE) --region $(AWS_REGION) --out-dir cdk.out $(if $(AWS_PROFILE),--profile $(AWS_PROFILE))

refuse-test-templates: ## Fail if any template in cdk.out was built with test platform context
	$(PYTHON) ../shared/tools/platform_context.py refuse-test-templates --cdk-out cdk.out

help: ## Show this help message
	@echo "$(BLUE)🚀 CMS Simplified Deployment$(NC)"
	@echo "============================="
	@echo ""
	@echo "$(GREEN)🎯 Deployment Phases:$(NC)"
	@echo "  make deploy-all          - Deploy everything (excludes demo data seeding)"
	@echo ""
	@echo "$(GREEN)  Grouped phases (deploy-all runs these in order):$(NC)"
	@echo "    make phase-foundation  - msk + storage + iot + ui + campaign-status + data-processing + ui-analytics + telemetry-integration"
	@echo "    make phase-streaming   - flink + fleetwise (order matters)"
	@echo "    make phase-seeds       - signal/event catalog + fleet-enrollment + models (DRAFT→rows→publish→ACTIVE) + template/campaign rows"
	@echo "    make phase5            - Configure + start Flink apps"
	@echo "    make phase-services    - simulation + commands + ws-fanout"
	@echo "    make phase-finish      - eval-user (staging) + runtime config + demo personas + first-run fleet (3 cars for FleetManager@example.com)"
	@echo "    make phase-staging-demo-data - drivers (staging-deploy only; not prod)"
	@echo ""
	@echo "$(GREEN)  Individual stacks:$(NC)"
	@echo "    make phase1            - Storage + IoT + UI (pulls in MSK transitively)"
	@echo "    make data-processing   - Signal Catalog + Transform Manifests (after phase1; this stack only)"
	@echo "    make phase3            - VPC + MSK + Redis (subset of phase1)"
	@echo "    make phase3b           - Telemetry Integration (IoT → MSK rule + VPC destination)"
	@echo "    make phase4            - Flink Apps (build JAR + deploy)"
	@echo "    make phase5            - Flink Configuration (MSK bootstrap + IAM auth + start)"
	@echo "    make phase6            - Pipeline Configuration"
	@echo "    make deploy-fleetwise  - FleetWise Integration (FWE rules + VPC endpoints)"
	@echo "    make deploy-campaign-status - Per-car campaign status table (read by data-processing, written by campaign sync)"
	@echo "    make deploy-device-policy-check - Daily device policy check + alarm (owner Region; optional DEVICE_POLICY_ALARM_EMAIL)"
	@echo "    make deploy-simulation - Simulation Service (published image — no builder; SIM_IMAGE_MODE=asset builds locally)"
	@echo "    make publish-public-ecr - [release] Build+push sim images to public ECR (VERSION=vX.Y.Z)"
	@echo "    make deploy-commands   - Remote Commands (Lambda + API GW + IoT Rule)"
	@echo "    make deploy-ws-fanout  - WebSocket Fanout (Docker, Kafka → WS bridge)"
	@echo ""
	@echo "$(GREEN)📊 Data Seeding:$(NC)"
	@echo "  $(BOLD)make bootstrap-demo$(NC)        - $(BOLD)ONE COMMAND$(NC): preflight + signal/event catalogs + FWE decoder/campaign + enhanced injector (trips/safety/maint/warranty/DTC/recalls/TCO/charging) + verification"
	@echo "                              Override: INJECT_DAYS=730, NUM_FLEETS=5, VEHICLES_PER_FLEET=10"
	@echo "  make preflight-demo        - Just run the preflight checks (doesn't seed anything)"
	@echo "  make verify-demo-data      - Just run the post-seed verification"
	@echo ""
	@echo "  make inject-everything     - Enhanced injector + FWE seeds (no preflight, no verify)"
	@echo "  make inject-derived-only   - Regenerate only charging + TCO"
	@echo "  make inject-warranty-only  - Regenerate only service-history + DTC"
	@echo ""
	@echo "  make seed-all-demo-data  - Granular (pre-injector workflow)"
	@echo "  make seed-drivers        - 75 drivers (CDL classes, safety scores, experience)"
	@echo "  make seed-fleet-enrollment - Fleet-vehicle assignments"
	@echo "  make seed-signal-catalog - CAN signals, GPS, ADAS metadata"
	@echo "  make seed-event-catalog  - Safety + maintenance event definitions"
	@echo "  make seed-vehicle-lifecycle - Purchase, depreciation, insurance, warranty, cost/mile"
	@echo "  make seed-trip-history   - Trip history from purchase date to now"
	@echo "  make seed-service-warranty - Service records + warranty claims + DTCs + PDFs"
	@echo ""
	@echo "  Options: HISTORY_YEARS=N (default: 2), DEPLOYMENT_STAGE=dev|prod, AWS_REGION=us-west-2"
	@echo ""
	@echo "$(GREEN)Optional:$(NC)"
	@echo "  make phase2              - Interactive historical data injection (trips + telemetry)"
	@echo "  make data-processing     - Signal Catalog + Transform Manifests (after phase1; this stack only)"
	@echo ""
	@echo "$(GREEN)Setup Commands:$(NC)"
	@echo "  make preflight-demo      - Check all prerequisites (Docker, AWS creds, tools)"
	@echo "  make install             - Install dependencies and setup environment"
	@echo "  make bootstrap           - Bootstrap CDK in the target account"
	@echo ""
	@echo "$(GREEN)🧪 Clean-deploy integration test:$(NC)"
	@echo "  make clean-deploy-test                  - Run end-to-end clean-deploy harness (default REGION=ap-northeast-1)"
	@echo "  make clean-deploy-test REGION=<code>    - Run against a specific AWS region"
	@echo ""
	@echo "$(GREEN)Profile Selection:$(NC)"
	@echo "  Current: AWS_PROFILE=$(AWS_PROFILE)"
	@echo "  Available: $(AWS_PROFILES)"
	@echo "  Usage: make phase1 AWS_PROFILE=my-profile"

deploy: ## Interactive deployment: asks for profile and stage, then deploys the deploy-all phases one at a time
	@echo "$(BLUE)🚀 CMS Interactive Deployment$(NC)"
	@echo "=============================="
	@echo ""
	@echo "$(GREEN)Available AWS Profiles:$(NC)"
	@echo "$(AWS_PROFILES)" | tr ' ' '\n' | nl -v0
	@echo ""
	@read -p "Select profile number (0 for default): " profile_choice; \
	case "$$profile_choice" in *[!0-9]*) echo "$(RED)❌ Invalid profile selection (a number)$(NC)"; exit 1 ;; esac; \
	if [ "$$profile_choice" = "0" ] || [ -z "$$profile_choice" ]; then \
		selected_profile="default"; \
	else \
		profile_index=$$(($$profile_choice + 1)); \
		selected_profile=$$(echo "$(AWS_PROFILES)" | tr ' ' '\n' | sed -n "$${profile_index}p"); \
	fi; \
	if [ -z "$$selected_profile" ]; then \
		echo "$(RED)❌ Invalid profile selection$(NC)"; \
		exit 1; \
	fi; \
	echo "$(GREEN)✅ Selected profile: $$selected_profile$(NC)"; \
	echo ""; \
	echo "$(GREEN)Deployment Stage Options:$(NC)"; \
	echo "1. dev (cms-dev-*)"; \
	echo "2. prod (cms-prod-*)"; \
	echo "3. $$selected_profile (cms-$$selected_profile-*)"; \
	echo "4. Custom stage name"; \
	echo ""; \
	read -p "Select deployment stage (1-4): " stage_choice; \
	case $$stage_choice in \
		1) selected_stage="dev" ;; \
		2) selected_stage="prod" ;; \
		3) selected_stage="$$selected_profile" ;; \
		4) read -p "Enter custom stage name: " selected_stage ;; \
		*) echo "$(RED)❌ Invalid stage selection$(NC)"; exit 1 ;; \
	esac; \
	if ! printf '%s' "$$selected_stage" | grep -Eq '^[a-z][a-z0-9]{0,7}$$'; then \
		echo "$(RED)❌ Invalid stage name '$$selected_stage': 1-8 lower-case letters and digits, starting with a letter$(NC)"; exit 1; \
	fi; \
	echo "$(GREEN)✅ Selected stage: $$selected_stage$(NC)"; \
	echo ""; \
	echo "$(GREEN)Deployment phases (in order; the same ones make deploy-all runs):$(NC)"; \
	echo "1. Foundation: MSK, storage, IoT, web console UI, campaign status, data processing, Fleet Intelligence analytics, telemetry integration"; \
	echo "2. Streaming: Flink and FleetWise integration"; \
	echo "3. Seeds: signal and event catalogs, vehicle models, campaign templates"; \
	echo "4. Services: simulation, commands, WebSocket fan-out"; \
	echo "5. Finish: runtime config, demo users, and a first-run fleet of 3 cars for FleetManager@example.com"; \
	echo "6. All phases without stopping (make deploy-all)"; \
	echo ""; \
	read -p "Start at phase (1-6): " deploy_choice; \
	echo ""; \
	phases="phase-foundation phase-streaming phase-seeds phase-services phase-finish"; stopped_at=""; \
	case $$deploy_choice in \
		6) echo "$(BLUE)🚀 Deploying all phases$(NC)"; \
		   $(MAKE) deploy-all AWS_PROFILE=$$selected_profile DEPLOYMENT_STAGE=$$selected_stage || exit 1 ;; \
		1|2|3|4|5) n=0; \
		   for phase in $$phases; do \
			n=$$((n + 1)); \
			[ $$n -lt $$deploy_choice ] && continue; \
			if [ $$n -gt $$deploy_choice ]; then \
				read -p "Deploy phase $$n ($$phase) next? [y/N]: " go; \
				case "$$go" in y|Y|yes|YES) ;; *) stopped_at=$$n; echo "$(YELLOW)Stopped before phase $$n. Run make deploy again and start at $$n to continue.$(NC)"; break ;; esac; \
			fi; \
			echo "$(BLUE)🚀 Phase $$n: $$phase$(NC)"; \
			$(MAKE) $$phase AWS_PROFILE=$$selected_profile DEPLOYMENT_STAGE=$$selected_stage || exit 1; \
		   done ;; \
		*) echo "$(RED)❌ Invalid phase selection$(NC)"; exit 1 ;; \
	esac; \
	echo ""; \
	if [ -n "$$stopped_at" ]; then echo "$(YELLOW)Deployed up to phase $$((stopped_at - 1)).$(NC)"; else echo "$(GREEN)🎉 Deployment completed!$(NC)"; fi; \
	$(MAKE) status AWS_PROFILE=$$selected_profile DEPLOYMENT_STAGE=$$selected_stage

install: ## Install dependencies and setup environment (PYTHON=python3.12 where python3 is older than 3.10)
	@echo "$(BLUE)📦 Installing dependencies...$(NC)"
	@$(PYTHON) -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' || { \
		echo "$(RED)❌ $(PYTHON) is older than Python 3.10 (the pinned CDK needs 3.10+); install python3.12 and run: make install PYTHON=python3.12 (rm -rf .venv first if an older one exists)$(NC)"; exit 1; }
	@$(PYTHON) -m venv .venv
	@. .venv/bin/activate && pip install -r requirements.txt
	@echo "$(GREEN)✅ Dependencies installed$(NC)"

bootstrap: ## Bootstrap CDK in current account
	@echo "$(BLUE)🔧 Bootstrapping CDK...$(NC)"
	@. .venv/bin/activate && \
	cdk bootstrap aws://$(shell aws sts get-caller-identity --query Account --output text)/$(AWS_REGION)
	@echo "$(GREEN)✅ CDK bootstrapped$(NC)"

check-bootstrap: ## Check if CDK is bootstrapped
	@echo "$(BLUE)🔍 Checking CDK bootstrap status in $(AWS_REGION)...$(NC)"
	@if ! aws ssm get-parameter --name /cdk-bootstrap/hnb659fds/version --region $(AWS_REGION) --profile $(AWS_PROFILE) >/dev/null 2>&1; then \
		echo "$(YELLOW)⚠️  CDK not bootstrapped in $(AWS_REGION). Running bootstrap...$(NC)"; \
		. .venv/bin/activate && \
		cdk bootstrap aws://$$(aws sts get-caller-identity --profile $(AWS_PROFILE) --query Account --output text)/$(AWS_REGION) --profile $(AWS_PROFILE); \
	else \
		echo "$(GREEN)✅ CDK already bootstrapped in $(AWS_REGION)$(NC)"; \
	fi

check-docker: ## Verify a container builder is available (docker, finch, or podman)
	@# CDK uses the executable named by $$CDK_DOCKER (default: 'docker') for image-asset
	@# builds. Accepts AWS-supported `finch` and community-tested `podman` as drop-ins.
	@# Reference: https://docs.aws.amazon.com/cdk/v2/guide/build-containers.html
	@# (verified against aws-cdk-lib v2.258.1 aws_ecr_assets README, 2026-06-15)
	@#
	@# Behavior:
	@#  1. If CDK_DOCKER is set explicitly → validate that exact executable is on PATH
	@#     and `<exe> info` succeeds. Hard-fail otherwise.
	@#  2. Else if `docker info` succeeds → use docker (CDK default; no env var needed).
	@#  3. Else if finch or podman is ready → fail with an explicit "set CDK_DOCKER=<x>"
	@#     message (CDK won't auto-pick a non-docker builder; opt-in by design).
	@#  4. Else → fail with install hints for all three.
	@if [ -n "$${CDK_DOCKER:-}" ]; then \
		if ! command -v "$$CDK_DOCKER" >/dev/null 2>&1; then \
			echo "$(RED)❌ CDK_DOCKER='$$CDK_DOCKER' but executable not on PATH.$(NC)"; \
			exit 1; \
		fi; \
		if ! "$$CDK_DOCKER" info >/dev/null 2>&1; then \
			echo "$(RED)❌ CDK_DOCKER='$$CDK_DOCKER' set, but '$$CDK_DOCKER info' failed.$(NC)"; \
			echo "$(YELLOW)   Start it (e.g. 'finch vm start', 'podman machine start', or 'open -a Docker') and retry.$(NC)"; \
			exit 1; \
		fi; \
		echo "$(GREEN)✅ Container builder '$$CDK_DOCKER' is ready (CDK_DOCKER override)$(NC)"; \
		exit 0; \
	fi; \
	if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then \
		echo "$(GREEN)✅ docker daemon is running (CDK default)$(NC)"; \
		exit 0; \
	fi; \
	for alt in finch podman; do \
		if command -v $$alt >/dev/null 2>&1 && $$alt info >/dev/null 2>&1; then \
			echo "$(YELLOW)⚠️  docker not available, but '$$alt' is ready.$(NC)"; \
			echo "$(YELLOW)   CDK defaults to 'docker' — opt in to '$$alt' explicitly:$(NC)"; \
			echo "    CDK_DOCKER=$$alt make $(MAKECMDGOALS)"; \
			if [ "$$alt" = "podman" ]; then \
				echo "$(YELLOW)   podman also requires DOCKER_HOST (see docs/DEPLOYMENT.md):$(NC)"; \
				echo "    export DOCKER_HOST=\$$(podman machine inspect --format 'unix://{{.ConnectionInfo.PodmanSocket.Path}}')"; \
			fi; \
			exit 1; \
		fi; \
	done; \
	echo "$(RED)❌ No container builder available (docker, finch, or podman).$(NC)"; \
	echo "$(YELLOW)Install one of:$(NC)"; \
	echo "  • Docker Desktop:        open -a Docker  (or 'colima start --vm-type vz' on Apple Silicon)"; \
	echo "  • Finch (rootless, AWS-supported, no Docker Desktop license):"; \
	echo "      brew install --cask finch && finch vm init && finch vm start"; \
	echo "      then: export CDK_DOCKER=finch"; \
	echo "  • Podman (rootless):"; \
	echo "      brew install podman && podman machine init && podman machine start"; \
	echo "      then: export CDK_DOCKER=podman"; \
	echo "      and:  export DOCKER_HOST=\$$(podman machine inspect --format 'unix://{{.ConnectionInfo.PodmanSocket.Path}}')"; \
	exit 1

build-ui: ## Build the React frontend application
	@echo "$(BLUE)🔨 Building React frontend...$(NC)"
	@# Gate substitution is tied to a SINGLE flag — `stagingGateKeyGroupId` — the
	@# same context key that controls the CloudFront TrustedKeyGroups. When the
	@# gate is off, `/error/403.html` is never routed to (CloudFront's 403 error
	@# response maps to /index.html) and the file serves no purpose. Shipping a
	@# substituted copy to the public bucket in that state exposes the real
	@# account ID + Secrets Manager ARN with no consumer — see
	@# issues/2026-09-15-gate-403-template-publishes-account-id-and-secret-arn/.
	@#
	@# One-flag re-imposition: set `stagingGateKeyGroupId` → substitution happens
	@# AND the file ships. Unset → no substitution, file is DELETED from build/
	@# so the CDK BucketDeployment prunes it from S3 on the next deploy.
	@STAGING_GATE_KEY_GROUP_ID=$$(python3 -c "import json,os; d=json.load(open('cdk.context.json')) if os.path.exists('cdk.context.json') else {}; print(d.get('stagingGateKeyGroupId',''))"); \
	if [ -n "$$STAGING_GATE_KEY_GROUP_ID" ]; then \
		CMS_GATE_BINDLE_ID=$$(python3 -c "import json,os; d=json.load(open('cdk.context.json')) if os.path.exists('cdk.context.json') else {}; print(d.get('cmsGateBindleId',''))"); \
		CMS_GATE_SECRET_ARN=$$(python3 -c "import json,os; d=json.load(open('cdk.context.json')) if os.path.exists('cdk.context.json') else {}; print(d.get('cmsGateSecretArn',''))"); \
	else \
		CMS_GATE_BINDLE_ID=""; \
		CMS_GATE_SECRET_ARN=""; \
		echo "$(YELLOW)  ↳ stagingGateKeyGroupId unset — gate substitution SKIPPED and build/error/403.html will be removed post-build.$(NC)"; \
	fi; \
	cd ../modules/cms_ui/source/frontend && yarn install && \
		CMS_GATE_BINDLE_ID="$$CMS_GATE_BINDLE_ID" \
		CMS_GATE_SECRET_ARN="$$CMS_GATE_SECRET_ARN" \
		yarn build
	@echo "$(GREEN)✅ Frontend build completed$(NC)"
	@# Per-developer profile configs (runtimeConfig.<name>.json, gitignored in
	@# public/, copied into build/ by Vite) must not ship: phase1's BucketDeployment
	@# published them on 2026-10-02 and 2026-11-07. ui_stack.py's FrontendDeployment
	@# also excludes them (FRONTEND_ASSET_EXCLUDE), and ui-quick-deploy runs the same
	@# find before its sync. runtimeConfig.json itself is kept by this find; the prune
	@# below drops it too when public/runtimeConfig.json is untracked (uploads write their own).
	@# See issues/2026-11-08-phase1-ships-per-developer-runtime-configs/.
	@# Top level only, like ui-quick-deploy's find (Vite copies public/ files there);
	@# the CDK exclude also drops nested copies.
	@echo "$(BLUE)🧹 Removing per-developer runtimeConfig.<name>.json files from build/ ...$(NC)"
	@find ../modules/cms_ui/source/frontend/build/ -maxdepth 1 -type f \
		-name 'runtimeConfig.*.json' ! -name 'runtimeConfig.json' -print -delete
	@# Any other file untracked in public/ (e.g. a scratch public/images/) is also
	@# copied by Vite; drop its build/ copy. Fails closed (exit 2) if git can't
	@# list the tracked set.
	@.venv/bin/python scripts/prune_untracked_public.py --frontend-dir ../modules/cms_ui/source/frontend
	@# Post-build gate-template disposition — three cases, all keyed on
	@# stagingGateKeyGroupId (the one-flag gate control):
	@#
	@#   1. gate ON  + bindleId present  → assert substitution worked (existing behavior)
	@#   2. gate ON  + bindleId absent   → operator misconfiguration; fail loud
	@#   3. gate OFF                     → DELETE build/error/403.html so it
	@#                                     cannot reach S3 via any deploy path.
	@#                                     Also mutation-verifies the guard's
	@#                                     complementary invariant: no file, no leak.
	@STAGING_GATE_KEY_GROUP_ID=$$(python3 -c "import json,os; d=json.load(open('cdk.context.json')) if os.path.exists('cdk.context.json') else {}; print(d.get('stagingGateKeyGroupId',''))"); \
	CMS_GATE_BINDLE_ID=$$(python3 -c "import json,os; d=json.load(open('cdk.context.json')) if os.path.exists('cdk.context.json') else {}; print(d.get('cmsGateBindleId',''))"); \
	BUILD_403=../modules/cms_ui/source/frontend/build/error/403.html; \
	if [ -z "$$STAGING_GATE_KEY_GROUP_ID" ]; then \
		if [ -f "$$BUILD_403" ]; then \
			rm -f "$$BUILD_403"; \
			echo "$(GREEN)✅ Removed $$BUILD_403 (stagingGateKeyGroupId unset — file has no consumer and must not ship).$(NC)"; \
		else \
			echo "$(GREEN)✅ $$BUILD_403 absent (stagingGateKeyGroupId unset — nothing to remove).$(NC)"; \
		fi; \
	elif [ -z "$$CMS_GATE_BINDLE_ID" ]; then \
		echo "$(RED)❌ FAIL: stagingGateKeyGroupId is set but cmsGateBindleId is absent from cdk.context.json.$(NC)"; \
		echo "   Gate is enabled at synth time but the 403 template will not carry the correct bindleId."; \
		echo "   Set cmsGateBindleId (and cmsGateSecretArn) in cdk.context.json, or unset stagingGateKeyGroupId to disable the gate."; \
		exit 1; \
	elif [ ! -f "$$BUILD_403" ]; then \
		echo "$(RED)❌ FAIL: build artifact $$BUILD_403 not found — cannot assert gate template.$(NC)"; \
		exit 1; \
	else \
		echo "$(BLUE)🔍 Asserting gate template in build artifact...$(NC)"; \
		if ! grep -qF "$$CMS_GATE_BINDLE_ID" "$$BUILD_403"; then \
			echo "$(RED)❌ FAIL: gate template does not contain the expected bindleId (redacted).$(NC)"; \
			echo "   Substitution may have failed. Check postbuild output above."; \
			exit 1; \
		fi; \
		echo "$(GREEN)✅ Gate template assertion PASSED (local build) — placeholder absent, bindleId present (redacted).$(NC)"; \
	fi

# GATE BINDLE ASSERTION — why there is no placeholder sentinel (2026-08-25)
# The negative check for '4nh4dosbuejyi3ljt6oa' was removed from both gate assertions.
# That string was believed to be a dummy: the 2026-08-04 spec's security-review calls it
# "the deliberately-fake source placeholder". It is not fake. It is the real bindleId of
# Aws-automfg-iss-connected, the SoftwareApp bindle that owns the
# staging CMS CloudFront Domain resource. Asserting it ABSENT
# forced substitution away from the only correct value, so CFS evaluated a bindle carrying
# no CloudFront Domain Permissions and denied every authorized colleague.
# The positive check — built artifact must contain $CMS_GATE_BINDLE_ID — is the real
# invariant and is sufficient, because it validates against configuration rather than
# against a guess about which literals are real.

ui-quick-deploy: ## Build UI + sync to S3 + invalidate CloudFront (~30s loop, no CDK)
	@# Fast path for UI-only changes. Bypasses CDK entirely.
	@# Gate vars: reads cmsGateBindleId + cmsGateSecretArn from cdk.context.json.
	@#   1. yarn build the frontend with gate-var substitution (~20-30s)
	@#   2. aws s3 sync to the existing FrontendBucket
	@#   3. CloudFront invalidation for /*
	@# Use this for label changes, component edits, mock-data tweaks.
	@# DO NOT use when:
	@#   - You changed runtimeConfig inputs (Cognito IDs, API endpoints) —
	@#     run `make regenerate-runtime-config` instead.
	@#   - You changed CDK constructs (auth, infra, S3 bucket policies) —
	@#     run `make staging-deploy` (full CDK).
	@#
	@# Prereqs:
	@#   - cms-$(DEPLOYMENT_STAGE)-ui stack must already be deployed.
	@#   - node_modules installed (`yarn` runs `yarn install` automatically).
	@#   - AWS credentials configured for the staging account.
	@#
	@# Pre-sync secret scan:
	@#   The recipe greps build/ for internal hostnames (awsi.aws.dev,
	@#   <internal-corp-domains>) and aborts
	@#   BEFORE shipping to S3 if any are found. Typical cause is a
	@#   polluted .env.local file getting Vite-baked into the bundle —
	@#   move dev-only vars to .env.development.local (Vite skips it
	@#   for `yarn build`).
	@#
	@# S3 sync notes:
	@#   - Per-developer profile files (runtimeConfig.<anything>.json
	@#     except runtimeConfig.json itself) are find-deleted from build/
	@#     BEFORE sync. Single-token names like runtimeConfig.dev.json
	@#     and double-tagged names like runtimeConfig.<profile>-CMS.json
	@#     are both caught by the wildcard. Only runtimeConfig.json
	@#     (the live runtime config managed by regenerate-runtime-config)
	@#     remains in S3 between syncs.
	@#   - --delete removes files in S3 that aren't in the local build/ tree.
	@#     With the find-delete cleanup above, no profile files exist in
	@#     the local build/ at sync time, so they get deleted from S3 too.
	@#     The --exclude 'runtimeConfig.json' preserves the live config in
	@#     S3 (otherwise sync would also delete it since it's not in build/).
	@echo "$(BLUE)⚡ Quick UI deploy → cms-$(DEPLOYMENT_STAGE)-ui in $(AWS_REGION)$(NC)"
	@# 1. Build
	@# Read CFS gate values from gitignored cdk.context.json — but ONLY when
	@# the gate is enabled (stagingGateKeyGroupId set). See build-ui for the
	@# one-flag doctrine and issues/2026-09-15-gate-403-template-publishes-
	@# account-id-and-secret-arn/ for the exposure this closes.
	@STAGING_GATE_KEY_GROUP_ID=$$(python3 -c "import json,os; d=json.load(open('cdk.context.json')) if os.path.exists('cdk.context.json') else {}; print(d.get('stagingGateKeyGroupId',''))"); \
	if [ -n "$$STAGING_GATE_KEY_GROUP_ID" ]; then \
		CMS_GATE_BINDLE_ID=$$(python3 -c "import json,os; d=json.load(open('cdk.context.json')) if os.path.exists('cdk.context.json') else {}; print(d.get('cmsGateBindleId',''))"); \
		CMS_GATE_SECRET_ARN=$$(python3 -c "import json,os; d=json.load(open('cdk.context.json')) if os.path.exists('cdk.context.json') else {}; print(d.get('cmsGateSecretArn',''))"); \
	else \
		CMS_GATE_BINDLE_ID=""; \
		CMS_GATE_SECRET_ARN=""; \
	fi; \
	cd ../modules/cms_ui/source/frontend && yarn install --silent && \
		CMS_GATE_BINDLE_ID="$$CMS_GATE_BINDLE_ID" \
		CMS_GATE_SECRET_ARN="$$CMS_GATE_SECRET_ARN" \
		yarn build
	@# Post-build disposition of the gate template — see build-ui for the
	@# doctrine. Gate OFF ⇒ delete build/error/403.html so `aws s3 sync --delete`
	@# removes any existing copy from the public bucket in the sync below.
	@STAGING_GATE_KEY_GROUP_ID=$$(python3 -c "import json,os; d=json.load(open('cdk.context.json')) if os.path.exists('cdk.context.json') else {}; print(d.get('stagingGateKeyGroupId',''))"); \
	BUILD_403=../modules/cms_ui/source/frontend/build/error/403.html; \
	if [ -z "$$STAGING_GATE_KEY_GROUP_ID" ]; then \
		if [ -f "$$BUILD_403" ]; then \
			rm -f "$$BUILD_403"; \
			echo "$(GREEN)✅ Removed $$BUILD_403 (stagingGateKeyGroupId unset — file has no consumer and must not ship).$(NC)"; \
		fi; \
	fi
	@# 2. Find the deployed FrontendBucket + CloudFront distribution from
	@#    the UI stack's resources (NOT outputs — outputs only expose URL,
	@#    not bucket name or distribution ID).
	@FRONTEND_BUCKET=$$(aws cloudformation list-stack-resources \
		--stack-name cms-$(DEPLOYMENT_STAGE)-ui \
		--profile $(AWS_PROFILE) --region $(AWS_REGION) \
		--query "StackResourceSummaries[?ResourceType=='AWS::S3::Bucket' && contains(LogicalResourceId, 'Frontend')].PhysicalResourceId" \
		--output text 2>/dev/null); \
	CF_DIST_ID=$$(aws cloudformation list-stack-resources \
		--stack-name cms-$(DEPLOYMENT_STAGE)-ui \
		--profile $(AWS_PROFILE) --region $(AWS_REGION) \
		--query "StackResourceSummaries[?ResourceType=='AWS::CloudFront::Distribution'].PhysicalResourceId" \
		--output text 2>/dev/null); \
	CF_URL=$$(aws cloudformation describe-stacks \
		--stack-name cms-$(DEPLOYMENT_STAGE)-ui \
		--profile $(AWS_PROFILE) --region $(AWS_REGION) \
		--query 'Stacks[0].Outputs[?OutputKey==`CloudFrontURL`].OutputValue' \
		--output text 2>/dev/null); \
	if [ -z "$$FRONTEND_BUCKET" ] || [ "$$FRONTEND_BUCKET" = "None" ]; then \
		echo "$(RED)❌ Could not find FrontendBucket in cms-$(DEPLOYMENT_STAGE)-ui stack.$(NC)"; \
		echo "   Deploy the UI stack first: $(BLUE)make staging-deploy$(NC)"; \
		exit 1; \
	fi; \
	if [ -z "$$CF_DIST_ID" ] || [ "$$CF_DIST_ID" = "None" ]; then \
		echo "$(RED)❌ Could not find CloudFront Distribution in cms-$(DEPLOYMENT_STAGE)-ui stack.$(NC)"; \
		exit 1; \
	fi; \
	echo "  Frontend bucket:  $$FRONTEND_BUCKET"; \
	echo "  CloudFront dist:  $$CF_DIST_ID"; \
	echo "  CloudFront URL:   $$CF_URL"; \
	echo ""; \
	if [ ! -d ../modules/cms_ui/source/frontend/build ]; then \
		echo "$(RED)❌ Build output not found at modules/cms_ui/source/frontend/build/$(NC)"; \
		echo "   The yarn build step above may have failed silently."; \
		exit 1; \
	fi; \
	echo "$(BLUE)🔍 Pre-sync secret scan of build/ ...$(NC)"; \
	LEAK=$$(grep -rE 'awsi\.aws\.dev|code\.amazon\.com|gitlab\.aws\.dev|slack\.com/archives' \
		../modules/cms_ui/source/frontend/build/ 2>/dev/null | head -3); \
	if [ -n "$$LEAK" ]; then \
		echo "$(RED)❌ Pre-sync scan found internal references in build/ — refusing to deploy.$(NC)"; \
		echo ""; \
		echo "$$LEAK" | head -3; \
		echo ""; \
		echo "$(YELLOW)Likely cause: a .env.local or .env.production.local file is baking$(NC)"; \
		echo "$(YELLOW)internal hostnames into the bundle. Move dev-only vars to$(NC)"; \
		echo "$(YELLOW).env.development.local (Vite skips it for production builds).$(NC)"; \
		exit 1; \
	fi; \
	echo "  (no internal-reference leaks found)"; \
	echo ""; \
	echo "$(BLUE)🔐 Running built-asset credential guard...$(NC)"; \
	DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) \
	.venv/bin/python scripts/assert_no_credential_in_assets.py \
		--asset-root ../modules/cms_ui/source/frontend/build \
		--stage "$(DEPLOYMENT_STAGE)" --region "$(AWS_REGION)" --profile "$(AWS_PROFILE)" --require-ui-stack \
	|| { echo "$(RED)❌ Built-asset credential guard FAILED — aborting deploy$(NC)"; exit 1; }; \
	echo ""; \
	echo "$(BLUE)🧹 Cleaning per-developer profile files from build/ ...$(NC)"; \
	find ../modules/cms_ui/source/frontend/build/ -maxdepth 1 \
		-type f -name 'runtimeConfig.*.json' \
		! -name 'runtimeConfig.json' \
		-delete 2>/dev/null; \
	.venv/bin/python scripts/prune_untracked_public.py \
		--frontend-dir ../modules/cms_ui/source/frontend \
	|| { echo "$(RED)❌ Pruning untracked public/ files from build/ FAILED — aborting deploy$(NC)"; exit 1; }; \
	echo ""; \
	echo "$(BLUE)📤 Syncing build/ → s3://$$FRONTEND_BUCKET/$(NC)"; \
	aws s3 sync ../modules/cms_ui/source/frontend/build/ \
		s3://$$FRONTEND_BUCKET/ \
		--delete \
		--exclude 'runtimeConfig.json' \
		--profile $(AWS_PROFILE) --region $(AWS_REGION); \
	echo ""; \
	echo "$(BLUE)🔄 Creating CloudFront invalidation (/* )...$(NC)"; \
	INV_ID=$$(aws cloudfront create-invalidation \
		--distribution-id $$CF_DIST_ID \
		--paths '/*' \
		--profile $(AWS_PROFILE) \
		--query 'Invalidation.Id' --output text); \
	echo "  Invalidation ID: $$INV_ID"; \
	echo ""; \
	echo "$(GREEN)✅ Quick UI deploy complete$(NC)"; \
	echo ""; \
	echo "$(YELLOW)Note: CloudFront invalidations propagate in 60-120 seconds.$(NC)"; \
	echo "      Hard-reload (Cmd+Shift+R) once propagated to bypass browser cache."; \
	echo ""; \
	echo "  $(BLUE)$$CF_URL$(NC)"; \
	echo ""; \
	CMS_GATE_BINDLE_ID=$$(python3 -c "import json,os; d=json.load(open('cdk.context.json')) if os.path.exists('cdk.context.json') else {}; print(d.get('cmsGateBindleId',''))"); \
	STAGING_GATE_KEY_GROUP_ID=$$(python3 -c "import json,os; d=json.load(open('cdk.context.json')) if os.path.exists('cdk.context.json') else {}; print(d.get('stagingGateKeyGroupId',''))"); \
	if [ -z "$$STAGING_GATE_KEY_GROUP_ID" ]; then \
		echo "$(BLUE)ℹ️  Gate assertion SKIPPED — stagingGateKeyGroupId unset (gate disabled).$(NC)"; \
		echo "   /error/403.html is not part of the deploy while the gate is off."; \
		echo ""; \
		echo "$(BLUE)🔍 Verifying /error/403.html is absent from the deployed bucket...$(NC)"; \
		GATE_TMP=$$(mktemp -t cms-gate-check) || exit 1; \
		trap 'rm -f "$$GATE_TMP"' EXIT HUP INT TERM; \
		GATE_HOST=$${CF_URL#https://}; GATE_HOST=$${GATE_HOST#http://}; \
		GATE_URL="https://$${GATE_HOST}/error/403.html?ts=$$(date +%s)"; \
		curl -s --max-time 15 "$$GATE_URL" -o "$$GATE_TMP" 2>/dev/null || true; \
		if grep -qE 'arn:aws:secretsmanager|CFSSigningKey' "$$GATE_TMP" 2>/dev/null; then \
			echo "$(RED)❌ FAIL: /error/403.html still returns a substituted body (contains ARN or CFSSigningKey).$(NC)"; \
			echo "   CloudFront may still be serving a cached copy; if the invalidation has not propagated,"; \
			echo "   re-check in 60-120s. If persistent, the S3 object was not deleted — run:"; \
			echo "     aws s3 rm s3://<frontend-bucket>/error/403.html --profile $(AWS_PROFILE) --region $(AWS_REGION)"; \
			rm -f "$$GATE_TMP"; \
			exit 1; \
		fi; \
		rm -f "$$GATE_TMP"; \
		echo "$(GREEN)✅ /error/403.html carries no ARN / CFSSigningKey (gate-off state verified).$(NC)"; \
	elif [ -z "$$CMS_GATE_BINDLE_ID" ]; then \
		echo "$(YELLOW)┌─────────────────────────────────────────────────────────────────┐$(NC)"; \
		echo "$(YELLOW)│  ⚠️  SKIP: gate-template assertion not run                        │$(NC)"; \
		echo "$(YELLOW)│  stagingGateKeyGroupId is set but cmsGateBindleId is absent.     │$(NC)"; \
		echo "$(YELLOW)│  Add cmsGateBindleId to deployment/cdk.context.json.             │$(NC)"; \
		echo "$(YELLOW)│  See the staging auth-gate runbook in docs/.                      │$(NC)"; \
		echo "$(YELLOW)└─────────────────────────────────────────────────────────────────┘$(NC)"; \
	else \
		echo "$(BLUE)⏳ Waiting for CloudFront invalidation $$INV_ID to complete (max 150s)...$(NC)"; \
		CF_WAIT_SECS=0; \
		CF_STATUS="InProgress"; \
		while [ "$$CF_STATUS" != "Completed" ] && [ "$$CF_WAIT_SECS" -lt 150 ]; do \
			sleep 10; \
			CF_WAIT_SECS=$$((CF_WAIT_SECS + 10)); \
			CF_STATUS=$$(aws cloudfront get-invalidation \
				--distribution-id $$CF_DIST_ID \
				--id $$INV_ID \
				--profile $(AWS_PROFILE) \
				--query 'Invalidation.Status' --output text 2>/dev/null); \
			echo "  [$$CF_WAIT_SECS s] Status: $$CF_STATUS"; \
		done; \
		if [ "$$CF_STATUS" != "Completed" ]; then \
			echo "$(YELLOW)⚠️  Invalidation did not complete within 150s — proceeding to curl check with cache-busting query string.$(NC)"; \
		fi; \
		echo "$(BLUE)🔍 Asserting gate template on deployed artifact...$(NC)"; \
		GATE_TMP=$$(mktemp -t cms-gate-check) || exit 1; \
		trap 'rm -f "$$GATE_TMP"' EXIT HUP INT TERM; \
		GATE_HOST=$${CF_URL#https://}; GATE_HOST=$${GATE_HOST#http://}; \
		GATE_URL="https://$${GATE_HOST}/error/403.html?ts=$$(date +%s)"; \
		curl -s --max-time 15 "$$GATE_URL" -o "$$GATE_TMP" 2>/dev/null || true; \
		if [ ! -s "$$GATE_TMP" ]; then \
			echo "$(RED)❌ FAIL: curl could not fetch $$GATE_URL (HTTP error or timeout).$(NC)"; \
			rm -f "$$GATE_TMP"; \
			exit 1; \
		fi; \
		if ! grep -qF "$$CMS_GATE_BINDLE_ID" "$$GATE_TMP"; then \
			rm -f "$$GATE_TMP"; \
			echo "$(RED)❌ FAIL: gate template does not contain the expected bindleId (redacted). Substitution may have failed.$(NC)"; \
			exit 1; \
		fi; \
		rm -f "$$GATE_TMP"; \
		echo "$(GREEN)✅ Gate template assertion PASSED — placeholder absent, bindleId present (redacted).$(NC)"; \
	fi
	@# runtimeConfig.json is excluded from the sync above, so a stale or incomplete
	@# served copy would survive this deploy unnoticed: check it last.
	@$(MAKE) verify-served-runtime-config AWS_PROFILE=$(AWS_PROFILE) AWS_REGION=$(AWS_REGION) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) REQUIRE_UI_STACK=1

infrastructure: check-bootstrap ## (Legacy) Redirects to MSK stack which now includes VPC + Redis
	@echo "$(YELLOW)⚠️  Infrastructure is now part of the MSK stack (single VPC architecture)$(NC)"
	@echo "$(BLUE)Run 'make phase3' to deploy VPC + MSK + Redis$(NC)"

data-processing: ## Data Processing Foundation, after Phase 1 (Signal Catalog, Transform Manifests)
	@.venv/bin/python scripts/vss_seed_guard.py --stage $(DEPLOYMENT_STAGE) --region $(AWS_REGION) --profile "$(AWS_PROFILE)"
	@echo "$(BLUE)📊 Data Processing Foundation (after Phase 1)$(NC)"
	@echo "Deploying: Signal Catalog, Transform Manifests, Data Source Configs"
	@# --exclusively (readiness R23, prompt 390 Q1): deploy only cms-<stage>-data-processing. Without it CDK also
	@# deployed its dependency cms-<stage>-ui (and msk) with this target's $(GUARD_CTX_FLAGS) only: no stage env, no
	@# Federate loader, no WAF/CS/provisioning context. The stack reads the ui stack's user-pool ARN and CS portal
	@# client id (/platform/<stage>/auth/*) unconditionally, so cms-<stage>-ui must exist first: run `make phase1` before this target (the
	@# upgrade guide's 5.2.3 then 5.2.4, the clean-region runbook, phase-foundation).
	@# Refuse early when it doesn't. Print aws's own error, so expired credentials or a wrong profile/Region don't read
	@# as "run phase1".
	@_dp_err=$$(mktemp); CMS_USER_POOL_ID=$$(aws cloudformation describe-stacks \
		--stack-name cms-$(DEPLOYMENT_STAGE)-ui --region $(AWS_REGION) --profile $(AWS_PROFILE) \
		--query "Stacks[0].Outputs[?OutputKey=='UserPoolId'].OutputValue" --output text 2>"$$_dp_err" \
		| tr -d '\n'); \
	if [ -z "$$CMS_USER_POOL_ID" ] || [ "$$CMS_USER_POOL_ID" = "None" ]; then \
		echo "$(RED)✗ cannot read cms-$(DEPLOYMENT_STAGE)-ui's UserPoolId output in $(AWS_REGION) (profile $(AWS_PROFILE)).$(NC)"; \
		if [ -s "$$_dp_err" ]; then echo "  aws: $$(head -c 400 "$$_dp_err")"; fi; \
		echo "$(RED)  data-processing deploys --exclusively and imports the ui stack's exports. If the stack doesn't exist,$(NC)"; \
		echo "$(RED)  run 'make phase1' first; otherwise check the credentials, profile and Region.$(NC)"; \
		rm -f "$$_dp_err"; exit 1; \
	fi; \
	rm -f "$$_dp_err"; \
	echo "$(GREEN)🔒 UI Cognito pool found ($$CMS_USER_POOL_ID) — data-processing API uses the Cognito authorizer$(NC)"; \
	set -a; [ -f config/$(DEPLOYMENT_STAGE).env ] && . config/$(DEPLOYMENT_STAGE).env; set +a; \
	. scripts/load-federate-creds.sh; \
	. .venv/bin/activate && \
	CDK_DEFAULT_ACCOUNT=$$(aws sts get-caller-identity --profile $(AWS_PROFILE) --query Account --output text) \
	CDK_DEFAULT_REGION=$(AWS_REGION) \
	DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) AWS_PROFILE=$(AWS_PROFILE) \
	CMS_USER_POOL_ID="$$CMS_USER_POOL_ID" \
	CMS_EXTRA_USER_POOL_IDS="$${CMS_EXTRA_USER_POOL_IDS:-}" \
	cdk deploy cms-$(DEPLOYMENT_STAGE)-data-processing --exclusively $(GUARD_CTX_FLAGS) --require-approval never --profile $(AWS_PROFILE)
	@echo "$(BLUE)📤 Seeding Signal Catalog from JSON...$(NC)"
	@# Field-preserving (issue 2026-12-09-signal-catalog-seed-strips-live-fields): existing event rows and
	@# attributes the snapshot lacks are kept. Preview: drop --apply (dry run is the script's default).
	@. .venv/bin/activate && \
	python3 scripts/seed_signal_catalog.py --stage $(DEPLOYMENT_STAGE) --region $(AWS_REGION) --profile $(AWS_PROFILE) --apply
	@echo "$(GREEN)✅ Data Processing Foundation deployed$(NC)"
	@echo "$(BLUE)📋 Data Processing Details:$(NC)"
	@CATALOG_TABLE=$$(aws cloudformation describe-stacks --stack-name cms-$(DEPLOYMENT_STAGE)-data-processing --query 'Stacks[0].Outputs[?OutputKey==`SignalCatalogTableName`].OutputValue' --output text --profile $(AWS_PROFILE) 2>/dev/null || echo "Not available"); \
	MANIFESTS_BUCKET=$$(aws cloudformation describe-stacks --stack-name cms-$(DEPLOYMENT_STAGE)-data-processing --query 'Stacks[0].Outputs[?OutputKey==`ManifestsBucketName`].OutputValue' --output text --profile $(AWS_PROFILE) 2>/dev/null || echo "Not available"); \
	AUTH_MODE=$$(aws cloudformation describe-stacks --stack-name cms-$(DEPLOYMENT_STAGE)-data-processing --query 'Stacks[0].Outputs[?OutputKey==`AuthorizationMode`].OutputValue' --output text --profile $(AWS_PROFILE) 2>/dev/null || echo "Unknown"); \
	echo "├── Signal Catalog Table: $$CATALOG_TABLE"; \
	echo "├── Manifests Bucket: $$MANIFESTS_BUCKET"; \
	echo "└── API authorization: $$AUTH_MODE"
	@echo "$(BLUE)🔄 Refreshing runtimeConfig.json with updated dataProcessingApiEndpoint$(NC)"
	@# runtimeConfig endpoint-race hardening (issue
	@# 2026-06-15-runtimeconfig-endpoint-race-hardening): if the UI stack was
	@# previously synthed before the data-processing stack existed, the
	@# baked-in dataProcessingApiEndpoint is "". Now that the data-processing
	@# stack is deployed, regenerate runtimeConfig from the current CFN
	@# outputs. Soft-fail because the data-processing stack itself succeeded;
	@# operators can re-run regenerate-runtime-config manually.
	@$(MAKE) regenerate-runtime-config AWS_PROFILE=$(AWS_PROFILE) AWS_REGION=$(AWS_REGION) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) \
		|| echo "$(YELLOW)⚠️  regenerate-runtime-config failed; run it manually to refresh dataProcessingApiEndpoint$(NC)"
	@$(MAKE) verify-served-runtime-config AWS_PROFILE=$(AWS_PROFILE) AWS_REGION=$(AWS_REGION) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE)

phase1: build-ui ## Phase 1: Fleet Manager Interface (IoT, Storage, UI, Lambda, Cognito, S3)
	@echo "$(BLUE)🚀 Phase 1: Fleet Manager Interface$(NC)"
	@echo "Deploying: IoT Core, DynamoDB, S3, Lambda, Cognito, CloudFront UI"
	@echo "$(YELLOW)⚠️  Checking for existing resources...$(NC)"
	# Tables are now managed by CloudFormation - skip cleanup
	@echo "$(GREEN)✅ Using CloudFormation-managed tables$(NC)"
	@# Demo-mode CDK context flags for staging only — H1 3775026's Pattern B+C
	@# turned `cms.allow_unauth_map_auth` and `cms.allow_self_signup` to
	@# default-false (correct for production). Staging is the demo
	@# environment, where:
	@#   - HERE Maps need anonymous Cognito Identity Pool creds (geo:*),
	@#     i.e. `cms.allow_unauth_map_auth=true`.
	@# `cms.allow_self_signup` was ALSO passed here until 2026-09-08, on the
	@# stated grounds that "Demo personas come from Cognito self-signup, so
	@# cms.allow_self_signup=true keeps the seed flow working." That was FALSE:
	@# there are zero `.sign_up(` calls in deployment/scripts/ — every
	@# user-creating path uses admin_create_user (seed_driver_users.py:543,673),
	@# which AllowAdminCreateUserOnly does not govern. The prod branch's comment
	@# below had it right all along.
	@# Removed because 2026-09-02-env-collapse made this staging-named deployment
	@# the PUBLIC PRODUCTION surface and dropped the pre-env-collapse SSO gate, so
	@# the flag
	@# opened unauthenticated SignUp on an internet-facing pool with none of the
	@# Phase B controls deployed. See
	@# issues/2026-09-08-public-prod-pool-permits-external-self-signup/.
	@# Do not reintroduce without re-reading that report: the guard that should
	@# have caught this (deployment/aspects/provisioning_guards.py) exempts
	@# `staging` by name and therefore cannot fire on this deployment.
	@# Without these flags, every staging UI redeploy strips the
	@# CognitoUnauthenticatedRole → HERE Maps render-failure → repeated
	@# operator surprise. See issues/2026-06-11-h1-3775026-cms-template-auth-gaps
	@# § "Pattern B/C demo opt-ins" + the recurring symptom on 2026-06-12.
	@# Prod deploys (DEPLOYMENT_STAGE=prod) force allow_unauth_map_auth=true
	@# (PO decision 2026-06-19: HERE Maps must always render in the prod demo;
	@# otherwise the UI redeploy strips CognitoUnauthenticatedRole + geo grants).
	@# allow_self_signup stays default-false for prod — demo users are
	@# admin-created via the seed script, so self-signup is unneeded + less secure.
	@# ── Phase A account-provisioning gate (spec 2026-08-07-cms-account-provisioning-model) ──
	@# CMS_ENABLE_INTERNAL_AUTO_PROVISIONING is translated below into the dotted CDK context
	@# key `cms.enable_internal_auto_provisioning`. Both halves of that indirection are
	@# forced: a CDK context key cannot be read from the shell environment, and the dotted
	@# key cannot live in config/<stage>.env because that file is SOURCED as shell (a dotted
	@# assignment is parsed as a command and fails the target). Same shape as
	@# STAGING_GATE_KEY_GROUP_ID -> -c stagingGateKeyGroupId.
	@# Without this translation the provisioning Lambda is never created and Phase A is
	@# inert regardless of the env file — found by security review 2026-08-10 (Suggestion 3).
	@# ── Built-asset credential guard (spec 2026-08-05-cms-demo-identity-model) ──
	@# Runs BEFORE cdk deploy ships the build/ tree to S3/CloudFront.
	@# Reads the stage's demo persona secret(s) from Secrets Manager and
	@# rejects any build that contains those values verbatim, or that has a
	@# demo-field value from runtimeConfig.json leaking into a JS asset.
	@# Fails closed on an unrecognised DEPLOYMENT_STAGE.
	@# This is the control that would have stopped the 2026-08-05
	@# demo-password bundle reaching the public prod distribution.
	@# ── NOTE ON COMMENT PLACEMENT (do not undo) ─────────────────────────────
	@# Every comment for the shell block below lives HERE, above it, because the
	@# block is ONE backslash-continued shell command from `DEMO_CTX_FLAGS=""`
	@# through `cdk deploy`. A `@#` line placed inside that continuation is passed
	@# to sh verbatim and breaks the target — sh chokes on the first `(` in the
	@# comment text. It ALSO silently splits the command in two, which strands
	@# DEMO_CTX_FLAGS / UI_DOMAIN_CTX_FLAGS / _dsg in a shell that has already
	@# exited by the time cdk deploy runs, so the deploy gets EMPTY context flags
	@# and the domain-alias guard aborts synth.
	@# Both failures were live at HEAD on 2026-08-11 (introduced 2026-08-10 by the
	@# very fix whose own notes recorded this gotcha). `make -n phase1 | sh -n` is
	@# the check that catches it; scripts/test_makefile_recipe_syntax.py runs it.
	@#
	@# The block also EXPORTS the provisioning env vars that ui_stack.py reads via
	@# os.environ (INTERNAL_IDP_PROVIDER_NAME, INTERNAL_AUTO_ASSIGN_GROUP,
	@# INTERNAL_ALLOWED_EMAIL_DOMAINS, EXTERNAL_SELF_SIGNUP_*). Until 2026-08-11 it
	@# did not, so `make phase1` aborted at synth on any stage with the Phase A gate
	@# on — while _require_internal_provisioning_config's error message told the
	@# operator to "deploy via the canonical Make target, which exports these". The
	@# only path that worked was a bare `cdk deploy` with the env file sourced, i.e.
	@# exactly the path that drops regenerate-runtime-config's demoPasswords pass.
	@# Adding a new os.environ read to ui_stack.py means adding it here too;
	@# test_makefile_recipe_syntax.py fails if the two drift.
	@DEMO_CTX_FLAGS=""; \
	if [ "$(DEPLOYMENT_STAGE)" = "staging" ]; then \
	    DEMO_CTX_FLAGS="-c cms.allow_unauth_map_auth=true"; \
	    echo "$(YELLOW)📺 Staging: passing demo CDK context flags ($$DEMO_CTX_FLAGS)$(NC)"; \
	elif [ "$(DEPLOYMENT_STAGE)" = "prod" ]; then \
	    DEMO_CTX_FLAGS="-c cms.allow_unauth_map_auth=true"; \
	    echo "$(YELLOW)📺 Prod: always-on HERE-Maps anon flag ($$DEMO_CTX_FLAGS); self-signup stays default-off (admin-create seeding)$(NC)"; \
	fi; \
	UI_DOMAIN_CTX_FLAGS=""; \
	_cfg=config/$(DEPLOYMENT_STAGE).env; \
	if [ -f "$$_cfg" ]; then \
	  _dom=$$(sed -n 's/^UI_CUSTOM_DOMAIN=//p' "$$_cfg"); \
	  _cert=$$(sed -n 's/^UI_CUSTOM_DOMAIN_CERT_ARN=//p' "$$_cfg"); \
	  _creg=$$(sed -n 's/^UI_CUSTOM_DOMAIN_REGION=//p' "$$_cfg"); \
	  _dns=$$(sed -n 's/^UI_CUSTOM_DOMAIN_MANAGE_DNS=//p' "$$_cfg"); \
	  _kg=$$(sed -n 's/^STAGING_GATE_KEY_GROUP_ID=//p' "$$_cfg"); \
	  _dsg=$$(sed -n 's/^DRIVER_SELF_GUARD_ENABLED=//p' "$$_cfg"); \
	  _cpu=$$(sed -n 's/^CONNECTIVITY_PLATFORM_URL=//p' "$$_cfg"); \
	  _vsw=$$(sed -n 's/^VSS_UNITS_SWITCH_MS=//p' "$$_cfg"); \
	  _gwp=$$(sed -n 's/^GEOFENCES_WRITE_POLICY=//p' "$$_cfg"); \
	  _eiap=$$(sed -n 's/^CMS_ENABLE_INTERNAL_AUTO_PROVISIONING=//p' "$$_cfg"); \
	  _eess=$$(sed -n 's/^CMS_ENABLE_EXTERNAL_SELF_SIGNUP=//p' "$$_cfg"); \
	  _waf=$$(sed -n 's/^WAF_WEB_ACL_ARN=//p' "$$_cfg"); \
	  _iidp=$$(sed -n 's/^INTERNAL_IDP_PROVIDER_NAME=//p' "$$_cfg"); \
	  _iaag=$$(sed -n 's/^INTERNAL_AUTO_ASSIGN_GROUP=//p' "$$_cfg"); \
	  _iaed=$$(sed -n 's/^INTERNAL_ALLOWED_EMAIL_DOMAINS=//p' "$$_cfg"); \
	  _essg=$$(sed -n 's/^EXTERNAL_SELF_SIGNUP_GROUP=//p' "$$_cfg"); \
	  _essf=$$(sed -n 's/^EXTERNAL_SELF_SIGNUP_FLEET_IDS=//p' "$$_cfg"); \
	  _askc=$$(sed -n 's/^AUTO_ASSIGN_SKIP_CLIENT_IDS=//p' "$$_cfg"); \
	  _cxi=$$(sed -n 's/^CLIENT_EXTRA_IDPS=//p' "$$_cfg"); \
	  _cdp=$$(sed -n 's/^COGNITO_DOMAIN_PREFIX=//p' "$$_cfg"); \
	  _fed_secret=$$(sed -n 's/^FEDERATE_OIDC_SECRET_ID=//p' "$$_cfg"); \
	  _csep=$$(sed -n 's/^CS_PRODUCER_API_ENDPOINT=//p' "$$_cfg"); \
	  _cssid=$$(sed -n 's/^CS_SUBSCRIPTION_ID=//p' "$$_cfg"); \
	  _dfe=$$(sed -n 's/^DEVICE_FARM_ENABLED=//p' "$$_cfg"); \
	  _dfpa=$$(sed -n 's/^DEVICE_FARM_PROJECT_ARN=//p' "$$_cfg"); \
	  _dfda=$$(sed -n 's/^DEVICE_FARM_DEVICE_ARN=//p' "$$_cfg"); \
	  _dfib=$$(sed -n 's/^DEVICE_FARM_IPA_S3_BUCKET=//p' "$$_cfg"); \
	  _dfik=$$(sed -n 's/^DEVICE_FARM_IPA_S3_KEY=//p' "$$_cfg"); \
	  _dfiu=$$(sed -n 's/^DEVICE_FARM_IPA_UPLOAD_ARN=//p' "$$_cfg"); \
	  if [ -n "$$_fed_secret" ]; then \
	    _fed_meta=$$(aws secretsmanager get-secret-value --secret-id "$$_fed_secret" --region $(AWS_REGION) --profile $(AWS_PROFILE) --query '{s:SecretString,v:VersionId}' --output json 2>/dev/null | python3 -c "import json,sys; d=json.load(sys.stdin); s=json.loads(d['s']); ok=bool(s.get('client_id') and s.get('client_secret') and d.get('v')); ok or sys.exit(1); print(s['client_id']); print(s.get('oidc_issuer','')); print(d['v'])" 2>/dev/null); \
	    _fcid=$$(printf '%s\n' "$$_fed_meta" | sed -n 1p); \
	    _fiss=$$(printf '%s\n' "$$_fed_meta" | sed -n 2p); \
	    _fver=$$(printf '%s\n' "$$_fed_meta" | sed -n 3p); \
	    if [ -n "$$_fcid" ] && [ -n "$$_fver" ]; then \
	      echo "$(YELLOW)🔐 cms-$(DEPLOYMENT_STAGE)-ui: Federate OIDC client $$_fcid from $$_fed_secret, secret version $$_fver (the template carries a reference, not the secret)$(NC)"; \
	    else \
	      echo "$(RED)✗ cms-$(DEPLOYMENT_STAGE)-ui: FEDERATE_OIDC_SECRET_ID=$$_fed_secret set but unreadable, or missing client_id/client_secret.$(NC)"; \
	      echo "$(RED)  Refusing to deploy: ui_stack.py deletes the AmazonFederate IdP when the$(NC)"; \
	      echo "$(RED)  credentials are absent, which is issue 2026-08-11-prod-federate-client-config-reset.$(NC)"; \
	      exit 1; \
	    fi; \
	  fi; \
	  if [ -n "$$_dom" ] && [ -n "$$_cert" ]; then UI_DOMAIN_CTX_FLAGS="-c uiCustomDomain=$$_dom -c uiCustomDomainCertArn=$$_cert -c uiCustomDomainRegion=$${_creg:-$(AWS_REGION)} -c uiCustomDomainManageDns=$${_dns:-false}"; fi; \
	  if [ -n "$$_kg" ]; then UI_DOMAIN_CTX_FLAGS="$$UI_DOMAIN_CTX_FLAGS -c stagingGateKeyGroupId=$$_kg"; fi; \
	  if [ -n "$$_eiap" ]; then UI_DOMAIN_CTX_FLAGS="$$UI_DOMAIN_CTX_FLAGS -c cms.enable_internal_auto_provisioning=$$_eiap"; echo "$(YELLOW)🔑 cms-$(DEPLOYMENT_STAGE)-ui: internal auto-provisioning gate = $$_eiap$(NC)"; fi; \
	  if [ -n "$$_eess" ]; then UI_DOMAIN_CTX_FLAGS="$$UI_DOMAIN_CTX_FLAGS -c cms.enable_external_self_signup=$$_eess"; echo "$(YELLOW)🔑 cms-$(DEPLOYMENT_STAGE)-ui: EXTERNAL self-signup gate = $$_eess$(NC)"; fi; \
	  if [ -n "$$_waf" ]; then UI_DOMAIN_CTX_FLAGS="$$UI_DOMAIN_CTX_FLAGS -c wafWebAclArn=$$_waf"; echo "$(YELLOW)🛡  cms-$(DEPLOYMENT_STAGE)-ui: WAF WebACL will be attached$(NC)"; else echo "$(YELLOW)⚠  cms-$(DEPLOYMENT_STAGE)-ui: WAF_WEB_ACL_ARN unset — NO WAF will be attached$(NC)"; fi; \
	  if [ -n "$$_cpu" ]; then UI_DOMAIN_CTX_FLAGS="$$UI_DOMAIN_CTX_FLAGS -c connectivityPlatformUrl=$$_cpu"; echo "$(YELLOW)🔗 cms-$(DEPLOYMENT_STAGE)-ui: connectivity platform URL threaded$(NC)"; else echo "$(YELLOW)⚠  cms-$(DEPLOYMENT_STAGE)-ui: CONNECTIVITY_PLATFORM_URL unset — the vehicle Connectivity panel is hidden$(NC)"; fi; \
	  if [ -n "$$_vsw" ]; then UI_DOMAIN_CTX_FLAGS="$$UI_DOMAIN_CTX_FLAGS -c vssUnitsSwitchMs=$$_vsw"; echo "$(YELLOW)🕓 cms-$(DEPLOYMENT_STAGE)-ui: main_api VSS_UNITS_SWITCH_MS=$$_vsw (values written before it are old units, VSS 6.1 D7 step 4)$(NC)"; fi; \
	  if [ -n "$$UI_DOMAIN_CTX_FLAGS" ]; then echo "$(YELLOW)🔗 cms-$(DEPLOYMENT_STAGE)-ui: re-applying custom-domain/gate context from $$_cfg$(NC)"; fi; \
	  if [ -n "$$_csep" ]; then CS_CTX_FLAGS="$$CS_CTX_FLAGS -c csProducerApiEndpoint=$$_csep"; echo "$(YELLOW)ð¡ cms-$(DEPLOYMENT_STAGE)-ui: Connected Services producer endpoint threaded$(NC)"; else echo "$(YELLOW)â   cms-$(DEPLOYMENT_STAGE)-ui: CS_PRODUCER_API_ENDPOINT unset â the Connected Services routes will 502 config_missing$(NC)"; fi; \
	  if [ -n "$$_cssid" ]; then CS_CTX_FLAGS="$$CS_CTX_FLAGS -c csSubscriptionId=$$_cssid"; else echo "$(YELLOW)â   cms-$(DEPLOYMENT_STAGE)-ui: CS_SUBSCRIPTION_ID unset â the Connected Services routes will 502 config_missing$(NC)"; fi; \
	  DF_CTX_FLAGS=""; \
	  if [ -n "$$_dfe" ]; then DF_CTX_FLAGS="$$DF_CTX_FLAGS -c deviceFarmEnabled=$$_dfe"; fi; \
	  if [ -n "$$_dfpa" ]; then DF_CTX_FLAGS="$$DF_CTX_FLAGS -c deviceFarmProjectArn=$$_dfpa"; fi; \
	  if [ -n "$$_dfda" ]; then DF_CTX_FLAGS="$$DF_CTX_FLAGS -c deviceFarmDeviceArn=$$_dfda"; fi; \
	  if [ -n "$$_dfib" ]; then DF_CTX_FLAGS="$$DF_CTX_FLAGS -c deviceFarmIpaBucket=$$_dfib"; fi; \
	  if [ -n "$$_dfik" ]; then DF_CTX_FLAGS="$$DF_CTX_FLAGS -c deviceFarmIpaKey=$$_dfik"; fi; \
	  if [ -n "$$_dfiu" ]; then DF_CTX_FLAGS="$$DF_CTX_FLAGS -c deviceFarmIpaUploadArn=$$_dfiu"; fi; \
	  if [ -n "$$DF_CTX_FLAGS" ]; then echo "$(YELLOW)Device Farm iOS viewer context threaded ($$DF_CTX_FLAGS)$(NC)"; else echo "$(YELLOW)DEVICE_FARM_* unset -- /api/v1/device-farm/* routes will 503 (feature off)$(NC)"; fi; \
	fi; \
	echo "$(BLUE)🔐 Running built-asset credential guard...$(NC)"; \
	BUILD_ROOT=../modules/cms_ui/source/frontend/build; \
	if [ -d "$$BUILD_ROOT" ]; then \
		DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) \
		.venv/bin/python scripts/assert_no_credential_in_assets.py \
			--asset-root "$$BUILD_ROOT" \
			--stage "$(DEPLOYMENT_STAGE)" --region "$(AWS_REGION)" --profile "$(AWS_PROFILE)" \
		|| { echo "$(RED)❌ Built-asset credential guard FAILED — aborting deploy$(NC)"; exit 1; }; \
	else \
		echo "$(YELLOW)⚠️  build/ not found — skipping credential guard (build-ui may not have run)$(NC)"; \
	fi; \
	if [ -z "$$_gwp" ]; then _gwp=false; elif [ "$$_gwp" != true ] && [ "$$_gwp" != false ]; then _gwp=invalid; fi; GF_CTX_FLAGS="-c geofencesWritePolicy=$$_gwp"; echo "$(YELLOW)🔒 cms-$(DEPLOYMENT_STAGE)-storage: geofences write policy = $$_gwp (GEOFENCES_WRITE_POLICY, S15)$(NC)"; \
	. .venv/bin/activate && \
	CDK_DEFAULT_ACCOUNT=$$(aws sts get-caller-identity --profile $(AWS_PROFILE) --query Account --output text) \
	CDK_DEFAULT_REGION=$(AWS_REGION) \
	DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) AWS_PROFILE=$(AWS_PROFILE) \
	DRIVER_SELF_GUARD_ENABLED=$${_dsg:-$${DRIVER_SELF_GUARD_ENABLED:-false}} \
	INTERNAL_IDP_PROVIDER_NAME="$$_iidp" \
	INTERNAL_AUTO_ASSIGN_GROUP="$$_iaag" \
	INTERNAL_ALLOWED_EMAIL_DOMAINS="$$_iaed" \
	EXTERNAL_SELF_SIGNUP_GROUP="$$_essg" \
	EXTERNAL_SELF_SIGNUP_FLEET_IDS="$$_essf" \
	AUTO_ASSIGN_SKIP_CLIENT_IDS="$$_askc" \
	CLIENT_EXTRA_IDPS="$$_cxi" \
	COGNITO_DOMAIN_PREFIX="$$_cdp" \
	FEDERATE_CLIENT_ID="$$_fcid" \
	FEDERATE_CLIENT_SECRET= \
	FEDERATE_OIDC_SECRET_ID="$$_fed_secret" \
	FEDERATE_OIDC_SECRET_VERSION_ID="$$_fver" \
	FEDERATE_ISSUER="$$_fiss" \
	cdk deploy cms-$(DEPLOYMENT_STAGE)-storage cms-$(DEPLOYMENT_STAGE)-iot cms-$(DEPLOYMENT_STAGE)-ui $$DEMO_CTX_FLAGS $$UI_DOMAIN_CTX_FLAGS $$CS_CTX_FLAGS $$DF_CTX_FLAGS $$GF_CTX_FLAGS $(GUARD_CTX_FLAGS) --require-approval never --profile $(AWS_PROFILE)
	@echo "$(BLUE)🔄 Refreshing runtimeConfig.json with latest sibling-stack endpoints$(NC)"
	@# runtimeConfig endpoint-race hardening (issue
	@# 2026-06-15-runtimeconfig-endpoint-race-hardening): the UI stack bakes
	@# runtimeConfig.json at synth time via _lookup_stack_output (synchronous
	@# describe-stacks). On the first deploy of a region, sibling stacks
	@# (data-processing, simulation, commands, bedrock-agents) usually do not
	@# exist yet, so each lookup returns "" and the empty value ships to S3.
	@# Re-running regenerate-runtime-config here closes the gap on subsequent
	@# phase1 invocations (when siblings exist) and is a no-op refresh on the
	@# very first deploy. Soft-fail because phase1 itself already succeeded.
	@$(MAKE) regenerate-runtime-config AWS_PROFILE=$(AWS_PROFILE) AWS_REGION=$(AWS_REGION) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) \
		|| echo "$(YELLOW)⚠️  regenerate-runtime-config failed; run it manually after siblings deploy$(NC)"
	@$(MAKE) verify-served-runtime-config AWS_PROFILE=$(AWS_PROFILE) AWS_REGION=$(AWS_REGION) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) REQUIRE_UI_STACK=1
	@echo "$(GREEN)✅ Phase 1 Complete: Fleet Manager Interface deployed$(NC)"

phase2: ## Phase 2: Fleet Management Interface (historical data injection)
	@echo "$(BLUE)🚀 Phase 2: Fleet Management Interface$(NC)"
	@echo "Setting up historical data injection with interactive configuration"
	@cd scripts && python3 setup_historical_data.py
	@echo "$(GREEN)✅ Phase 2 Complete: Historical data injection ready$(NC)"

phase3: ## Phase 3: Telemetry Pipeline 1 (MSK)
	@echo "$(BLUE)🚀 Phase 3: Telemetry Pipeline 1 (MSK)$(NC)"
	@echo "Deploying MSK cluster with VPC, security groups, and customer-managed KMS key for SCRAM secrets"
	@. .venv/bin/activate && \
	CDK_DEFAULT_ACCOUNT=$$(aws sts get-caller-identity --profile $(AWS_PROFILE) --query Account --output text) \
	CDK_DEFAULT_REGION=$(AWS_REGION) \
	DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) AWS_PROFILE=$(AWS_PROFILE) \
	cdk deploy cms-$(DEPLOYMENT_STAGE)-msk --exclusively $(GUARD_CTX_FLAGS) --require-approval never --profile $(AWS_PROFILE)
	@echo "$(GREEN)✅ Phase 3 Complete: MSK cluster deployed$(NC)"

phase3b: ## Phase 3b: Configure MSK for IoT Integration
	@echo "$(BLUE)🚀 Phase 3b: Configure MSK for IoT Integration$(NC)"
	@echo "Deploying telemetry integration stack (VPC destination + IoT rule)"
	@$(MAKE) configure-msk AWS_PROFILE=$(AWS_PROFILE) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE)
	@# Stage env file + load-federate-creds.sh in the cdk shell, as phase4: `cdk deploy X` synths the whole
	@# app, and the ui-stack provisioning guard fails synth when AmazonFederate is trusted but its creds are
	@# absent (v0.6.1 S10, found by p456). Pinned by scripts/tests/test_makefile_phase3b.py.
	@set -a; [ -f config/$(DEPLOYMENT_STAGE).env ] && . config/$(DEPLOYMENT_STAGE).env; set +a; \
	. scripts/load-federate-creds.sh; \
	. .venv/bin/activate && \
	CDK_DEFAULT_ACCOUNT=$$(aws sts get-caller-identity --profile $(AWS_PROFILE) --query Account --output text) \
	CDK_DEFAULT_REGION=$(AWS_REGION) \
	DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) AWS_PROFILE=$(AWS_PROFILE) \
	DEPLOY_TELEMETRY_INTEGRATION=true \
	cdk deploy cms-$(DEPLOYMENT_STAGE)-telemetry-integration --exclusively $(GUARD_CTX_FLAGS) --require-approval never --profile $(AWS_PROFILE)
	@echo "$(GREEN)✅ Phase 3b Complete: MSK configured with telemetry integration stack$(NC)"

phase4: ## Phase 4: Telemetry Pipeline 3 (Flink Deployment)
	@echo "$(BLUE)🚀 Phase 4: Telemetry Pipeline 3 (Flink Deployment)$(NC)"
	@echo "Deploying Flink applications for real-time telemetry processing"
	@# load-federate-creds.sh: the whole app synthesises, and the provisioning
	@# guard fails synth when AmazonFederate is trusted but its creds are absent
	@# (same fix as deploy-simulation / deploy-commands). `--exclusively`: the
	@# Flink stack takes storage and MSK as dependencies, so without it this
	@# deploy also redeploys those stacks. issues/2026-10-01-cms-ig-capture-defects/
	@echo "$(BLUE)Building Flink JAR...$(NC)"
	@cd ../modules/flink && ./build.sh
	@echo "$(BLUE)Resolving MSK bootstrap servers (IAM auth, port 9098) + Redis endpoint...$(NC)"
	@set -a; [ -f config/$(DEPLOYMENT_STAGE).env ] && . config/$(DEPLOYMENT_STAGE).env; set +a; \
	MSK_CLUSTER_ARN=$$(aws cloudformation describe-stacks --stack-name cms-$(DEPLOYMENT_STAGE)-msk --query 'Stacks[0].Outputs[?OutputKey==`MSKClusterArn`].OutputValue' --output text --profile $(AWS_PROFILE) 2>/dev/null); \
	BOOTSTRAP_SERVERS=$$(aws kafka get-bootstrap-brokers --cluster-arn $$MSK_CLUSTER_ARN --query 'BootstrapBrokerStringSaslIam' --output text --profile $(AWS_PROFILE) 2>/dev/null); \
	REDIS_ENDPOINT=$$(aws cloudformation describe-stacks --stack-name cms-$(DEPLOYMENT_STAGE)-msk --query 'Stacks[0].Outputs[?OutputKey==`RedisEndpoint`].OutputValue' --output text --profile $(AWS_PROFILE) 2>/dev/null); \
	export BOOTSTRAP_SERVERS=$$BOOTSTRAP_SERVERS; \
	export REDIS_ENDPOINT=$$REDIS_ENDPOINT; \
	echo "$(BLUE)Deploying Flink stack with BOOTSTRAP_SERVERS=$$BOOTSTRAP_SERVERS$(NC)"; \
	. scripts/load-federate-creds.sh; \
	. .venv/bin/activate && \
	CDK_DEFAULT_ACCOUNT=$$(aws sts get-caller-identity --profile $(AWS_PROFILE) --query Account --output text) \
	CDK_DEFAULT_REGION=$(AWS_REGION) \
	DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) AWS_PROFILE=$(AWS_PROFILE) \
	bash scripts/cdk_deploy_flink_checked.sh --check-stack cms-$(DEPLOYMENT_STAGE)-flink -- cms-$(DEPLOYMENT_STAGE)-flink --exclusively $(GUARD_CTX_FLAGS) --require-approval never --profile $(AWS_PROFILE)
	@echo "$(BLUE)Validating Flink deployment...$(NC)"
	@$(MAKE) validate-flink-deployment AWS_PROFILE=$(AWS_PROFILE) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE)
	@echo "$(YELLOW)⚠️  Flink applications deployed but need JAR files to be functional$(NC)"
	@echo "$(GREEN)✅ Phase 4 Complete: Flink infrastructure deployed$(NC)"

deploy-campaign-status: ## Deploy the per-car campaign status table stack (cms-{stage}-campaign-status)
	@echo "$(BLUE)📋 Deploying Campaign Status Stack$(NC)"
	@# Table cms-{stage}-vehicle-campaign-status: the data-processing API reads it (GET /campaigns?name= and
	@# ?vehicle= answer 503 without it) and campaign sync (fleetwise stack) writes it, but no stack depends on
	@# it, so nothing else deploys it. phase-foundation runs this before data-processing
	@# (issue 2026-12-06-campaign-status-stack-not-in-deploy-all). Same preamble and --exclusively as
	@# deploy-commands: `cdk deploy X` synths the whole app, and the ui-stack provisioning guards need the
	@# stage env and Federate creds at synth.
	@set -a; [ -f config/$(DEPLOYMENT_STAGE).env ] && . config/$(DEPLOYMENT_STAGE).env; set +a; \
	. scripts/load-federate-creds.sh; \
	. .venv/bin/activate && \
	CDK_DEFAULT_ACCOUNT=$$(aws sts get-caller-identity --profile $(AWS_PROFILE) --query Account --output text) \
	CDK_DEFAULT_REGION=$(AWS_REGION) \
	DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) AWS_PROFILE=$(AWS_PROFILE) \
	AWS_DEFAULT_REGION=$(AWS_REGION) \
	cdk deploy cms-$(DEPLOYMENT_STAGE)-campaign-status --exclusively $(GUARD_CTX_FLAGS) --require-approval never --profile $(AWS_PROFILE)
	@echo "$(GREEN)✅ Campaign status table deployed$(NC)"

# Daily device policy check (spec 2026-12-21-v061-s5-s7 T4): cms-<stage>-device-policy-check, the stage's owner
# (primary) Region only. Same preamble and --exclusively as deploy-campaign-status. DEVICE_POLICY_ALARM_EMAIL
# (optional) subscribes an address to the alarm topic; without it the topic has no subscriber.
DEVICE_POLICY_ALARM_EMAIL ?=
.PHONY: deploy-device-policy-check
deploy-device-policy-check: _require-stage-owner ## Deploy the daily device policy check + alarm (cms-{stage}-device-policy-check). Optional DEVICE_POLICY_ALARM_EMAIL.
	$(if $(findstring ',$(DEVICE_POLICY_ALARM_EMAIL)),$(error DEVICE_POLICY_ALARM_EMAIL must not contain a single quote))
	@echo "$(BLUE)🔐 Deploying Device Policy Check Stack$(NC)"
	@set -a; [ -f config/$(DEPLOYMENT_STAGE).env ] && . config/$(DEPLOYMENT_STAGE).env; set +a; \
	. scripts/load-federate-creds.sh; \
	. .venv/bin/activate && \
	CDK_DEFAULT_ACCOUNT=$$(aws sts get-caller-identity --profile $(AWS_PROFILE) --query Account --output text) \
	CDK_DEFAULT_REGION=$(AWS_REGION) \
	DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) AWS_PROFILE=$(AWS_PROFILE) \
	AWS_DEFAULT_REGION=$(AWS_REGION) \
	cdk deploy cms-$(DEPLOYMENT_STAGE)-device-policy-check --exclusively $(GUARD_CTX_FLAGS) \
		$(if $(DEVICE_POLICY_ALARM_EMAIL),-c 'device_policy_alarm_email=$(DEVICE_POLICY_ALARM_EMAIL)') \
		--require-approval never --profile $(AWS_PROFILE)
	@echo "$(GREEN)✅ Device policy check deployed$(NC)"
	@# Smoke test: run it once. A Lambda error fails the target; a failed check (DevicePolicyCheckFailed=1) is a
	@# real finding, reported but not a deploy failure (the alarm will fire on it too).
	@out=$$(mktemp); \
	aws lambda invoke --function-name cms-$(DEPLOYMENT_STAGE)-device-policy-check --region $(AWS_REGION) \
		--profile $(AWS_PROFILE) --cli-read-timeout 360 --query FunctionError --output text "$$out" > "$$out.err" 2> "$$out.stderr" \
		|| { echo "$(RED)❌ invoke failed: $$(cat "$$out.stderr")$(NC)"; rm -f "$$out" "$$out.err" "$$out.stderr"; exit 1; }; \
	ferr=$$(cat "$$out.err"); \
	if [ -n "$$ferr" ] && [ "$$ferr" != None ]; then echo "$(RED)❌ check Lambda errored ($$ferr): $$(cat "$$out")$(NC)"; rm -f "$$out" "$$out.err" "$$out.stderr"; exit 1; fi; \
	echo "   result: $$(cat "$$out")"; \
	if python3 -c 'import json,sys; sys.exit(0 if json.load(open(sys.argv[1])).get("DevicePolicyCheckFailed") == 0 else 1)' "$$out" 2>/dev/null; \
	then echo "$(GREEN)✅ check PASS$(NC)"; \
	else echo "$(YELLOW)⚠  check FAILED: see /aws/lambda/cms-$(DEPLOYMENT_STAGE)-device-policy-check$(NC)"; fi; \
	rm -f "$$out" "$$out.err" "$$out.stderr"

# OTA stacks (SDV OTA v1a). Added by prompt 357: until then the only way to deploy them was a raw `cdk deploy` with
# the -c values copied from another target (handbacks p352 Q1, p354 Q1). Both stacks move together:
#   cms-<stage>-ota                   stage Region: OTA API, tables, IoT rules, the two OTA Flink apps
#   cms-<stage>-ota-detection-global  us-east-1: signer-set IAM detection, which embeds the OTA API role name
# Order: cms-<stage>-ui first (OtaStack imports its user pool and portal client exports), then this, then
# `make deploy-connected-services`. deploy-all doesn't run it.
# Before running: SSM /cms/<stage>/ota/gate-config in the stage Region and /cms/<stage>/ota/alarm-email in the stage
# Region and in us-east-1 (the recipe checks, read-only). A deploy can restart cms-<stage>-ota-sync / -ota-status,
# so make sure no live check is using them.
# Same preamble as deploy-campaign-status, for the same reason: `cdk deploy X` synths the whole app, and the ui-stack
# provisioning guards need the stage env file and Federate creds at synth. --exclusively keeps it to these two stacks.
# OTA_CRITICAL_EVENTS (default false, as staging runs) sets -c otaCriticalEvents (prompt 355's lever). OTA_CTX_FLAGS
# passes any other OTA context through, after it. The portal client override is CS_PORTAL_COGNITO_CLIENT_ID, which
# app.py reads itself (docs/DEPLOYMENT.md § Connected Services portal); otaUserClientId is retired and fails synth.
OTA_CTX_FLAGS ?=
OTA_GLOBAL_REGION := us-east-1
OTA_STACKS = cms-$(DEPLOYMENT_STAGE)-ota cms-$(DEPLOYMENT_STAGE)-ota-detection-global
# Spec 2026-12-15-us-east-1-stage-owner (prompt 359): app.py builds the detection stack only in the stage's owner
# Region (CMS_STAGE_OWNER_REGION), so a consumer Region deploys cms-<stage>-ota alone. Unknown role: stop.
OTA_ROLE_STACKS = ota_role=$(STAGE_OWNER_ROLE_CMD); case "$$ota_role" in \
		owner) ota_stacks="$(OTA_STACKS)";; \
		consumer) ota_stacks="cms-$(DEPLOYMENT_STAGE)-ota"; echo "$(YELLOW)⏭  This Region is a consumer of stage $(DEPLOYMENT_STAGE): cms-$(DEPLOYMENT_STAGE)-ota-detection-global belongs to the owner Region.$(NC)";; \
		*) echo "$(RED)❌ stage_owner.py role printed '$$ota_role' (expected owner or consumer)$(NC)" >&2; exit 1;; esac; \
	echo "   stacks: $$ota_stacks; otaCriticalEvents=$${OTA_CRITICAL_EVENTS:-false}"
# MSK placement by ID from the cms-<stage>-msk outputs, as deploy-flink does. Without MSK_CLUSTER_ARN, app.py builds
# the in-app MSK stack and OtaStack would import its cluster ARN / VPC / SG instead, which is not how the live stack
# was deployed (its template holds the literal values) and fails with --exclusively (review p357 c1 Critical).
# stderr goes to a temp file, not into the value: a CLI warning on a successful call must not end up in an ARN
# (review p357 c3 W1).
OTA_MSK_ENV = msk_err=$$(mktemp); for k in MSKClusterArn:MSK_CLUSTER_ARN MSKVpcId:MSK_VPC_ID MSKSecurityGroupId:MSK_SECURITY_GROUP_ID MSKPrivateSubnetIds:MSK_SUBNET_IDS; do \
		v=$$(aws cloudformation describe-stacks --stack-name cms-$(DEPLOYMENT_STAGE)-msk --region $(AWS_REGION) --profile $(AWS_PROFILE) --query "Stacks[0].Outputs[?OutputKey=='$${k%%:*}'].OutputValue" --output text 2>"$$msk_err") \
			|| { echo "$(RED)❌ Could not read cms-$(DEPLOYMENT_STAGE)-msk in $(AWS_REGION): $$(cat "$$msk_err")$(NC)" >&2; rm -f "$$msk_err"; exit 1; }; \
		case "$$v" in ""|None) echo "$(RED)❌ cms-$(DEPLOYMENT_STAGE)-msk output $${k%%:*} not found in $(AWS_REGION); OtaStack needs the MSK placement$(NC)" >&2; rm -f "$$msk_err"; exit 1;; esac; \
		export "$${k\#*:}=$$v"; \
	done; rm -f "$$msk_err"

.PHONY: deploy-ota diff-ota _ota-ssm-check
_ota-ssm-check:
	@for pr in "/cms/$(DEPLOYMENT_STAGE)/ota/gate-config $(AWS_REGION)" "/cms/$(DEPLOYMENT_STAGE)/ota/alarm-email $(AWS_REGION)" "/cms/$(DEPLOYMENT_STAGE)/ota/alarm-email $(OTA_GLOBAL_REGION)"; do \
		set -- $$pr; \
		out=$$(aws ssm get-parameter --name "$$1" --region "$$2" --profile $(AWS_PROFILE) --query Parameter.Name --output text 2>&1) \
			|| { case "$$out" in *ParameterNotFound*) echo "$(RED)❌ SSM parameter $$1 not found in $$2. Create it first (docs/DEPLOYMENT.md § OTA stacks).$(NC)" >&2;; \
			     *) echo "$(RED)❌ Could not read SSM parameter $$1 in $$2: $$out$(NC)" >&2;; esac; exit 1; }; \
	done

deploy-ota: stage-owner-check _ota-ssm-check ## Deploy the OTA stacks (cms-{stage}-ota; + cms-{stage}-ota-detection-global in us-east-1 from the owner Region). Optional OTA_CRITICAL_EVENTS, OTA_CTX_FLAGS.
	@echo "$(BLUE)📦 Deploying the OTA stacks$(NC)"
	@echo "   OTA_CTX_FLAGS: $(if $(strip $(OTA_CTX_FLAGS)),$(OTA_CTX_FLAGS),(none))"
	@set -a; [ -f config/$(DEPLOYMENT_STAGE).env ] && . config/$(DEPLOYMENT_STAGE).env; set +a; \
	. scripts/load-federate-creds.sh; \
	$(OTA_MSK_ENV); \
	$(OTA_ROLE_STACKS); \
	. .venv/bin/activate && \
	CDK_DEFAULT_ACCOUNT=$$(aws sts get-caller-identity --profile $(AWS_PROFILE) --query Account --output text) \
	CDK_DEFAULT_REGION=$(AWS_REGION) \
	DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) AWS_PROFILE=$(AWS_PROFILE) \
	AWS_DEFAULT_REGION=$(AWS_REGION) \
	bash scripts/cdk_deploy_flink_checked.sh --check-stack cms-$(DEPLOYMENT_STAGE)-ota -- $$ota_stacks --exclusively $(GUARD_CTX_FLAGS) -c otaCriticalEvents=$${OTA_CRITICAL_EVENTS:-false} $(OTA_CTX_FLAGS) --require-approval never --profile $(AWS_PROFILE)
	@echo "$(GREEN)✅ OTA stacks deployed$(NC)"

diff-ota: stage-owner-check ## Dry-run the OTA stacks deploy (same flags; cdk diff against the deployed template, writes nothing).
	@echo "   OTA_CTX_FLAGS: $(if $(strip $(OTA_CTX_FLAGS)),$(OTA_CTX_FLAGS),(none))"
	@set -a; [ -f config/$(DEPLOYMENT_STAGE).env ] && . config/$(DEPLOYMENT_STAGE).env; set +a; \
	. scripts/load-federate-creds.sh; \
	$(OTA_MSK_ENV); \
	$(OTA_ROLE_STACKS); \
	. .venv/bin/activate && \
	CDK_DEFAULT_ACCOUNT=$$(aws sts get-caller-identity --profile $(AWS_PROFILE) --query Account --output text) \
	CDK_DEFAULT_REGION=$(AWS_REGION) \
	DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) AWS_PROFILE=$(AWS_PROFILE) \
	AWS_DEFAULT_REGION=$(AWS_REGION) \
	cdk diff $$ota_stacks --exclusively --method=template --no-change-set $(GUARD_CTX_FLAGS) -c otaCriticalEvents=$${OTA_CRITICAL_EVENTS:-false} $(OTA_CTX_FLAGS) --profile $(AWS_PROFILE)

deploy-fleetwise: ## Deploy FleetWise integration (IoT rules, VPC endpoints, CampaignSyncProcessor)
	@echo "$(BLUE)🚗 Deploying FleetWise Integration Stack$(NC)"
	@echo "This creates IoT rules for FWE telemetry/checkin, VPC endpoints, and CampaignSyncProcessor"
	@. .venv/bin/activate && \
	CDK_DEFAULT_ACCOUNT=$$(aws sts get-caller-identity --profile $(AWS_PROFILE) --query Account --output text) \
	CDK_DEFAULT_REGION=$(AWS_REGION) \
	DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) AWS_PROFILE=$(AWS_PROFILE) \
	bash scripts/cdk_deploy_flink_checked.sh --check-stack cms-$(DEPLOYMENT_STAGE)-fleetwise -- cms-$(DEPLOYMENT_STAGE)-fleetwise --exclusively $(GUARD_CTX_FLAGS) --require-approval never --profile $(AWS_PROFILE)
	@echo "$(GREEN)✅ FleetWise integration deployed$(NC)"

deploy-simulation: ## Deploy Simulation Service (Lambda + API Gateway + ECS Fargate)
	@# Container images default to the published AWS Solutions public-ECR refs
	@# (SIM_IMAGE_MODE=published) — NO local container builder required. Only the
	@# asset-mode dev escape (SIM_IMAGE_MODE=asset) builds locally from
	@# services/simulation, so check-docker is gated on that mode alone.
	@if [ "$${SIM_IMAGE_MODE:-published}" = "asset" ]; then $(MAKE) check-docker; fi
	@echo "$(BLUE)🎮 Deploying Simulation Service$(NC)"
	@# Deploy is --exclusively (see cdk line below): ONLY the simulation stack,
	@# never its dependency stacks (ui/msk). Without it `cdk deploy` redeploys
	@# changed dependencies — which once began deploying an unrelated in-flight
	@# ui_stack change (issue 2026-06-16-cms-sim-deploy-pulled-dependency-stacks).
	@#
	@# `set -a; . config/<stage>.env` + load-federate-creds.sh are REQUIRED even
	@# though --exclusively means the ui stack never deploys: `cdk deploy X` still
	@# SYNTHS the whole app, and the ui-stack provisioning guards
	@# (aspects/provisioning_guards.py::_require_client_idp_config) run at synth.
	@# Without CLIENT_EXTRA_IDPS + FEDERATE_CLIENT_ID + FEDERATE_OIDC_SECRET_ID in the environment
	@# they fail closed and this target cannot run at all — which is exactly what
	@# happened on 2026-09-01 (issue
	@# 2026-09-01-deploy-simulation-missing-stage-config-preamble). The values are
	@# in config/<stage>.env and Secrets Manager; they just never reached synth.
	@# Same pattern as phase-staging (see ~line 1937). load-federate-creds.sh is a
	@# no-op when FEDERATE_OIDC_SECRET_ID is unset, so cognito-only stages are
	@# unaffected. Each recipe line runs in its own shell, so the load must be on
	@# THIS line, joined to the cdk invocation.
	@set -a; [ -f config/$(DEPLOYMENT_STAGE).env ] && . config/$(DEPLOYMENT_STAGE).env; set +a; \
	. scripts/load-federate-creds.sh; \
	. .venv/bin/activate && \
	CDK_DEFAULT_ACCOUNT=$$(aws sts get-caller-identity --profile $(AWS_PROFILE) --query Account --output text) \
	CDK_DEFAULT_REGION=$(AWS_REGION) \
	DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) DEPLOY_SIMULATION=true AWS_PROFILE=$(AWS_PROFILE) \
	SIM_IMAGE_MODE=$${SIM_IMAGE_MODE:-published} \
	AWS_DEFAULT_REGION=$(AWS_REGION) \
	cdk deploy cms-$(DEPLOYMENT_STAGE)-simulation --exclusively $(GUARD_CTX_FLAGS) --require-approval never --profile $(AWS_PROFILE)
	@echo "$(BLUE)🧹 Post-deploy: draining stale fwe-agent task instances$(NC)"
	@# Lifecycle hardening Phase 2 (spec 2026-05-30-cms-sim-lifecycle-hardening):
	@# fwe-agent tasks are launched via one-shot run_task and ECS does NOT
	@# auto-replace them on a task-definition revision bump. The drain script
	@# stops any task whose revision is below the latest active revision so
	@# the new revision can claim the kernel ISO-TP socket pool.
	@# Non-zero drain rc fails the deploy.
	@STAGE=$(DEPLOYMENT_STAGE) AWS_REGION=$(AWS_REGION) AWS_PROFILE=$(AWS_PROFILE) \
		bash scripts/drain_stale_fwe_agents.sh
	@echo "$(BLUE)🔄 Refreshing runtimeConfig.json with updated simulationApiEndpoint$(NC)"
	@# Without this step, partial / standalone re-deploys of the simulation stack
	@# leave runtimeConfig.json stale (Settings page shows "Cloud endpoint: Not
	@# configured" and the UI falls back to localhost:5001). The runtimeConfig
	@# was originally written by phase1's UI-stack BucketDeployment with an empty
	@# simulationApiEndpoint (sim stack didn't exist yet at synth time). Now that
	@# the sim stack is deployed, regenerate runtimeConfig from current CFN
	@# outputs (issue 2026-06-15-fresh-deploy-simulation-endpoint-stale).
	@# Soft-fail if regenerate hits a transient error — the sim stack is
	@# already deployed; operator can re-run `make regenerate-runtime-config`
	@# manually.
	@$(MAKE) regenerate-runtime-config AWS_PROFILE=$(AWS_PROFILE) AWS_REGION=$(AWS_REGION) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) \
		|| echo "$(YELLOW)⚠️  regenerate-runtime-config failed; run it manually to refresh simulationApiEndpoint$(NC)"
	@$(MAKE) verify-served-runtime-config AWS_PROFILE=$(AWS_PROFILE) AWS_REGION=$(AWS_REGION) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE)
	@echo "$(GREEN)✅ Simulation service deployed$(NC)"

publish-public-ecr: ## [release-only] Build+push sim images to public ECR (requires VERSION=vX.Y.Z)
	@# PUBLISH_IMAGES defaults to BOTH images — a release publishes both. Narrow it
	@# only when an image's build inputs are provably unchanged, e.g.
	@#   make publish-public-ecr VERSION=vX.Y.Z PUBLISH_IMAGES=cms-sim-service
	@# NOTE (2026-09-28): cms-fwe-agent USED TO be independent of the build context —
	@# it clones aws-iot-fleetwise-edge at a pinned FWE_VERSION and otherwise copied
	@# only from its builder stage. That is no longer true: Dockerfile.fwe now
	@# COPYs fwe_patches/0004-close-isotp-socket-on-uds-error-paths.patch (the ISO-TP
	@# socket-leak fix, issues/2026-08-04-can-rcvlist-orphaned-filter-leak/). So a
	@# change under services/simulation/fwe_patches/ DOES change this image, and
	@# narrowing to PUBLISH_IMAGES=cms-sim-service would publish a tag whose
	@# fwe-agent still leaks. Check fwe_patches/ before narrowing.
	@# Rebuilding it needlessly also bumps its floating ubuntu:22.04 base inside an
	@# otherwise targeted release. When narrowing, retag the omitted image from the
	@# previous tag so every image exists at the new tag — resolve_sim_image_ref()
	@# resolves ALL images at SIM_IMAGE_VERSION, so a missing one breaks published mode.
	@# Maintainer/release target — NOT part of deploy-all / phase-*. Builds both
	@# simulation container images for linux/arm64 and pushes them to the AWS
	@# Solutions public ECR registry per the public-ECR convention. Gated on the
	@# publisher having created the repos (spec 2026-06-16-cms-sim-images-codebuild-ecr
	@# Open Q1). Non-interactive: docker login via --password-stdin, no prompts.
	@# Authoritative forbidden-pattern source: repo-root .publish-secrets-scan.yml.
	@if [ -z "$(VERSION)" ]; then \
		echo "$(RED)❌ VERSION is required, e.g. make publish-public-ecr VERSION=v0.2.6$(NC)"; exit 1; \
	fi
	@# Guard 1 (issues/2026-08-19-cms-vehicle-ecu-presence-not-resident): refuse to push a
	@# tag the stack will never pull. resolve_sim_image_ref() defaults to the
	@# SIM_IMAGE_VERSION constant, so publishing vX while the constant pins vY produces
	@# images nothing references — and leaves every published-mode deploy on the old tag.
	@# Runs before docker/scan/login so the failure costs nothing. The GitHub-mirror
	@# publish_preflight in scripts/lib/publish-config.sh gates a DIFFERENT flow (git
	@# release tag), which is why this check is needed here too.
	@pinned="$$(grep -E '^SIM_IMAGE_VERSION\s*[=:]' stacks/_sim_image_config.py \
		| grep -oE '"[^"]+"' | head -1 | tr -d '"')"; \
	if [ -z "$$pinned" ]; then \
		echo "$(RED)❌ could not read SIM_IMAGE_VERSION from stacks/_sim_image_config.py$(NC)"; exit 1; \
	fi; \
	if [ "$$pinned" != "$(VERSION)" ]; then \
		echo "$(RED)❌ VERSION=$(VERSION) does not match pinned SIM_IMAGE_VERSION=$$pinned$(NC)"; \
		echo "$(YELLOW)   Bump SIM_IMAGE_VERSION (and SIM_IMAGE_SOURCE_COMMIT) in$(NC)"; \
		echo "$(YELLOW)   deployment/stacks/_sim_image_config.py in the SAME commit as this publish,$(NC)"; \
		echo "$(YELLOW)   then re-run: make publish-public-ecr VERSION=$(VERSION)$(NC)"; \
		exit 1; \
	fi; \
	echo "$(GREEN)✅ VERSION matches pinned SIM_IMAGE_VERSION=$$pinned$(NC)"
	@if [ -z "$(strip $(PUBLISH_IMAGES))" ]; then \
		echo "$(RED)❌ PUBLISH_IMAGES is empty — nothing would be built or pushed.$(NC)"; \
		echo "$(YELLOW)   Unset it for both images, or name them explicitly, e.g.$(NC)"; \
		echo "$(YELLOW)   make publish-public-ecr VERSION=$(VERSION) PUBLISH_IMAGES=cms-sim-service$(NC)"; \
		exit 1; \
	fi
	@command -v docker >/dev/null 2>&1 || { echo "$(RED)❌ docker is required for publish-public-ecr$(NC)"; exit 1; }
	@echo "$(BLUE)📦 Staging container build contexts under deployment/ecr/$(NC)"
	@bash scripts/stage_ecr_resources.sh
	@echo "$(BLUE)🔎 Scanning staged contexts for secrets / internal canaries$(NC)"
	@# Use the canonical scanner with the single-source-of-truth pattern set
	@# (../.publish-secrets-scan.yml). It exits non-zero on any critical finding,
	@# so this fails closed before any build/push. We intentionally do NOT inline
	@# the forbidden literals here — this Makefile is itself public-mirror-bound
	@# (not in .publish-exclude), so embedding canary strings would leak them.
	@for name in $(PUBLISH_IMAGES); do \
		echo "  scanning ecr/$$name ..."; \
		.venv/bin/python ../scripts/lib/secret-scan.py \
			--config ../.publish-secrets-scan.yml --root "ecr/$$name" >/dev/null \
			|| { echo "$(RED)❌ secret/canary scan failed for ecr/$$name — aborting publish (no push)$(NC)"; exit 1; }; \
	done
	@echo "$(GREEN)✅ scan clean$(NC)"
	@echo "$(BLUE)🔐 Logging in to ECR Public (us-east-1)$(NC)"
	@aws ecr-public get-login-password --region us-east-1 --profile $(AWS_PROFILE) \
		| docker login --username AWS --password-stdin public.ecr.aws
	@for name in $(PUBLISH_IMAGES); do \
		ref="$(PUBLIC_ECR_REGISTRY)/$$name:$(VERSION)"; \
		echo "$(BLUE)🏗  Building $$ref (linux/arm64)$(NC)"; \
		docker build --platform linux/arm64 -t "$$ref" "ecr/$$name" || exit 1; \
		echo "$(BLUE)⬆  Pushing $$ref$(NC)"; \
		docker push "$$ref" || exit 1; \
	done
	@echo "$(BLUE)🧹 Pruning untagged (dangling) images on this builder$(NC)"
	@docker image prune -f >/dev/null 2>&1 || true
	@echo "$(GREEN)✅ Published sim images @ $(VERSION) to $(PUBLIC_ECR_REGISTRY)$(NC)"

drain-stale-fwe-agents: ## Stop fwe-agent tasks running on stale revisions (post-deploy hook + ad-hoc cleanup)
	@# Standalone wrapper for `deployment/scripts/drain_stale_fwe_agents.sh`.
	@# Operators can invoke this manually outside a deploy to clean up
	@# orphan / stale fwe-agent tasks. Pass `DRAIN_FLAGS=--dry-run` to
	@# preview without stopping anything.
	@echo "$(BLUE)🧹 Draining stale fwe-agent tasks (stage=$(DEPLOYMENT_STAGE) region=$(AWS_REGION))$(NC)"
	@STAGE=$(DEPLOYMENT_STAGE) AWS_REGION=$(AWS_REGION) AWS_PROFILE=$(AWS_PROFILE) \
		bash scripts/drain_stale_fwe_agents.sh $(DRAIN_FLAGS)

build-commands: ## Build commands Lambda package (.build/)
	@echo "$(BLUE)🔨 Building commands Lambda package$(NC)"
	@bash ../services/commands/build.sh
	@echo "$(GREEN)✅ Commands Lambda built$(NC)"

deploy-commands: ## Deploy Remote Commands (Lambda + API Gateway + IoT Rule)
	@echo "$(BLUE)🎮 Deploying Remote Commands$(NC)"
	@# `set -a; . config/<stage>.env` + load-federate-creds.sh are REQUIRED even
	@# though this target deploys only the commands stack: `cdk deploy X` still
	@# SYNTHS the whole app, and the ui-stack provisioning guards
	@# (aspects/provisioning_guards.py::_require_client_idp_config) run at synth.
	@# Without CLIENT_EXTRA_IDPS + FEDERATE_CLIENT_ID + FEDERATE_OIDC_SECRET_ID in the environment
	@# they fail closed and this target cannot run at all — same class as
	@# deploy-simulation (see ~line 875), fixed there in commit 69802d94 but never
	@# mirrored here (issue 2026-09-02-deploy-commands-missing-stage-config-preamble).
	@# load-federate-creds.sh is a no-op when FEDERATE_OIDC_SECRET_ID is unset, so
	@# cognito-only stages are unaffected.
	@#
	@# `--exclusively`: commands_stack.py imports the CMS user-pool ARN from
	@# ui_stack via a CloudFormation export (Fn.import_value), and app.py
	@# declares `commands_stack.add_dependency(ui_stack)` — so without this
	@# flag, `cdk deploy cms-{stage}-commands` also redeploys `cms-{stage}-ui`
	@# using ONLY this target's context (no CS_CTX_FLAGS, no UI_DOMAIN_CTX_FLAGS).
	@# `--exclusively` does not break the cross-stack reference: CFN exports
	@# are resolved from the ALREADY-DEPLOYED ui stack's live template output,
	@# independent of whether ui is redeployed in this same invocation. Fixed
	@# 2026-09-18 after this exact gap silently zeroed cms-staging-ui's
	@# CS_PRODUCER_API_ENDPOINT env var mid-session — see
	@# issues/2026-09-18-deploy-commands-drops-cs-producer-context/. Same
	@# pattern already applied to deploy-simulation (~line 946); the sibling
	@# gap across the other 11 single-stack targets lacking this flag is
	@# tracked as a follow-on in issues/2026-09-16-context-key-lint-covers-3-of-19-deploy-targets/.
	@set -a; [ -f config/$(DEPLOYMENT_STAGE).env ] && . config/$(DEPLOYMENT_STAGE).env; set +a; \
	. scripts/load-federate-creds.sh; \
	. .venv/bin/activate && \
	CDK_DEFAULT_ACCOUNT=$$(aws sts get-caller-identity --profile $(AWS_PROFILE) --query Account --output text) \
	CDK_DEFAULT_REGION=$(AWS_REGION) \
	DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) AWS_PROFILE=$(AWS_PROFILE) \
	AWS_DEFAULT_REGION=$(AWS_REGION) \
	cdk deploy cms-$(DEPLOYMENT_STAGE)-commands --exclusively $(GUARD_CTX_FLAGS) --require-approval never --profile $(AWS_PROFILE)
	@echo "$(GREEN)✅ Remote commands deployed$(NC)"
	@echo "$(BLUE)📋 Commands API:$(NC)"
	@CMD_URL=$$(aws cloudformation describe-stacks --stack-name cms-$(DEPLOYMENT_STAGE)-commands --query 'Stacks[0].Outputs[?OutputKey==`CommandsApiUrl`].OutputValue' --output text --profile $(AWS_PROFILE) --region $(AWS_REGION) 2>/dev/null || echo "Not available"); \
	echo "└── API URL: $$CMD_URL"
	@echo "$(BLUE)🔄 Refreshing runtimeConfig.json with updated commandsApiEndpoint$(NC)"
	@# runtimeConfig endpoint-race hardening (issue
	@# 2026-06-15-runtimeconfig-endpoint-race-hardening): the commands stack
	@# emits the CommandsApiUrl output that feeds runtimeConfig.commandsApiEndpoint.
	@# A standalone deploy-commands or a partial deploy-all that aborts before
	@# the trailing regenerate would leave commandsApiEndpoint stale ("").
	@# Soft-fail; the commands stack itself already succeeded.
	@$(MAKE) regenerate-runtime-config AWS_PROFILE=$(AWS_PROFILE) AWS_REGION=$(AWS_REGION) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) \
		|| echo "$(YELLOW)⚠️  regenerate-runtime-config failed; run it manually to refresh commandsApiEndpoint$(NC)"
	@$(MAKE) verify-served-runtime-config AWS_PROFILE=$(AWS_PROFILE) AWS_REGION=$(AWS_REGION) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE)

deploy-connected-services-consumer: ## Deploy the CMS-side Connected Services feed-cache table (opt-in)
	@echo "$(BLUE)📥 Deploying Connected Services consumer cache table$(NC)"
	@# Spec 2026-09-10-cms-connected-services-consumer T1.5/T2.0b.
	@#
	@# This stack is opt-in on DEPLOY_CONNECTED_SERVICES_CONSUMER=true (see
	@# app.py). The flag existed with NO make target and NO runbook entry from
	@# T1.5 onward, so the table T2.3's proxy routes read and write had never
	@# been created — a prerequisite that appeared in no task. This target is
	@# that missing step.
	@#
	@# Contents are ONE DynamoDB table (RETAIN + PITR + TTL on `ttl`). No
	@# Lambda, no container, no asset — so this target cannot bundle a
	@# concurrent session's uncommitted source, which matters in this repo.
	@#
	@# The stage-config + federate preamble is required for the same reason
	@# deploy-commands documents above: `cdk deploy X` synths the WHOLE app,
	@# and ui_stack's provisioning guards fail closed at synth without
	@# CLIENT_EXTRA_IDPS + FEDERATE_CLIENT_ID + FEDERATE_OIDC_SECRET_ID in the environment.
	@set -a; [ -f config/$(DEPLOYMENT_STAGE).env ] && . config/$(DEPLOYMENT_STAGE).env; set +a; \
	. scripts/load-federate-creds.sh; \
	. .venv/bin/activate && \
	CDK_DEFAULT_ACCOUNT=$$(aws sts get-caller-identity --profile $(AWS_PROFILE) --query Account --output text) \
	CDK_DEFAULT_REGION=$(AWS_REGION) \
	DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) AWS_PROFILE=$(AWS_PROFILE) \
	AWS_DEFAULT_REGION=$(AWS_REGION) \
	DEPLOY_CONNECTED_SERVICES_CONSUMER=true \
	cdk deploy cms-$(DEPLOYMENT_STAGE)-connected-services-consumer --exclusively $(GUARD_CTX_FLAGS) --require-approval never --profile $(AWS_PROFILE)
	@echo "$(BLUE)🔎 Post-deploy check$(NC)"
	@# Per deploy-validation.md: a "successful deploy" that left the table
	@# unusable is not successful. Assert the three properties the spec's D3
	@# depends on, and exit non-zero if any is missing.
	@TBL=cms-$(DEPLOYMENT_STAGE)-storage-cs-feed-cache-$(AWS_REGION)-$$(aws sts get-caller-identity --profile $(AWS_PROFILE) --query Account --output text); \
	DESC=$$(aws dynamodb describe-table --table-name $$TBL --profile $(AWS_PROFILE) --region $(AWS_REGION) --output json 2>/dev/null); \
	if [ -z "$$DESC" ]; then echo "$(RED)❌ table $$TBL not found after deploy$(NC)"; exit 1; fi; \
	STATUS=$$(echo "$$DESC" | python3 -c "import json,sys; print(json.load(sys.stdin)['Table']['TableStatus'])"); \
	TTL=$$(aws dynamodb describe-time-to-live --table-name $$TBL --profile $(AWS_PROFILE) --region $(AWS_REGION) --query 'TimeToLiveDescription.TimeToLiveStatus' --output text 2>/dev/null); \
	PITR=$$(aws dynamodb describe-continuous-backups --table-name $$TBL --profile $(AWS_PROFILE) --region $(AWS_REGION) --query 'ContinuousBackupsDescription.PointInTimeRecoveryDescription.PointInTimeRecoveryStatus' --output text 2>/dev/null); \
	if [ "$$STATUS" != "ACTIVE" ]; then echo "$(RED)❌ $$TBL status=$$STATUS (want ACTIVE)$(NC)"; exit 1; fi; \
	if [ "$$TTL" != "ENABLED" ] && [ "$$TTL" != "ENABLING" ]; then echo "$(RED)❌ $$TBL TTL=$$TTL (want ENABLED/ENABLING — D3 relies on TTL expiry)$(NC)"; exit 1; fi; \
	if [ "$$PITR" != "ENABLED" ]; then echo "$(RED)❌ $$TBL PITR=$$PITR (want ENABLED — docs/DEPLOYMENT.md claims it)$(NC)"; exit 1; fi; \
	echo "$(GREEN)✅ $$TBL ACTIVE, TTL=$$TTL, PITR=$$PITR$(NC)"
	@echo "$(YELLOW)ℹ️  Table only. The proxy routes that read/write it land in T2.3, which is blocked on the producer.$(NC)"

.PHONY: stage-owner-check diff-stage-owner-stacks deploy-stage-owner-stacks release-stage-owner-stacks _require-stage-owner
# Spec 2026-12-15-us-east-1-stage-owner: cms-<stage>-ui-waf, -ui-analytics and -ota-detection-global (us-east-1) are
# owned by one Region per stage (CMS_STAGE_OWNER_REGION, default AWS_REGION) and carry an owner lock + termination
# protection. These targets read config/<stage>.env, so CMS_STAGE_OWNER_REGION there applies.
STAGE_OWNER_STACKS = cms-$(DEPLOYMENT_STAGE)-ui-waf cms-$(DEPLOYMENT_STAGE)-ui-analytics cms-$(DEPLOYMENT_STAGE)-ota-detection-global
# owner | consumer for this deploy (no AWS call). app.py leaves the three stacks out in a consumer Region.
STAGE_OWNER_ROLE_CMD = $$(set -a; [ -f config/$(DEPLOYMENT_STAGE).env ] && . config/$(DEPLOYMENT_STAGE).env; set +a; .venv/bin/python scripts/stage_owner.py role --stage "$(DEPLOYMENT_STAGE)" --region "$${AWS_REGION:-$(AWS_REGION)}")

_require-stage-owner:
	@role=$(STAGE_OWNER_ROLE_CMD); if [ "$$role" != owner ]; then \
	  echo "$(RED)❌ This Region deploys stage $(DEPLOYMENT_STAGE) as a $$role: the us-east-1 stacks ($(STAGE_OWNER_STACKS)) belong to the stage's owner Region (CMS_STAGE_OWNER_REGION).$(NC)"; exit 1; fi

stage-owner-check: ## Read-only: refuse if this Region's deploy disagrees with the stage's us-east-1 owner locks
	@set -a; [ -f config/$(DEPLOYMENT_STAGE).env ] && . config/$(DEPLOYMENT_STAGE).env; set +a; \
	AWS_PROFILE=$(AWS_PROFILE) .venv/bin/python scripts/stage_owner.py check \
		--stage "$(DEPLOYMENT_STAGE)" --region "$${AWS_REGION:-$(AWS_REGION)}"

diff-stage-owner-stacks: stage-owner-check _require-stage-owner ## cdk diff of the stage's three us-east-1 stacks (owner Region only)
	@set -a; [ -f config/$(DEPLOYMENT_STAGE).env ] && . config/$(DEPLOYMENT_STAGE).env; set +a; \
	. scripts/load-federate-creds.sh; \
	. .venv/bin/activate && \
	CDK_DEFAULT_ACCOUNT=$$(aws sts get-caller-identity --profile $(AWS_PROFILE) --query Account --output text) \
	CDK_DEFAULT_REGION=$(AWS_REGION) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) AWS_PROFILE=$(AWS_PROFILE) \
	AWS_DEFAULT_REGION=$(AWS_REGION) \
	cdk diff -e $(STAGE_OWNER_STACKS) $(GUARD_CTX_FLAGS) --profile $(AWS_PROFILE)

deploy-stage-owner-stacks: stage-owner-check _require-stage-owner ## Deploy the stage's three us-east-1 stacks (owner Region only; adds lock + termination protection)
	@set -a; [ -f config/$(DEPLOYMENT_STAGE).env ] && . config/$(DEPLOYMENT_STAGE).env; set +a; \
	. scripts/load-federate-creds.sh; \
	. .venv/bin/activate && \
	CDK_DEFAULT_ACCOUNT=$$(aws sts get-caller-identity --profile $(AWS_PROFILE) --query Account --output text) \
	CDK_DEFAULT_REGION=$(AWS_REGION) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) AWS_PROFILE=$(AWS_PROFILE) \
	AWS_DEFAULT_REGION=$(AWS_REGION) \
	cdk deploy -e $(STAGE_OWNER_STACKS) $(GUARD_CTX_FLAGS) --require-approval never --profile $(AWS_PROFILE)

release-stage-owner-stacks: _require-stage-owner ## Owner Region only: turn termination protection off on the three us-east-1 stacks before a teardown (needs CONFIRM_STAGE=<stage>)
	@if [ "$(CONFIRM_STAGE)" != "$(DEPLOYMENT_STAGE)" ]; then \
	  echo "$(RED)❌ This turns termination protection off on $(STAGE_OWNER_STACKS). Re-run with CONFIRM_STAGE=$(DEPLOYMENT_STAGE).$(NC)"; exit 1; fi
	@set -a; [ -f config/$(DEPLOYMENT_STAGE).env ] && . config/$(DEPLOYMENT_STAGE).env; set +a; \
	AWS_PROFILE=$(AWS_PROFILE) .venv/bin/python scripts/stage_owner.py release \
		--stage "$(DEPLOYMENT_STAGE)" --region "$${AWS_REGION:-$(AWS_REGION)}" --yes

deploy-fleet-intelligence-analytics: stage-owner-check ## Deploy the Fleet Intelligence Athena workgroup + results bucket (us-east-1)
	@# Spec 2026-12-15-us-east-1-stage-owner: only the stage's owner Region deploys cms-<stage>-ui-analytics; a
	@# consumer Region's app does not build it (cdk would exit "No stacks match"), so skip there.
	@role=$(STAGE_OWNER_ROLE_CMD); if [ "$$role" = owner ]; then \
	  $(MAKE) --no-print-directory _deploy-fleet-intelligence-analytics AWS_PROFILE=$(AWS_PROFILE) AWS_REGION=$(AWS_REGION) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE); \
	elif [ "$$role" = consumer ]; then echo "$(YELLOW)⏭  Skipping cms-$(DEPLOYMENT_STAGE)-ui-analytics: this Region is a consumer of stage $(DEPLOYMENT_STAGE); its owner Region deploys it.$(NC)"; \
	else echo "$(RED)❌ stage_owner.py role printed '$$role' (expected owner or consumer)$(NC)"; exit 1; fi

_deploy-fleet-intelligence-analytics:
	@echo "$(BLUE)📊 Deploying Fleet Intelligence analytics (Athena workgroup + results bucket, us-east-1)$(NC)"
	@# Spec 2026-09-10-cms-fleet-intelligence-adp-consumer § D4; unblocks T5.3/T5.4.
	@#
	@# THE MISSING STEP. fleet_intelligence_analytics_stack.py creates the
	@# workgroup (:131) and results bucket, and app.py:198 instantiates the stack
	@# as cms-<stage>-ui-analytics — but NO make target deployed it, so the stack
	@# had never existed in ANY Region while FleetIntelligenceFunction's env vars
	@# (ATHENA_WORKGROUP, ATHENA_OUTPUT_LOC) named both resources by name. The
	@# config therefore read as complete, the Lambda deployed clean, and only a
	@# live Athena query failed. Same class of gap that
	@# deploy-connected-services-consumer above documents for its own table, and
	@# the same shape as the DMS dms-<stage>-analytics workgroup finding.
	@#
	@# The stack pins region=us-east-1 inside its own __init__ regardless of the
	@# env passed (fleet_intelligence_analytics_stack.py:91) because Athena can
	@# only read a Glue catalog in its own Region and ADP's lake is us-east-1. On
	@# staging (us-west-2 primary) that makes this a CROSS-REGION deploy, which
	@# needs CDK bootstrap in us-east-1. On prod it is same-Region.
	@#
	@# Contents are ONE Athena workgroup + ONE S3 bucket. No Lambda, no
	@# container, no asset — so this target cannot bundle a concurrent session's
	@# uncommitted source, which matters in this repo.
	@#
	@# The stage-config + federate preamble is required for the reason
	@# deploy-commands documents: `cdk deploy X` synths the WHOLE app, and
	@# ui_stack's provisioning guards fail closed at synth without
	@# CLIENT_EXTRA_IDPS + FEDERATE_CLIENT_ID + FEDERATE_OIDC_SECRET_ID and the uiCustomDomain
	@# context that GUARD_CTX_FLAGS supplies.
	@set -a; [ -f config/$(DEPLOYMENT_STAGE).env ] && . config/$(DEPLOYMENT_STAGE).env; set +a; \
	. scripts/load-federate-creds.sh; \
	. .venv/bin/activate && \
	CDK_DEFAULT_ACCOUNT=$$(aws sts get-caller-identity --profile $(AWS_PROFILE) --query Account --output text) \
	CDK_DEFAULT_REGION=$(AWS_REGION) \
	DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) AWS_PROFILE=$(AWS_PROFILE) \
	AWS_DEFAULT_REGION=$(AWS_REGION) \
	cdk deploy cms-$(DEPLOYMENT_STAGE)-ui-analytics --exclusively $(GUARD_CTX_FLAGS) --require-approval never --profile $(AWS_PROFILE)
	@echo "$(BLUE)🔎 Post-deploy check$(NC)"
	@# Per deploy-validation.md: assert that the two resources the FI Lambda's env
	@# vars NAME actually exist, in the Region Athena queries from, and exit
	@# non-zero otherwise. A deploy that left either absent reproduces the
	@# original bug, in which the names were present and the resources were not.
	@ACCT=$$(aws sts get-caller-identity --profile $(AWS_PROFILE) --query Account --output text); \
	WG=cms-$(DEPLOYMENT_STAGE)-analytics; \
	BUCKET=cms-$(DEPLOYMENT_STAGE)-athena-results-$$ACCT-us-east-1; \
	WGSTATE=$$(aws athena get-work-group --work-group $$WG --region us-east-1 --profile $(AWS_PROFILE) --query 'WorkGroup.State' --output text 2>/dev/null); \
	if [ "$$WGSTATE" != "ENABLED" ]; then echo "$(RED)❌ workgroup $$WG state=$$WGSTATE (want ENABLED)$(NC)"; exit 1; fi; \
	if ! aws s3api head-bucket --bucket $$BUCKET --region us-east-1 --profile $(AWS_PROFILE) >/dev/null 2>&1; then echo "$(RED)❌ results bucket $$BUCKET not found$(NC)"; exit 1; fi; \
	echo "$(GREEN)✅ workgroup $$WG ENABLED, results bucket $$BUCKET present (us-east-1)$(NC)"

# Bedrock agents config — (Retired 2026-09-06). Spec 2026-09-05-cms-vfo-teardown
# retired the Bedrock Agents stack. Variables + validate-bedrock-model target
# remain because CVX (a separate accelerator) still uses Bedrock; validators
# are cheap and safe to keep. The deploy-bedrock-agents target below is a
# no-op stub that prints the retirement notice.
BEDROCK_AGENT_MODEL ?= us.anthropic.claude-sonnet-4-6
BEDROCK_AGENT_KB_BUCKET ?=

validate-bedrock-model: ## Pre-deploy guardrail — validate $(BEDROCK_AGENT_MODEL) is ACTIVE in $(AWS_REGION)
	@MODEL_ID="$(BEDROCK_AGENT_MODEL)" REGION="$(AWS_REGION)" PROFILE="$(AWS_PROFILE)" \
	  ./scripts/validate-bedrock-model.sh

deploy-bedrock-agents: ## (Retired 2026-09-06) VFO Bedrock Agents stack retired per spec 2026-09-05-cms-vfo-teardown; target is a no-op stub for CI back-compat.
	@echo "$(YELLOW)⚠️  deploy-bedrock-agents is a no-op — VFO Bedrock Agents stack retired 2026-09-06 (spec 2026-09-05-cms-vfo-teardown).$(NC)"
	@echo "$(YELLOW)   The fleet-view surface is now served by services/fleet_intelligence/ (Tier 1 deterministic renderer).$(NC)"

seed-fleetwise-templates: ## Seed template and campaign rows (decoder, diagnostic, edge) — writes per-model partitions
	@.venv/bin/python scripts/vss_seed_guard.py --stage $(DEPLOYMENT_STAGE) --region $(AWS_REGION) --profile "$(AWS_PROFILE)"
	@echo "$(BLUE)📦 Seeding decoder manifest rows (CAN + frame-457 + MRET) and campaign templates$(NC)"
	@. .venv/bin/activate && \
	AWS_PROFILE=$(AWS_PROFILE) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) AWS_REGION=$(AWS_REGION) \
	python3 scripts/seed_decoder_and_campaign.py
	@echo "$(BLUE)📦 Seeding frame-457 and MRET (324) decoder rows$(NC)"
	@. .venv/bin/activate && \
	AWS_PROFILE=$(AWS_PROFILE) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) AWS_REGION=$(AWS_REGION) \
	python3 scripts/seed_diag_fault_signals.py --stage $(DEPLOYMENT_STAGE) --region $(AWS_REGION) --apply
	@echo "$(BLUE)📦 Seeding OBD + SOME/IP + CAN edge interface decoder rows$(NC)"
	@. .venv/bin/activate && \
	AWS_PROFILE=$(AWS_PROFILE) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) AWS_REGION=$(AWS_REGION) \
	python3 scripts/seed_edge_interface_signals.py --stage $(DEPLOYMENT_STAGE) --region $(AWS_REGION) --apply
	@echo "$(BLUE)📦 Seeding OBD default campaign templates (after the edge seeder adds their IDs)$(NC)"
	@. .venv/bin/activate && \
	AWS_PROFILE=$(AWS_PROFILE) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) AWS_REGION=$(AWS_REGION) \
	python3 scripts/seed_decoder_and_campaign.py --obd-templates-only
	@echo "$(GREEN)✅ Decoder template and campaign rows seeded (includes uds-dtc-polling; per-model partitions; idempotent after seed-decoder-rows)$(NC)"

seed-vehicle-models: ## Seed the 7 Meridian model manifests as DRAFT (ACTIVE comes from activate-vehicle-models); counts derived from cms-<stage>-signal-catalog, so run seed-signal-catalog first
	@echo "$(BLUE)📦 Seeding vehicle model manifests$(NC)"
	@. .venv/bin/activate && \
	AWS_PROFILE=$(AWS_PROFILE) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) AWS_REGION=$(AWS_REGION) \
	python3 scripts/seed_model_manifests.py
	@echo "$(GREEN)✅ Vehicle models seeded as DRAFT (run activate-vehicle-models after publish-model-manifests)$(NC)"

seed-decoder-rows: ## Write per-model SIGNAL_DECODER# rows for all 7 Meridian models (from seed_meridian_decoder_manifests.py --with-signal-rows)
	@.venv/bin/python scripts/vss_seed_guard.py --stage $(DEPLOYMENT_STAGE) --region $(AWS_REGION) --profile "$(AWS_PROFILE)"
	@echo "$(BLUE)📦 Seeding per-model SIGNAL_DECODER# rows for all 7 Meridian models$(NC)"
	@. .venv/bin/activate && \
	AWS_PROFILE=$(AWS_PROFILE) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) AWS_REGION=$(AWS_REGION) \
	python3 scripts/seed_meridian_decoder_manifests.py --with-signal-rows --apply
	@echo "$(GREEN)✅ Per-model decoder rows seeded (idempotent)$(NC)"

publish-model-manifests: ## Build + publish a DecoderManifest .bin for each of the 7 Meridian models (snapshot-only loop, then staging guard, then publish-pointer loop)
	@echo "$(BLUE)📦 Building per-model decoder manifest binaries (snapshot-only pass)…$(NC)"
	@. .venv/bin/activate && mkdir -p fwe-config && \
	for ref in $$(python3 -c "import yaml; print(' '.join(m['decoderManifestRef'] for m in yaml.safe_load(open('config/fwe_model_manifests.yaml'))['models'].values()))"); do \
	  echo "  → snapshot $$ref"; \
	  AWS_PROFILE=$(AWS_PROFILE) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) AWS_REGION=$(AWS_REGION) \
	  python3 scripts/generate_decoder_manifest.py --stage $(DEPLOYMENT_STAGE) --region $(AWS_REGION) \
	    --manifest $$ref --snapshot-only --out fwe-config/$$ref.bin || exit 1; \
	done
	@echo "$(BLUE)📦 Publish guard: comparing each model's published pointer with the build…$(NC)"
	@# scripts/publish_guard.py reads each model's DECODER#<ref>#1 / CURRENT_BUILD pointer (read-only,
	@# ConsistentRead) and compares its syncId with the sync ID of fwe-config/<ref>.bin just built above.
	@# No pointer (fresh environment) or an equal pointer passes; a pointer the publish loop would move
	@# exits 1, and any error (missing bin, wrong-ref bin, DynamoDB read error) exits 2.  The 2026-12-09
	@# 20:48Z pact holds: a re-publish that moves pointers is opt-in with SKIP_PUBLISH_GUARD=1 (the
	@# move guard in generate_decoder_manifest.py --publish-pointer still checks every car).
	@if [ "$${SKIP_PUBLISH_GUARD:-0}" != "1" ]; then \
	  .venv/bin/python scripts/publish_guard.py --stage $(DEPLOYMENT_STAGE) --region $(AWS_REGION) \
	    --profile "$(AWS_PROFILE)" --bin-dir fwe-config || exit 1; \
	else \
	  echo "$(YELLOW)⚠  publish guard bypassed via SKIP_PUBLISH_GUARD=1 — operator moves pointers on purpose$(NC)"; \
	fi
	@echo "$(BLUE)📦 Publishing per-model decoder manifest pointers (publish-pointer pass)…$(NC)"
	@. .venv/bin/activate && mkdir -p fwe-config && \
	for ref in $$(python3 -c "import yaml; print(' '.join(m['decoderManifestRef'] for m in yaml.safe_load(open('config/fwe_model_manifests.yaml'))['models'].values()))"); do \
	  echo "  → publish $$ref"; \
	  AWS_PROFILE=$(AWS_PROFILE) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) AWS_REGION=$(AWS_REGION) \
	  python3 scripts/generate_decoder_manifest.py --stage $(DEPLOYMENT_STAGE) --region $(AWS_REGION) \
	    --manifest $$ref --publish-pointer --out fwe-config/$$ref.bin || exit 1; \
	done
	@echo "$(GREEN)✅ Per-model decoder manifest binaries built and published (7 models)$(NC)"

activate-vehicle-models: ## Move all 7 Meridian model manifests from DRAFT → ACTIVE (requires decoder rows + published .bin first)
	@echo "$(BLUE)📦 Activating 7 Meridian model manifests (DRAFT → ACTIVE)$(NC)"
	@. .venv/bin/activate && \
	AWS_PROFILE=$(AWS_PROFILE) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) AWS_REGION=$(AWS_REGION) \
	python3 scripts/seed_model_manifests.py --activate
	@echo "$(GREEN)✅ Vehicle models activated (idempotent — safe to re-run)$(NC)"

seed-signal-catalog: ## Seed signal catalog (CAN signals, GPS, ADAS, metadata)
	@.venv/bin/python scripts/vss_seed_guard.py --stage $(DEPLOYMENT_STAGE) --region $(AWS_REGION) --profile "$(AWS_PROFILE)"
	@echo "$(BLUE)📦 Seeding signal catalog$(NC)"
	@. .venv/bin/activate && \
	python3 scripts/seed_signal_catalog.py --stage $(DEPLOYMENT_STAGE) --region $(AWS_REGION) --profile $(AWS_PROFILE) --apply
	@echo "$(GREEN)✅ Signal catalog seeded$(NC)"

.PHONY: critical-campaigns
# Critical events 2b car campaigns (spec 2026-12-10-critical-events-stage-2 decisions 46 and 50; prompt 439).
# Compiles the cms-critical-* campaigns from this checkout's rule rows (seed_critical_events.ROWS) with both
# validators (the Java one needs the Flink module's Maven dependencies, as `make phase4` builds them), then writes
# the templates and attaches them to the cars named. Dry run unless APPLY=1. The Fleet API and the portals refuse
# cms-critical-* names, so this is the only way to put these campaigns on cars. VINS="<VIN> <VIN>" or ALL_FWE_CARS=1
# (with MAX_CARS, default 500), APPLY=1, CONFIRM_PROD=<account-id> on a prod stage, ROLLBACK=<run record> to undo an
# --apply (a dry run too unless APPLY=1). Those are read in the shell. DEPLOYMENT_STAGE, AWS_REGION and AWS_PROFILE
# are make variables: each is passed single-quoted (a ' in it escaped) and checked in the shell before use.
# Pinned by scripts/tests/test_attach_critical_campaigns.py::test_make_target_*.
critical-campaigns: ## Compile and attach the cms-critical-* car campaigns (dry run; VINS="..." or ALL_FWE_CARS=1; APPLY=1 writes; ROLLBACK=<record>)
	@set -ef; \
	stage='$(subst ','\'',$(DEPLOYMENT_STAGE))'; region='$(subst ','\'',$(AWS_REGION))'; profile='$(subst ','\'',$(AWS_PROFILE))'; \
	case "$$stage" in ''|*[!a-z0-9-]*) echo "$(RED)✗ DEPLOYMENT_STAGE '$$stage': lowercase letters, digits and - only$(NC)"; exit 2;; esac; \
	case "$$region" in ''|*[!a-z0-9-]*) echo "$(RED)✗ AWS_REGION '$$region' is not a Region name$(NC)"; exit 2;; esac; \
	case "$$profile" in *[!A-Za-z0-9_.@-]*) echo "$(RED)✗ AWS_PROFILE '$$profile' is not a profile name$(NC)"; exit 2;; esac; \
	if [ -n "$$profile" ]; then export AWS_PROFILE="$$profile"; else unset AWS_PROFILE; fi; \
	args="--stage $$stage --region $$region"; \
	case "$${CONFIRM_PROD:-}$${MAX_CARS:-}" in *[!0-9]*) echo "$(RED)✗ CONFIRM_PROD and MAX_CARS take digits only$(NC)"; exit 2;; esac; \
	if [ -n "$${CONFIRM_PROD:-}" ]; then args="$$args --confirm-prod $${CONFIRM_PROD}"; fi; \
	case "$${APPLY:-0}" in 0|1) ;; *) echo "$(RED)✗ APPLY is 1 or unset$(NC)"; exit 2;; esac; \
	if [ "$${APPLY:-0}" = "1" ]; then args="$$args --apply"; fi; \
	if [ -n "$${ROLLBACK:-}" ]; then \
	  echo "$(BLUE)↩  Rolling back the critical-campaigns run $${ROLLBACK}$(NC)"; \
	  .venv/bin/python scripts/attach_critical_campaigns.py $$args --rollback "$${ROLLBACK}"; \
	  exit 0; \
	fi; \
	case "$${ALL_FWE_CARS:-0}" in 0|1) ;; *) echo "$(RED)✗ ALL_FWE_CARS is 1 or unset$(NC)"; exit 2;; esac; \
	if [ "$${ALL_FWE_CARS:-0}" = "1" ] && [ -n "$${VINS:-}" ]; then echo "$(RED)✗ set VINS or ALL_FWE_CARS=1, not both$(NC)"; exit 2; fi; \
	if [ "$${ALL_FWE_CARS:-0}" = "1" ]; then args="$$args --all-fwe-cars --max-cars $${MAX_CARS:-500}"; \
	elif [ -n "$${VINS:-}" ]; then for v in $${VINS}; do \
	    case "$$v" in *[!A-Za-z0-9]*) echo "$(RED)✗ VINS: '$$v' is not a VIN (letters and digits only)$(NC)"; exit 2;; esac; \
	    args="$$args --vin $$v"; done; \
	else echo "$(RED)✗ name the cars: VINS=\"<VIN> <VIN>\" or ALL_FWE_CARS=1$(NC)"; exit 2; fi; \
	out=$$(mktemp -d "$${TMPDIR:-/tmp}/cms-critical-campaigns.XXXXXX"); \
	trap 'rm -rf "$$out"' EXIT; \
	echo "$(BLUE)📦 Compiling the cms-critical-* car campaigns (Python and Java validators)$(NC)"; \
	.venv/bin/python scripts/compile_critical_campaigns.py --out-dir "$$out/compiled"; \
	echo "$(BLUE)📦 Attaching them in cms-$$stage-campaigns ($$region)$(NC)"; \
	.venv/bin/python scripts/attach_critical_campaigns.py $$args --in-dir "$$out/compiled"

seed-event-catalog: ## Seed event catalog (safety + maintenance event definitions)
	@echo "$(BLUE)📦 Seeding event catalog$(NC)"
	@. .venv/bin/activate && \
	python3 scripts/seed_event_catalog.py --stage $(DEPLOYMENT_STAGE) --region $(AWS_REGION) --profile $(AWS_PROFILE) --apply
	@echo "$(GREEN)✅ Event catalog seeded$(NC)"

seed-fleet-enrollment: ## Reconcile fleet enrollment with vehicles.fleetId (adds missing rows, removes rows for vehicles that moved fleet)
	@echo "$(BLUE)📦 Reconciling fleet enrollment table$(NC)"
	@# AWS_REGION is passed explicitly: the script falls back to us-east-1 when it is unset,
	@# and staging lives in us-west-2. issues/2026-09-30-meridian-fleets-have-no-fleet-enrollment-rows/
	@. .venv/bin/activate && \
	AWS_PROFILE=$(AWS_PROFILE) AWS_REGION=$(AWS_REGION) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) \
	python3 scripts/seed_fleet_enrollment.py
	@echo "$(GREEN)✅ Fleet enrollment table reconciled$(NC)"

seed-generic-fleets: ## Seed generic demo fleets/vehicles/enrollment (public-mirror default; non-branded synthetic content)
	@echo "$(BLUE)📦 Seeding generic demo fleets$(NC)"
	@cd $(CURDIR)/.. && AWS_REGION=$(AWS_REGION) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) AWS_PROFILE=$(AWS_PROFILE) \
	python3 deployment/scripts/seed_generic_fleets.py
	@echo "$(GREEN)✅ Generic demo fleets seeded$(NC)"

seed-vfo-actions: ## (Retired 2026-09-06) VFO action-queue seeding — spec 2026-09-05-cms-vfo-teardown retired the Bedrock Agents stack, and the action-queue table itself was deleted on 2026-10-05. Target left as a no-op stub for backward compatibility of CI callers.
	@echo "$(YELLOW)⚠️  seed-vfo-actions is a no-op — VFO Tier 2 retired 2026-09-06 (spec 2026-09-05-cms-vfo-teardown)$(NC)"

seed-decision-journal: ## (Retired 2026-09-06) VFO decision-journal seeding — see seed-vfo-actions above; table remains, consumers moved to Tier 1.
	@echo "$(YELLOW)⚠️  seed-decision-journal is a no-op — VFO Tier 2 retired 2026-09-06 (spec 2026-09-05-cms-vfo-teardown)$(NC)"

configure-flink: ## Configure Flink applications - JAR rotation only (property maps now sourced from CDK; deploy via `cdk deploy cms-$(DEPLOYMENT_STAGE)-flink`)
	@.venv/bin/python scripts/flink_own_key_guard.py --stage $(DEPLOYMENT_STAGE) --region $(AWS_REGION) --profile "$(AWS_PROFILE)"
	@echo "$(BLUE)🔧 Configuring Flink applications (JAR rotation only)...$(NC)"
	@echo "Building JAR from source and pointing applications at the new artifact."
	@echo "$(YELLOW)Note: property maps, VPC configuration, and monitoring are now sourced from CDK (spec 2026-06-08-cms-flink-cfn-config-keys-fix). Run \`cdk deploy cms-$(DEPLOYMENT_STAGE)-flink\` for those changes.$(NC)"
	@echo "$(BLUE)🔨 Building Flink JAR via build.sh (also stages the .zip asset for CDK BucketDeployment)...$(NC)"
	@cd ../modules/flink && bash build.sh
	@echo "$(GREEN)✅ JAR built successfully$(NC)"
	@echo "$(BLUE)📤 Uploading JAR to S3...$(NC)"
	@BUCKET_NAME=$$(aws cloudformation describe-stacks --stack-name cms-$(DEPLOYMENT_STAGE)-flink --query 'Stacks[0].Outputs[?OutputKey==`FlinkJarBucketOutput`].OutputValue' --output text --profile $(AWS_PROFILE)); \
	cd ../modules/flink && \
	aws s3 cp target/cms-telemetry-processor-1.0.0.jar s3://$$BUCKET_NAME/jars/cms-telemetry-processor-1.0.0.zip --profile $(AWS_PROFILE)
	@echo "$(GREEN)✅ JAR uploaded to S3$(NC)"
	@BUCKET_NAME=$$(aws cloudformation describe-stacks --stack-name cms-$(DEPLOYMENT_STAGE)-flink --query 'Stacks[0].Outputs[?OutputKey==`FlinkJarBucketOutput`].OutputValue' --output text --profile $(AWS_PROFILE)); \
	echo '{"ApplicationCodeConfigurationUpdate":{"CodeContentUpdate":{"S3ContentLocationUpdate":{"BucketARNUpdate":"arn:aws:s3:::'$$BUCKET_NAME'","FileKeyUpdate":"jars/cms-telemetry-processor-1.0.0.zip"}},"CodeContentTypeUpdate":"ZIPFILE"}}' > /tmp/flink-jar-update.json; \
	aws kinesisanalyticsv2 list-applications --region $(AWS_REGION) --profile $(AWS_PROFILE) --query 'ApplicationSummaries[?contains(ApplicationName, `cms-$(DEPLOYMENT_STAGE)-flink`)].ApplicationName' --output text | tr '\t' '\n' | while read app; do \
		if [ -n "$$app" ]; then \
			echo "Rotating JAR for application: $$app"; \
			CURRENT_VERSION=$$(aws kinesisanalyticsv2 describe-application --application-name "$$app" --region $(AWS_REGION) --profile $(AWS_PROFILE) --query 'ApplicationDetail.ApplicationVersionId' --output text); \
			aws kinesisanalyticsv2 update-application --application-name "$$app" --current-application-version-id $$CURRENT_VERSION --region $(AWS_REGION) --profile $(AWS_PROFILE) --application-configuration-update file:///tmp/flink-jar-update.json >/dev/null 2>&1 && echo "✅ Updated JAR for $$app" || echo "❌ Failed to update JAR for $$app"; \
		fi; \
	done; \
	rm -f /tmp/flink-jar-update.json
	@echo "Starting applications..."
	@aws kinesisanalyticsv2 list-applications --region $(AWS_REGION) --profile $(AWS_PROFILE) --query 'ApplicationSummaries[?contains(ApplicationName, `cms-$(DEPLOYMENT_STAGE)-flink`)].ApplicationName' --output text | tr '\t' '\n' | while read app; do \
		if [ -n "$$app" ]; then \
			echo "Starting application: $$app"; \
			aws kinesisanalyticsv2 start-application --application-name "$$app" --region $(AWS_REGION) --profile $(AWS_PROFILE) --run-configuration '{"ApplicationRestoreConfiguration":{"ApplicationRestoreType":"SKIP_RESTORE_FROM_SNAPSHOT"}}' >/dev/null 2>&1 && echo "✅ Started $$app" || echo "❌ Failed to start $$app"; \
		fi; \
	done
	@echo "$(GREEN)✅ Flink JAR rotation complete (property maps sourced from CDK)$(NC)"

deploy-flink-fast: ## ⚡ Fast Flink redeploy (~7 min vs ~45 min): force-stop apps → phase4 → UpdateApplication → start with SKIP_RESTORE
	@.venv/bin/python scripts/flink_own_key_guard.py --stage $(DEPLOYMENT_STAGE) --region $(AWS_REGION) --profile "$(AWS_PROFILE)"
	@# Why this exists: each `cdk deploy cms-{stage}-flink` triggers
	@# UpdateApplication on all Flink apps (typed-property re-serialization
	@# from spec 2026-06-08-cms-flink-cfn-config-keys-fix + BucketDeployment
	@# asset-hash propagation). KDA's pre-update snapshot on a RUNNING app
	@# takes 3-5 min; serialized via the DependsOn chain, that compounds to
	@# ~45 min for the Flink portion of any deploy. KDA UpdateApplication on
	@# a STOPPED/READY app skips the snapshot entirely (~30s). Force-stopping
	@# apps before the deploy turns 45 min into ~7 min.
	@#
	@# When to use: any cms-{stage}-flink redeploy that's not the very
	@# first deploy. Discovered 2026-06-12 during the v0.2.3 publish-gate
	@# validation cycle (issues/2026-06-11-flink-stack-deploy-blockers
	@# § "force-stop discipline").
	@#
	@# 2026-09-25 revisions closed two gaps found during the flink-guards
	@# fix deploy (issues/2026-06-22-flink-campaign-sync-processor-*):
	@#
	@#   (1) INCLUDES campaign-sync-processor. It lives in the FleetWise
	@#       stack (cms-{stage}-fwe-telemetry) but shares the same JAR
	@#       bucket via Fn.import_value(cms-{stage}-flink-jar-*). Excluding
	@#       it silently made the fast-deploy a no-op for any change to
	@#       CampaignSyncProcessor.class — operator would think the deploy
	@#       landed when only the S3 JAR was updated. The prior exclusion
	@#       was a scope self-imposition, not a technical constraint.
	@#
	@#   (2) Calls UpdateApplication with an explicit S3 ObjectVersion after
	@#       phase4. Empirically verified that `start-application` alone
	@#       does NOT force KDA to reload the JAR when the S3 object was
	@#       updated behind KDA's cached CodeMD5. The cdk deploy in phase4
	@#       does NOT call UpdateApplication either — CFN sees no drift on
	@#       the Application resource because CodeContent.S3ContentLocation
	@#       (bucket+key) is unchanged; only the underlying S3 object
	@#       changed. UpdateApplication with ObjectVersionUpdate is the
	@#       only deterministic way to force JAR reload.
	@#
	@# Trade-off: ~5 min Flink-processing interruption (up from ~3 min for
	@# the 9-app version) while apps are stopped. Fine for staging; if a
	@# genuine "flink-stack only" deploy ever needs to leave
	@# campaign-sync-processor untouched, factor out the exclusion behind an
	@# env-var toggle rather than reverting these changes.
	@echo "$(BLUE)⚡ Fast Flink deploy: force-stop → phase4 → UpdateApplication → start$(NC)"
	@echo "$(YELLOW)⏸  Step 1/4: clean-stop critical-event-engine (snapshot preserved); force-stop remaining flink-* apps$(NC)"
	@# W10: CE engine uses a clean stop (no --force) so KDA takes a fresh snapshot before
	@# stopping. start-critical-event-engine then restores from RESTORE_FROM_LATEST_SNAPSHOT.
	@# A force-stop takes no snapshot; the next restart would replay the topic from an older
	@# snapshot (possibly days old) into history episodes — the incident class D1 cites.
	@CE_APP=cms-$(DEPLOYMENT_STAGE)-flink-critical-event-engine; \
	ce_status=$$(aws kinesisanalyticsv2 describe-application --application-name $$CE_APP \
		--region $(AWS_REGION) --profile $(AWS_PROFILE) \
		--query 'ApplicationDetail.ApplicationStatus' --output text 2>/dev/null); \
	if [ "$$ce_status" = "RUNNING" ]; then \
		aws kinesisanalyticsv2 stop-application --application-name $$CE_APP \
			--region $(AWS_REGION) --profile $(AWS_PROFILE) >/dev/null 2>&1 && \
			echo "  ↓ critical-event-engine → STOPPING (clean stop, snapshot taken)" || \
			echo "  ⚠ critical-event-engine clean stop failed"; \
	else \
		echo "  · critical-event-engine status=$$ce_status (skip clean stop)"; \
	fi
	@aws kinesisanalyticsv2 list-applications \
		--region $(AWS_REGION) --profile $(AWS_PROFILE) \
		--query "ApplicationSummaries[?starts_with(ApplicationName,'cms-$(DEPLOYMENT_STAGE)-flink-') && ApplicationName != 'cms-$(DEPLOYMENT_STAGE)-flink-critical-event-engine'].ApplicationName" \
		--output text 2>/dev/null | tr '\t' '\n' | while read app; do \
		if [ -n "$$app" ]; then \
			status=$$(aws kinesisanalyticsv2 describe-application --application-name $$app \
				--region $(AWS_REGION) --profile $(AWS_PROFILE) \
				--query 'ApplicationDetail.ApplicationStatus' --output text 2>/dev/null); \
			if [ "$$status" = "RUNNING" ]; then \
				aws kinesisanalyticsv2 stop-application --application-name $$app --force \
					--region $(AWS_REGION) --profile $(AWS_PROFILE) >/dev/null 2>&1 && \
					echo "  ↓ $${app##cms-$(DEPLOYMENT_STAGE)-flink-} → FORCE_STOPPING" || \
					echo "  ⚠ $${app##cms-$(DEPLOYMENT_STAGE)-flink-} stop failed"; \
			else \
				echo "  · $${app##cms-$(DEPLOYMENT_STAGE)-flink-} already $$status (skip)"; \
			fi; \
		fi; \
	done
	@echo "$(YELLOW)⏳ Polling until all apps reach READY/STOPPED ...$(NC)"
	@for i in $$(seq 1 30); do \
		pending=$$(aws kinesisanalyticsv2 list-applications \
			--region $(AWS_REGION) --profile $(AWS_PROFILE) \
			--query "length(ApplicationSummaries[?starts_with(ApplicationName,'cms-$(DEPLOYMENT_STAGE)-flink-') && ApplicationStatus != 'READY' && ApplicationStatus != 'STOPPED'])" \
			--output text 2>/dev/null); \
		if [ "$$pending" = "0" ]; then \
			echo "$(GREEN)  ✅ All apps READY$(NC)"; \
			break; \
		fi; \
		echo "    pending=$$pending ..."; \
		sleep 15; \
	done
	@echo "$(BLUE)🚀 Step 2/4: phase4 (build.sh + cdk deploy cms-$(DEPLOYMENT_STAGE)-flink)$(NC)"
	@# Step 1 stopped every app. If phase4 fails, start them again on the old
	@# JAR before failing, rather than leaving stream processing down.
	@# issues/2026-10-01-phase4-flink-deploy-federate-guard/
	@$(MAKE) phase4 AWS_PROFILE=$(AWS_PROFILE) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) AWS_REGION=$(AWS_REGION) || { \
		echo "$(RED)✗ phase4 failed — restarting the stopped apps on their current JAR$(NC)"; \
		$(MAKE) start-flink-apps AWS_PROFILE=$(AWS_PROFILE) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) AWS_REGION=$(AWS_REGION); \
		exit 1; }
	@echo "$(BLUE)🔄 Step 3/4: UpdateApplication with new S3 ObjectVersion (force JAR reload — see 2026-06-22-flink-campaign-sync-processor-non-paginated-scan/summary.md § Deploy discovery)$(NC)"
	@JAR_BUCKET=$$(aws cloudformation describe-stacks --stack-name cms-$(DEPLOYMENT_STAGE)-flink \
		--region $(AWS_REGION) --profile $(AWS_PROFILE) \
		--query 'Stacks[0].Outputs[?OutputKey==`FlinkJarBucketOutput`].OutputValue' --output text 2>/dev/null); \
	JAR_KEY=$$(aws cloudformation describe-stacks --stack-name cms-$(DEPLOYMENT_STAGE)-flink \
		--region $(AWS_REGION) --profile $(AWS_PROFILE) \
		--query 'Stacks[0].Outputs[?OutputKey==`FlinkJarS3Key`].OutputValue' --output text 2>/dev/null); \
	NEW_VERSION=$$(aws s3api head-object --bucket $$JAR_BUCKET --key $$JAR_KEY \
		--region $(AWS_REGION) --profile $(AWS_PROFILE) \
		--query 'VersionId' --output text 2>/dev/null); \
	if [ -z "$$NEW_VERSION" ] || [ "$$NEW_VERSION" = "None" ] || [ "$$NEW_VERSION" = "null" ]; then \
		echo "$(RED)  ✗ Failed to resolve new JAR ObjectVersion (bucket=$$JAR_BUCKET key=$$JAR_KEY). Skipping UpdateApplication — apps may boot with stale JAR.$(NC)"; \
	else \
		echo "$(YELLOW)  → new S3 ObjectVersion: $$NEW_VERSION$(NC)"; \
		aws kinesisanalyticsv2 list-applications \
			--region $(AWS_REGION) --profile $(AWS_PROFILE) \
			--query "ApplicationSummaries[?starts_with(ApplicationName,'cms-$(DEPLOYMENT_STAGE)-flink-')].ApplicationName" \
			--output text 2>/dev/null | tr '\t' '\n' | while read app; do \
			if [ -n "$$app" ]; then \
				cur_ver=$$(aws kinesisanalyticsv2 describe-application --application-name $$app \
					--region $(AWS_REGION) --profile $(AWS_PROFILE) \
					--query 'ApplicationDetail.ApplicationVersionId' --output text 2>/dev/null); \
				if [ -z "$$cur_ver" ] || [ "$$cur_ver" = "None" ]; then \
					echo "  ⚠ $${app##cms-$(DEPLOYMENT_STAGE)-flink-} could not resolve current version, skipping"; \
				else \
					aws kinesisanalyticsv2 update-application \
						--application-name $$app \
						--current-application-version-id $$cur_ver \
						--region $(AWS_REGION) --profile $(AWS_PROFILE) \
						--application-configuration-update "{\"ApplicationCodeConfigurationUpdate\":{\"CodeContentUpdate\":{\"S3ContentLocationUpdate\":{\"ObjectVersionUpdate\":\"$$NEW_VERSION\"}}}}" \
						>/dev/null 2>&1 && \
						echo "  ✓ $${app##cms-$(DEPLOYMENT_STAGE)-flink-} v$$cur_ver → v$$((cur_ver+1)) (ObjectVersion=$$NEW_VERSION)" || \
						echo "  ⚠ $${app##cms-$(DEPLOYMENT_STAGE)-flink-} UpdateApplication failed (may already be at this ObjectVersion)"; \
				fi; \
			fi; \
		done; \
		echo "$(YELLOW)⏳ Polling until all apps reach READY after UpdateApplication ...$(NC)"; \
		for i in $$(seq 1 20); do \
			pending=$$(aws kinesisanalyticsv2 list-applications \
				--region $(AWS_REGION) --profile $(AWS_PROFILE) \
				--query "length(ApplicationSummaries[?starts_with(ApplicationName,'cms-$(DEPLOYMENT_STAGE)-flink-') && ApplicationStatus == 'UPDATING'])" \
				--output text 2>/dev/null); \
			if [ "$$pending" = "0" ]; then \
				echo "$(GREEN)  ✅ All apps READY after UpdateApplication$(NC)"; \
				break; \
			fi; \
			echo "    updating=$$pending ..."; \
			sleep 10; \
		done; \
	fi
	@echo "$(BLUE)▶️  Step 4/4: starting all apps (SKIP_RESTORE_FROM_SNAPSHOT, 5s spacing for KDA throttle)$(NC)"
	@# T3.3: critical-event-engine excluded; start-critical-event-engine called after.
	@aws kinesisanalyticsv2 list-applications \
		--region $(AWS_REGION) --profile $(AWS_PROFILE) \
		--query "ApplicationSummaries[?starts_with(ApplicationName,'cms-$(DEPLOYMENT_STAGE)-flink-') && ApplicationName != 'cms-$(DEPLOYMENT_STAGE)-flink-critical-event-engine'].ApplicationName" \
		--output text 2>/dev/null | tr '\t' '\n' | while read app; do \
		if [ -n "$$app" ]; then \
			status=$$(aws kinesisanalyticsv2 describe-application --application-name $$app \
				--region $(AWS_REGION) --profile $(AWS_PROFILE) \
				--query 'ApplicationDetail.ApplicationStatus' --output text 2>/dev/null); \
			if [ "$$status" = "READY" ]; then \
				aws kinesisanalyticsv2 start-application --application-name $$app \
					--run-configuration '{"ApplicationRestoreConfiguration":{"ApplicationRestoreType":"SKIP_RESTORE_FROM_SNAPSHOT"}}' \
					--region $(AWS_REGION) --profile $(AWS_PROFILE) >/dev/null 2>&1 && \
					echo "  ▶ $${app##cms-$(DEPLOYMENT_STAGE)-flink-} → STARTING" || \
					echo "  ⚠ $${app##cms-$(DEPLOYMENT_STAGE)-flink-} start failed"; \
				sleep 5; \
			else \
				echo "  · $${app##cms-$(DEPLOYMENT_STAGE)-flink-} status=$$status (skip start)"; \
			fi; \
		fi; \
	done
	@$(MAKE) start-critical-event-engine \
		AWS_PROFILE=$(AWS_PROFILE) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) AWS_REGION=$(AWS_REGION)
	@echo "$(GREEN)✅ Fast deploy complete. Apps starting async — ~3 min to RUNNING. Verify via:$(NC)"
	@echo "$(GREEN)   aws kinesisanalyticsv2 list-applications --query 'ApplicationSummaries[?starts_with(ApplicationName,\`cms-$(DEPLOYMENT_STAGE)-flink-\`)].[ApplicationName,ApplicationStatus,ApplicationVersionId]' --output table --region $(AWS_REGION) --profile $(AWS_PROFILE)$(NC)"

# ---------------------------------------------------------------------------
# FW Telemetry Processor own-key / shared-key management (spec 2026-12-07-vss-6-1-signal-alignment § D8)
#
# These two targets surgically update ONE app, cms-{stage}-flink-$(FLINK_APP)
# — never a loop over all cms-{stage}-flink-* apps. FLINK_APP defaults to
# fw-telemetry-processor (own key fw-processor/); FLINK_APP=oem-telemetry-processor
# moves the OEM app, which runs the same shared JAR, to oem-processor/, and
# FLINK_APP=trip-processor moves TripProcessor (same shared JAR) to trip-processor/
# (D7 step 4; review g3d4b cycle 3 W2, user option b), each back to jars/ at step 6.
# Any other FLINK_APP value is a parse-time error.
#
# Required IAM actions (for the operator role / AWS_PROFILE):
#   kinesisanalyticsv2:DescribeApplication  on the cms-{stage}-flink-$(FLINK_APP) app ARN
#   kinesisanalyticsv2:UpdateApplication    on the cms-{stage}-flink-$(FLINK_APP) app ARN
#   kinesisanalyticsv2:StartApplication     on the cms-{stage}-flink-$(FLINK_APP) app ARN
#   kinesisanalyticsv2:StopApplication, ListApplicationSnapshots          (flink_stop_for_update.py)
#   kinesisanalyticsv2:ListApplicationVersions, DescribeApplicationVersion (flink_pre_move_version.py)
#   cloudformation:DescribeStacks           on arn:aws:cloudformation:*:*:stack/cms-{stage}-flink/*
#   s3:PutObject, s3:GetObjectVersion       on arn:aws:s3:::{jar-bucket}/{fw,oem,trip}-processor/*  (fw-processor-own-key only)
#   s3:ListObjectVersions, s3:HeadObject    on arn:aws:s3:::{jar-bucket}/jars/*          (rollback-version lookup; fw-processor-shared-key MD5 verify)
#   s3:PutObject                            on arn:aws:s3:::{jar-bucket}/jars/cms-telemetry-processor-1.0.0.zip  (fw-processor-shared-key UPLOAD=1 only)
# ---------------------------------------------------------------------------

# Seconds a READY app's latest snapshot may be old for a rerun of fw-processor-own-key/-shared-key to restore it
# (flink_stop_for_update.py; a RUNNING app is always stopped cleanly and restored from that stop's snapshot).
MAX_READY_SNAPSHOT_AGE ?= 1800

fw-processor-own-key: ## Move fw-telemetry-processor to its own JAR object (write-once). Use UPLOAD=1 to upload current tree's JAR, or OBJECT_VERSION=<path-ver> to point at an existing fw-processor/<path-ver>/ object.
	@.venv/bin/python scripts/flink_own_key_guard.py --stage $(DEPLOYMENT_STAGE) --region $(AWS_REGION) --profile "$(AWS_PROFILE)" --allow-app cms-$(DEPLOYMENT_STAGE)-flink-fw-telemetry-processor --allow-app cms-$(DEPLOYMENT_STAGE)-flink-oem-telemetry-processor --allow-app cms-$(DEPLOYMENT_STAGE)-flink-trip-processor
	@set -e; \
	APP="cms-$(DEPLOYMENT_STAGE)-flink-$(FLINK_APP)"; \
	echo "$(BLUE)🔑 fw-processor-own-key: targeting $$APP$(NC)"; \
	echo "$(YELLOW)Step 1/5: Resolving JAR bucket from CloudFormation...$(NC)"; \
	JAR_BUCKET=$$(aws cloudformation describe-stacks \
		--stack-name cms-$(DEPLOYMENT_STAGE)-flink \
		--region $(AWS_REGION) --profile $(AWS_PROFILE) \
		--query 'Stacks[0].Outputs[?OutputKey==`FlinkJarBucketOutput`].OutputValue' \
		--output text 2>/dev/null); \
	if [ -z "$$JAR_BUCKET" ] || [ "$$JAR_BUCKET" = "None" ]; then \
		echo "$(RED)ERROR: Could not resolve FlinkJarBucketOutput from cms-$(DEPLOYMENT_STAGE)-flink stack.$(NC)"; exit 1; \
	fi; \
	echo "  JAR bucket: $$JAR_BUCKET"; \
	echo "$(YELLOW)Step 2/5: Recording rollback version from current app config...$(NC)"; \
	APP_DESC_JSON=$$(aws kinesisanalyticsv2 describe-application \
		--application-name "$$APP" \
		--region $(AWS_REGION) --profile $(AWS_PROFILE) \
		--output json 2>/dev/null); \
	CUR_OBJ_VER=$$(echo "$$APP_DESC_JSON" | .venv/bin/python -c \
		"import json,sys; d=json.load(sys.stdin); \
		loc=d['ApplicationDetail']['ApplicationConfigurationDescription']['ApplicationCodeConfigurationDescription']['CodeContentDescription'].get('S3ApplicationCodeLocationDescription',{}); \
		v=loc.get('ObjectVersion') or ''; \
		print(v if v and v != 'None' else '')" 2>/dev/null); \
	CUR_FILE_KEY=$$(echo "$$APP_DESC_JSON" | .venv/bin/python -c \
		"import json,sys; d=json.load(sys.stdin); \
		print(d['ApplicationDetail']['ApplicationConfigurationDescription']['ApplicationCodeConfigurationDescription']['CodeContentDescription'].get('S3ApplicationCodeLocationDescription',{}).get('FileKey',''))" 2>/dev/null || true); \
	if [ -n "$$CUR_FILE_KEY" ] && [ "$${CUR_FILE_KEY#jars/}" = "$$CUR_FILE_KEY" ]; then \
		ROLLBACK_VER=$$(.venv/bin/python scripts/flink_pre_move_version.py --app "$$APP" --region $(AWS_REGION) --profile "$(AWS_PROFILE)" || true); \
		echo "  already on an own key ($$CUR_FILE_KEY): rollback = its last jars/ version before the move, $$ROLLBACK_VER (review p243 c7 S6)"; \
	elif [ -n "$$CUR_OBJ_VER" ]; then \
		ROLLBACK_VER="$$CUR_OBJ_VER"; \
		echo "  current ObjectVersion: $$ROLLBACK_VER (rollback key — this is already on its own key or shared key with explicit version)"; \
	else \
		echo "  no explicit ObjectVersion on app; matching shared-key by CodeMD5..."; \
		CODE_MD5=$$(echo "$$APP_DESC_JSON" | .venv/bin/python -c \
			"import json,sys; d=json.load(sys.stdin); \
			print(d['ApplicationDetail']['ApplicationConfigurationDescription']['ApplicationCodeConfigurationDescription']['CodeContentDescription'].get('CodeMD5',''))" 2>/dev/null); \
		echo "  CodeMD5=$$CODE_MD5"; \
		ROLLBACK_VER=""; \
		TMPF=$$(mktemp); \
		aws s3api list-object-versions \
			--bucket "$$JAR_BUCKET" \
			--prefix jars/cms-telemetry-processor-1.0.0.zip \
			--region $(AWS_REGION) --profile $(AWS_PROFILE) \
			--query 'Versions[].VersionId' --output text 2>/dev/null | tr '\t' '\n' | \
		while IFS= read -r ver; do \
			[ -z "$$ver" ] && continue; \
			ETAG=$$(aws s3api head-object \
				--bucket "$$JAR_BUCKET" \
				--key jars/cms-telemetry-processor-1.0.0.zip \
				--version-id "$$ver" \
				--region $(AWS_REGION) --profile $(AWS_PROFILE) \
				--query 'ETag' --output text 2>/dev/null | tr -d '"'); \
			case "$$ETAG" in *-*) \
				ETAG=$$(.venv/bin/python scripts/s3_version_md5.py --bucket "$$JAR_BUCKET" --key jars/cms-telemetry-processor-1.0.0.zip --version-id "$$ver" --region $(AWS_REGION) --profile "$(AWS_PROFILE)" || true); \
				echo "  VersionId=$$ver: multipart ETag, downloaded MD5=$$ETAG (prompt 358)";; \
			esac; \
			if [ -n "$$ETAG" ] && [ "$$ETAG" = "$$CODE_MD5" ]; then \
				echo "$$ver" > "$$TMPF"; \
				echo "  matched shared-key VersionId=$$ver (ETag=$$ETAG)"; \
				break; \
			fi; \
		done; \
		ROLLBACK_VER=$$(cat "$$TMPF" 2>/dev/null || true); \
		rm -f "$$TMPF"; \
	fi; \
	if [ -z "$$ROLLBACK_VER" ]; then \
		echo "$(RED)ERROR: Could not determine rollback version for $$APP. Refusing to update.$(NC)"; \
		echo "       Inspect: aws s3api list-object-versions --bucket $$JAR_BUCKET --prefix jars/cms-telemetry-processor-1.0.0.zip --region $(AWS_REGION) --profile $(AWS_PROFILE) --query 'Versions[-5:].[VersionId,LastModified]' --output table"; \
		exit 1; \
	fi; \
	echo "$(GREEN)  Rollback version: $$ROLLBACK_VER$(NC)"; \
	echo "$(YELLOW)Step 3/5: Resolving own-key JAR location...$(NC)"; \
	if [ "$(UPLOAD)" = "1" ]; then \
		FW_PATH_VER=$$(git rev-parse --short HEAD 2>/dev/null || date +%Y%m%d%H%M%S); \
		FW_KEY="$(FLINK_OWN_PREFIX)/$$FW_PATH_VER/cms-telemetry-processor-1.0.0.zip"; \
		JAR_LOCAL="../modules/flink/target/cms-telemetry-processor-1.0.0.zip"; \
		if [ ! -f "$$JAR_LOCAL" ]; then \
			echo "$(RED)ERROR: $$JAR_LOCAL not found. Build the Flink module first (cd modules/flink && bash build.sh).$(NC)"; exit 1; \
		fi; \
		echo "  Uploading $$JAR_LOCAL → s3://$$JAR_BUCKET/$$FW_KEY"; \
		echo "  (write-once: --if-none-match '*' — re-running the same commit SHA fails; use a fresh commit or OBJECT_VERSION=<path-ver>)"; \
		UPLOAD_OUT=$$(aws s3api put-object \
			--bucket "$$JAR_BUCKET" \
			--key "$$FW_KEY" \
			--body "$$JAR_LOCAL" \
			--if-none-match '*' \
			--region $(AWS_REGION) --profile $(AWS_PROFILE) \
			--output json 2>&1); \
		UPLOAD_RC=$$?; \
		if [ $$UPLOAD_RC -ne 0 ]; then \
			echo "$(RED)ERROR: put-object failed (rc=$$UPLOAD_RC). Key may already exist — use OBJECT_VERSION=$$FW_PATH_VER to point at the existing object, or commit a new change.$(NC)"; \
			echo "$$UPLOAD_OUT"; exit 1; \
		fi; \
		OWN_KEY_VER=$$(echo "$$UPLOAD_OUT" | .venv/bin/python -c "import json,sys; print(json.load(sys.stdin).get('VersionId',''))" 2>/dev/null); \
		echo "$(GREEN)  Uploaded: s3://$$JAR_BUCKET/$$FW_KEY (S3 VersionId=$$OWN_KEY_VER)$(NC)"; \
	elif [ -n "$(OBJECT_VERSION)" ]; then \
		FW_KEY="$(FLINK_OWN_PREFIX)/$(OBJECT_VERSION)/cms-telemetry-processor-1.0.0.zip"; \
		OWN_KEY_VER=$$(aws s3api head-object \
			--bucket "$$JAR_BUCKET" \
			--key "$$FW_KEY" \
			--region $(AWS_REGION) --profile $(AWS_PROFILE) \
			--query 'VersionId' --output text 2>/dev/null); \
		if [ -z "$$OWN_KEY_VER" ] || [ "$$OWN_KEY_VER" = "None" ]; then \
			echo "$(RED)ERROR: Could not resolve S3 VersionId for s3://$$JAR_BUCKET/$$FW_KEY. Does the object exist?$(NC)"; exit 1; \
		fi; \
		echo "  Using existing own-key: $$FW_KEY (S3 VersionId=$$OWN_KEY_VER)"; \
	else \
		echo "$(RED)ERROR: Set OBJECT_VERSION=<path-ver> (existing $(FLINK_OWN_PREFIX)/<path-ver>/ object) or UPLOAD=1 (upload current tree JAR).$(NC)"; exit 1; \
	fi; \
	echo "$(YELLOW)Step 4/5: UpdateApplication → StartApplication (RESTORE_FROM_LATEST_SNAPSHOT)...$(NC)"; \
	.venv/bin/python scripts/flink_stop_for_update.py --app "$$APP" --region $(AWS_REGION) --profile "$(AWS_PROFILE)" --max-ready-snapshot-age $(MAX_READY_SNAPSHOT_AGE); \
	CUR_VER_ID=$$(aws kinesisanalyticsv2 describe-application \
		--application-name "$$APP" \
		--region $(AWS_REGION) --profile $(AWS_PROFILE) \
		--query 'ApplicationDetail.ApplicationVersionId' \
		--output text 2>/dev/null || true); \
	case "$$CUR_VER_ID" in ""|None|*[!0-9]*) echo "$(RED)ERROR: could not read $$APP's ApplicationVersionId after the stop; the app is READY and not running. Rerun this target (the READY path restores the stop's snapshot).$(NC)"; exit 1 ;; esac; \
	aws kinesisanalyticsv2 update-application \
		--application-name "$$APP" \
		--current-application-version-id "$$CUR_VER_ID" \
		--region $(AWS_REGION) --profile $(AWS_PROFILE) \
		--application-configuration-update "{\"ApplicationCodeConfigurationUpdate\":{\"CodeContentTypeUpdate\":\"ZIPFILE\",\"CodeContentUpdate\":{\"S3ContentLocationUpdate\":{\"BucketARNUpdate\":\"arn:aws:s3:::$$JAR_BUCKET\",\"FileKeyUpdate\":\"$$FW_KEY\",\"ObjectVersionUpdate\":\"$$OWN_KEY_VER\"}}}}"; \
	echo "  UpdateApplication submitted for $$APP; waiting for READY at a version above $$CUR_VER_ID..."; \
	UPD_OK=""; \
	for i in $$(seq 1 60); do \
		UPD=$$(aws kinesisanalyticsv2 describe-application \
			--application-name "$$APP" \
			--region $(AWS_REGION) --profile $(AWS_PROFILE) \
			--query '[ApplicationDetail.ApplicationStatus,ApplicationDetail.ApplicationVersionId]' \
			--output text 2>/dev/null || true); \
		UPD_ST=$$(echo "$$UPD" | awk '{print $$1}'); UPD_VER=$$(echo "$$UPD" | awk '{print $$2}'); \
		if [ "$$UPD_ST" = "READY" ] && [ -n "$$UPD_VER" ] && [ "$$UPD_VER" -gt "$$CUR_VER_ID" ] 2>/dev/null; then UPD_OK=1; break; fi; \
		echo "  [$${i}/60] $$UPD_ST v$$UPD_VER ..."; sleep 5; \
	done; \
	if [ -z "$$UPD_OK" ]; then echo "$(RED)ERROR: $$APP not READY at a new version after the update (last: $$UPD). Not starting.$(NC)"; exit 1; fi; \
	echo "  Starting with RESTORE_FROM_LATEST_SNAPSHOT, AllowNonRestoredState=false..."; \
	aws kinesisanalyticsv2 start-application \
		--application-name "$$APP" \
		--run-configuration '{"ApplicationRestoreConfiguration":{"ApplicationRestoreType":"RESTORE_FROM_LATEST_SNAPSHOT"},"FlinkRunConfiguration":{"AllowNonRestoredState":false}}' \
		--region $(AWS_REGION) --profile $(AWS_PROFILE); \
	echo "$(YELLOW)Polling for RUNNING (up to 5 min)...$(NC)"; \
	RUNNING_OK=0; \
	for i in $$(seq 1 30); do \
		STATUS=$$(aws kinesisanalyticsv2 describe-application \
			--application-name "$$APP" \
			--region $(AWS_REGION) --profile $(AWS_PROFILE) \
			--query 'ApplicationDetail.ApplicationStatus' \
			--output text 2>/dev/null); \
		if [ "$$STATUS" = "RUNNING" ]; then \
			echo "$(GREEN)  ✅ $$APP is RUNNING$(NC)"; RUNNING_OK=1; break; \
		elif [ "$$STATUS" = "READY" ] || [ "$$STATUS" = "FORCE_STOPPING" ]; then \
			echo "$(RED)  ✗ $$APP returned to $$STATUS — restore may have failed (AllowNonRestoredState=false)$(NC)"; \
			echo "$(YELLOW)  Manual SKIP_RESTORE retry:$(NC)"; \
			echo "    aws kinesisanalyticsv2 start-application --application-name $$APP --run-configuration '{\"ApplicationRestoreConfiguration\":{\"ApplicationRestoreType\":\"SKIP_RESTORE_FROM_SNAPSHOT\"}}' --region $(AWS_REGION) --profile $(AWS_PROFILE)"; \
			exit 1; \
		fi; \
		echo "  [$${i}/30] $$STATUS ..."; sleep 10; \
	done; \
	if [ "$$RUNNING_OK" != "1" ]; then \
		echo "$(RED)  ✗ $$APP is not RUNNING after 30 tries (last status: $$STATUS). Stop: D7 step 4 must not reach --apply.$(NC)"; \
		exit 1; \
	fi; \
	echo "$(YELLOW)Step 5/5: Rollback hint$(NC)"; \
	echo "$(GREEN)🔁 To roll back to shared key: make fw-processor-shared-key DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) AWS_REGION=$(AWS_REGION) AWS_PROFILE=$(AWS_PROFILE)$(FLINK_APP_ARG) OBJECT_VERSION=$$ROLLBACK_VER$(NC)"

# FLINK_APP: the one app fw-processor-own-key / fw-processor-shared-key update (see the header above). Exactly one
# word from the allowed list, else make stops at parse time, before any recipe line (and so before any aws call).
FLINK_APP ?= fw-telemetry-processor
FLINK_OWN_PREFIX = $(if $(filter oem-telemetry-processor,$(FLINK_APP)),oem-processor,$(if $(filter trip-processor,$(FLINK_APP)),trip-processor,fw-processor))
FLINK_APP_ARG = $(if $(filter-out fw-telemetry-processor,$(FLINK_APP)), FLINK_APP=$(FLINK_APP))
ifneq ($(filter fw-processor-own-key fw-processor-shared-key,$(MAKECMDGOALS)),)
ifeq ($(and $(filter 1,$(words $(FLINK_APP))),$(filter fw-telemetry-processor oem-telemetry-processor trip-processor,$(FLINK_APP))),)
$(error FLINK_APP must be fw-telemetry-processor (default), oem-telemetry-processor or trip-processor; got '$(FLINK_APP)')
endif
endif

# fw-processor-shared-key: points cms-{stage}-flink-$(FLINK_APP) back at the shared JAR.
# Two forms, exactly one of them:
#   OBJECT_VERSION=<s3-version-id>  rollback: an existing jars/ version (an own-key app only to its pre-move version).
#   UPLOAD=1                        forward (spec D7 step 6, T3.5b b): upload ../modules/flink/target/
#                                   cms-telemetry-processor-1.0.0.zip as a new jars/ version (Content-MD5 checked by
#                                   S3), print its VersionId, then move the app to it. Each run adds a version.
# Neither given: Make errors out listing recent versions. Both given: Make errors out.
ifeq ($(filter fw-processor-shared-key,$(MAKECMDGOALS)),fw-processor-shared-key)
ifeq ($(UPLOAD),1)
ifneq ($(OBJECT_VERSION),)
$(error fw-processor-shared-key: UPLOAD=1 and OBJECT_VERSION are exclusive; UPLOAD=1 moves to the version it uploads)
endif
else ifeq ($(OBJECT_VERSION),)
$(error OBJECT_VERSION is required for fw-processor-shared-key. Run: aws s3api list-object-versions --bucket $$(aws cloudformation describe-stacks --stack-name cms-$(DEPLOYMENT_STAGE)-flink --query 'Stacks[0].Outputs[?OutputKey==`FlinkJarBucketOutput`].OutputValue' --output text) --prefix jars/cms-telemetry-processor-1.0.0.zip --query 'Versions[-5:].[VersionId,LastModified]' --output table --region $(AWS_REGION))
endif
endif

fw-processor-shared-key: ## Move fw-telemetry-processor to the shared JAR: OBJECT_VERSION=<s3-version-id> (rollback) or UPLOAD=1 (upload the local build as a new jars/ version, then move).
	@.venv/bin/python scripts/flink_own_key_guard.py --stage $(DEPLOYMENT_STAGE) --region $(AWS_REGION) --profile "$(AWS_PROFILE)" --allow-app cms-$(DEPLOYMENT_STAGE)-flink-fw-telemetry-processor --allow-app cms-$(DEPLOYMENT_STAGE)-flink-oem-telemetry-processor --allow-app cms-$(DEPLOYMENT_STAGE)-flink-trip-processor
	@set -e; \
	APP="cms-$(DEPLOYMENT_STAGE)-flink-$(FLINK_APP)"; \
	echo "$(BLUE)🔑 fw-processor-shared-key: targeting $$APP ($(if $(filter 1,$(UPLOAD)),UPLOAD=1,OBJECT_VERSION=$(OBJECT_VERSION)))$(NC)"; \
	echo "$(YELLOW)Step 1/4: Resolving JAR bucket from CloudFormation...$(NC)"; \
	JAR_BUCKET=$$(aws cloudformation describe-stacks \
		--stack-name cms-$(DEPLOYMENT_STAGE)-flink \
		--region $(AWS_REGION) --profile $(AWS_PROFILE) \
		--query 'Stacks[0].Outputs[?OutputKey==`FlinkJarBucketOutput`].OutputValue' \
		--output text 2>/dev/null); \
	if [ -z "$$JAR_BUCKET" ] || [ "$$JAR_BUCKET" = "None" ]; then \
		echo "$(RED)ERROR: Could not resolve FlinkJarBucketOutput from cms-$(DEPLOYMENT_STAGE)-flink stack.$(NC)"; exit 1; \
	fi; \
	echo "  JAR bucket: $$JAR_BUCKET"; \
	if [ "$(UPLOAD)" = "1" ]; then \
	echo "$(YELLOW)Step 2/4: Uploading the local build as a new jars/ version (UPLOAD=1, spec D7 step 6)...$(NC)"; \
	JAR_LOCAL="../modules/flink/target/cms-telemetry-processor-1.0.0.zip"; \
	if [ ! -f "$$JAR_LOCAL" ]; then \
		echo "$(RED)ERROR: $$JAR_LOCAL not found. Build the Flink module first (cd modules/flink && bash build.sh).$(NC)"; exit 1; \
	fi; \
	BEFORE=$$(aws kinesisanalyticsv2 describe-application \
		--application-name "$$APP" \
		--region $(AWS_REGION) --profile $(AWS_PROFILE) \
		--query '[ApplicationDetail.ApplicationConfigurationDescription.ApplicationCodeConfigurationDescription.CodeContentDescription.S3ApplicationCodeLocationDescription.FileKey,ApplicationDetail.ApplicationConfigurationDescription.ApplicationCodeConfigurationDescription.CodeContentDescription.S3ApplicationCodeLocationDescription.ObjectVersion]' \
		--output text 2>/dev/null || true); \
	echo "  before (record for rollback): FileKey/ObjectVersion = $$BEFORE"; \
	BEFORE_KEY=$$(echo "$$BEFORE" | awk '{print $$1}'); \
	case "$$BEFORE_KEY" in \
		jars/*) echo "  rollback: $$APP is on jars/ already: re-run UPLOAD=1 from the checkout it ran before (the OBJECT_VERSION= form's MD5 check refuses other bytes; spec D7 rollback 6)" ;; \
		*/*/*) BEFORE_PATH_VER=$$(echo "$$BEFORE_KEY" | cut -d/ -f2); \
		   echo "  rollback: make fw-processor-own-key DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) AWS_REGION=$(AWS_REGION) AWS_PROFILE=$(AWS_PROFILE) FLINK_APP=$(FLINK_APP) OBJECT_VERSION=$$BEFORE_PATH_VER (back to $$BEFORE_KEY)" ;; \
		*) echo "  rollback: FileKey '$$BEFORE_KEY' not recognised; use the hand steps (spec D7 rollback 6)" ;; \
	esac; \
	echo "  local build: $$JAR_LOCAL (modified $$(date -r "$$JAR_LOCAL" -u +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || echo unknown)); checkout HEAD $$(git rev-parse HEAD 2>/dev/null || echo unknown)"; \
	JAR_MD5_B64=$$(.venv/bin/python -c "import base64,hashlib,sys; print(base64.b64encode(hashlib.md5(open(sys.argv[1],'rb').read()).digest()).decode())" "$$JAR_LOCAL"); \
	echo "  Uploading $$JAR_LOCAL → s3://$$JAR_BUCKET/jars/cms-telemetry-processor-1.0.0.zip (Content-MD5 $$JAR_MD5_B64; S3 refuses bytes that don't match)"; \
	UPLOAD_ERRF=$$(mktemp); \
	UPLOAD_OUT=$$(aws s3api put-object \
		--bucket "$$JAR_BUCKET" \
		--key jars/cms-telemetry-processor-1.0.0.zip \
		--body "$$JAR_LOCAL" \
		--content-md5 "$$JAR_MD5_B64" \
		--region $(AWS_REGION) --profile $(AWS_PROFILE) \
		--output json 2>"$$UPLOAD_ERRF") || { echo "$(RED)ERROR: put-object to jars/ failed; the app was not touched.$(NC)"; cat "$$UPLOAD_ERRF" >&2; rm -f "$$UPLOAD_ERRF"; exit 1; }; \
	cat "$$UPLOAD_ERRF" >&2; rm -f "$$UPLOAD_ERRF"; \
	TARGET_VER=$$(echo "$$UPLOAD_OUT" | .venv/bin/python -c "import json,sys; print(json.load(sys.stdin).get('VersionId') or '')" 2>/dev/null || true); \
	if [ -z "$$TARGET_VER" ] || [ "$$TARGET_VER" = "None" ]; then \
		echo "$(RED)ERROR: put-object returned no VersionId (is the JAR bucket versioned?); the app was not touched.$(NC)"; echo "$$UPLOAD_OUT"; \
		echo "       If the upload did add a version, it is the newest: aws s3api list-object-versions --bucket $$JAR_BUCKET --prefix jars/cms-telemetry-processor-1.0.0.zip --region $(AWS_REGION) --profile $(AWS_PROFILE) --query 'Versions[?IsLatest].[VersionId,LastModified,ETag]' --output table"; \
		exit 1; \
	fi; \
	echo "$(GREEN)  Uploaded: jars/cms-telemetry-processor-1.0.0.zip VersionId=$$TARGET_VER (moving $$APP to it)$(NC)"; \
	else \
	TARGET_VER="$(OBJECT_VERSION)"; \
	echo "$(YELLOW)Step 2/4: Verifying shared-key MD5 matches current app CodeMD5...$(NC)"; \
	CODE_MD5=$$(aws kinesisanalyticsv2 describe-application \
		--application-name "$$APP" \
		--region $(AWS_REGION) --profile $(AWS_PROFILE) \
		--query 'ApplicationDetail.ApplicationConfigurationDescription.ApplicationCodeConfigurationDescription.CodeContentDescription.CodeMD5' \
		--output text 2>/dev/null); \
	S3_ETAG=$$(aws s3api head-object \
		--bucket "$$JAR_BUCKET" \
		--key jars/cms-telemetry-processor-1.0.0.zip \
		--version-id "$(OBJECT_VERSION)" \
		--region $(AWS_REGION) --profile $(AWS_PROFILE) \
		--query 'ETag' --output text 2>/dev/null | tr -d '"'); \
	if [ -z "$$S3_ETAG" ] || [ "$$S3_ETAG" = "None" ]; then \
		echo "$(RED)ERROR: Could not retrieve ETag for jars/cms-telemetry-processor-1.0.0.zip at version $(OBJECT_VERSION). Does this version exist?$(NC)"; exit 1; \
	fi; \
	CUR_KEY=$$(aws kinesisanalyticsv2 describe-application \
		--application-name "$$APP" \
		--region $(AWS_REGION) --profile $(AWS_PROFILE) \
		--query 'ApplicationDetail.ApplicationConfigurationDescription.ApplicationCodeConfigurationDescription.CodeContentDescription.S3ApplicationCodeLocationDescription.FileKey' \
		--output text 2>/dev/null); \
	OWN_KEY_ROLLBACK=""; \
	case "$$CUR_KEY" in \
		jars/*) ;; \
		""|None) echo "$(RED)ERROR: could not read $$APP's current FileKey.$(NC)"; exit 1 ;; \
		*) PRE_MOVE=$$(.venv/bin/python scripts/flink_pre_move_version.py --app "$$APP" --region $(AWS_REGION) --profile "$(AWS_PROFILE)" || true); \
		   if [ -z "$$PRE_MOVE" ] || [ "$$PRE_MOVE" != "$(OBJECT_VERSION)" ]; then \
			echo "$(RED)ERROR: $$APP runs an own-key object ($$CUR_KEY); its last jars/ version before the move was '$$PRE_MOVE', not OBJECT_VERSION=$(OBJECT_VERSION). Refusing.$(NC)"; exit 1; \
		   fi; \
		   echo "  $$APP runs an own-key object ($$CUR_KEY): rolling back to its pre-move jars/ version $$PRE_MOVE (MD5 check skipped: own-key rollback; review p243 c5 C1, c6 W1)"; \
		   OWN_KEY_ROLLBACK=1 ;; \
	esac; \
	if [ -z "$$OWN_KEY_ROLLBACK" ]; then case "$$S3_ETAG" in *-*) \
		S3_ETAG=$$(.venv/bin/python scripts/s3_version_md5.py --bucket "$$JAR_BUCKET" --key jars/cms-telemetry-processor-1.0.0.zip --version-id "$(OBJECT_VERSION)" --region $(AWS_REGION) --profile "$(AWS_PROFILE)" || true); \
		echo "  multipart ETag at $(OBJECT_VERSION): downloaded MD5=$$S3_ETAG (prompt 358)"; \
		if [ -z "$$S3_ETAG" ]; then echo "$(RED)ERROR: could not hash jars/cms-telemetry-processor-1.0.0.zip at version $(OBJECT_VERSION).$(NC)"; exit 1; fi;; \
	esac; fi; \
	if [ -n "$$OWN_KEY_ROLLBACK" ]; then S3_ETAG="$$CODE_MD5"; fi; \
	if [ "$$S3_ETAG" != "$$CODE_MD5" ]; then \
		echo "$(RED)ERROR: MD5 mismatch — S3 object ETag ($$S3_ETAG) != app CodeMD5 ($$CODE_MD5).$(NC)"; \
		echo "       The shared-key JAR at OBJECT_VERSION=$(OBJECT_VERSION) may not be binary-compatible with the app's snapshot."; \
		echo "       Use the version matching the CodeMD5 above, or omit OBJECT_VERSION and re-run to list recent versions."; \
		exit 1; \
	fi; \
	if [ -z "$$OWN_KEY_ROLLBACK" ]; then echo "  $(GREEN)MD5 verified: ETag=$$S3_ETAG matches CodeMD5=$$CODE_MD5$(NC)"; fi; \
	fi; \
	echo "$(YELLOW)Step 3/4: UpdateApplication → StartApplication (RESTORE_FROM_LATEST_SNAPSHOT)...$(NC)"; \
	.venv/bin/python scripts/flink_stop_for_update.py --app "$$APP" --region $(AWS_REGION) --profile "$(AWS_PROFILE)" --max-ready-snapshot-age $(MAX_READY_SNAPSHOT_AGE); \
	CUR_VER_ID=$$(aws kinesisanalyticsv2 describe-application \
		--application-name "$$APP" \
		--region $(AWS_REGION) --profile $(AWS_PROFILE) \
		--query 'ApplicationDetail.ApplicationVersionId' \
		--output text 2>/dev/null || true); \
	case "$$CUR_VER_ID" in ""|None|*[!0-9]*) echo "$(RED)ERROR: could not read $$APP's ApplicationVersionId after the stop; the app is READY and not running. Rerun this target (the READY path restores the stop's snapshot).$(NC)"; exit 1 ;; esac; \
	aws kinesisanalyticsv2 update-application \
		--application-name "$$APP" \
		--current-application-version-id "$$CUR_VER_ID" \
		--region $(AWS_REGION) --profile $(AWS_PROFILE) \
		--application-configuration-update "{\"ApplicationCodeConfigurationUpdate\":{\"CodeContentTypeUpdate\":\"ZIPFILE\",\"CodeContentUpdate\":{\"S3ContentLocationUpdate\":{\"BucketARNUpdate\":\"arn:aws:s3:::$$JAR_BUCKET\",\"FileKeyUpdate\":\"jars/cms-telemetry-processor-1.0.0.zip\",\"ObjectVersionUpdate\":\"$$TARGET_VER\"}}}}"; \
	echo "  UpdateApplication submitted for $$APP; waiting for READY at a version above $$CUR_VER_ID..."; \
	UPD_OK=""; \
	for i in $$(seq 1 60); do \
		UPD=$$(aws kinesisanalyticsv2 describe-application \
			--application-name "$$APP" \
			--region $(AWS_REGION) --profile $(AWS_PROFILE) \
			--query '[ApplicationDetail.ApplicationStatus,ApplicationDetail.ApplicationVersionId]' \
			--output text 2>/dev/null || true); \
		UPD_ST=$$(echo "$$UPD" | awk '{print $$1}'); UPD_VER=$$(echo "$$UPD" | awk '{print $$2}'); \
		if [ "$$UPD_ST" = "READY" ] && [ -n "$$UPD_VER" ] && [ "$$UPD_VER" -gt "$$CUR_VER_ID" ] 2>/dev/null; then UPD_OK=1; break; fi; \
		echo "  [$${i}/60] $$UPD_ST v$$UPD_VER ..."; sleep 5; \
	done; \
	if [ -z "$$UPD_OK" ]; then echo "$(RED)ERROR: $$APP not READY at a new version after the update (last: $$UPD). Not starting.$(NC)"; exit 1; fi; \
	echo "  Starting with RESTORE_FROM_LATEST_SNAPSHOT, AllowNonRestoredState=false..."; \
	aws kinesisanalyticsv2 start-application \
		--application-name "$$APP" \
		--run-configuration '{"ApplicationRestoreConfiguration":{"ApplicationRestoreType":"RESTORE_FROM_LATEST_SNAPSHOT"},"FlinkRunConfiguration":{"AllowNonRestoredState":false}}' \
		--region $(AWS_REGION) --profile $(AWS_PROFILE); \
	echo "$(YELLOW)Polling for RUNNING (up to 5 min)...$(NC)"; \
	RUNNING_OK=0; \
	for i in $$(seq 1 30); do \
		STATUS=$$(aws kinesisanalyticsv2 describe-application \
			--application-name "$$APP" \
			--region $(AWS_REGION) --profile $(AWS_PROFILE) \
			--query 'ApplicationDetail.ApplicationStatus' \
			--output text 2>/dev/null); \
		if [ "$$STATUS" = "RUNNING" ]; then \
			echo "$(GREEN)  ✅ $$APP is RUNNING$(NC)"; RUNNING_OK=1; break; \
		elif [ "$$STATUS" = "READY" ] || [ "$$STATUS" = "FORCE_STOPPING" ]; then \
			echo "$(RED)  ✗ $$APP returned to $$STATUS — restore may have failed$(NC)"; \
			echo "    Manual SKIP_RESTORE retry:"; \
			echo "    aws kinesisanalyticsv2 start-application --application-name $$APP --run-configuration '{\"ApplicationRestoreConfiguration\":{\"ApplicationRestoreType\":\"SKIP_RESTORE_FROM_SNAPSHOT\"}}' --region $(AWS_REGION) --profile $(AWS_PROFILE)"; \
			exit 1; \
		fi; \
		echo "  [$${i}/30] $$STATUS ..."; sleep 10; \
	done; \
	if [ "$$RUNNING_OK" != "1" ]; then \
		echo "$(RED)  ✗ $$APP is not RUNNING after 30 tries (last status: $$STATUS).$(NC)"; \
		exit 1; \
	fi; \
	echo "$(YELLOW)Step 4/4: Done. Record for rollback$(NC)"; \
	echo "$(GREEN)✅ fw-processor-shared-key complete: $$APP now on shared JAR OBJECT_VERSION=$$TARGET_VER$(NC)"

# vss-fetch: COVESA VSS 6.1 is not shipped (user 2026-12-17, prompt 415). This downloads the release asset to the
# gitignored .cache/vss/ and refuses it unless its SHA-256 equals config/vss/vss-6.1.source.json's. The VSS tests
# under scripts/tests/ call the same code and fetch on first use; run this first for offline work (then
# CMS_VSS_OFFLINE=1 uses the cache only). REFRESH=1 downloads again.
vss-fetch: ## Download COVESA VSS 6.1 to .cache/vss/ and check its SHA-256 (REFRESH=1 to re-download)
	$(PYTHON) scripts/fetch_vss.py $(if $(REFRESH),--refresh,)

# vss-units-preflight: VSS 6.1 D7 step 4, run right before the aligner's --apply (review g3d4b cycle 2 C1, W4;
# cycle 3 W1, W2). Read-only (scripts/vss_units_preflight.py installs readonly_guard; IAM in its docstring). Exits
# non-zero unless:
#   - cms-<stage>-flink-fw-telemetry-processor is RUNNING on EXPECT_FW_KEY;
#   - cms-<stage>-flink-trip-processor is RUNNING on EXPECT_TRIP_KEY (its own trip-processor/ key after
#     `make fw-processor-own-key FLINK_APP=trip-processor`; if the trip move is ever skipped, pass the shared key
#     EXPECT_TRIP_KEY=jars/cms-telemetry-processor-1.0.0.zip);
#   - cms-<stage>-flink-oem-telemetry-processor, always checked: RUNNING on EXPECT_OEM_KEY if given (OEM1 option b),
#     else stopped (READY; OEM1 option a). A RUNNING/STARTING/UPDATING OEM app without EXPECT_OEM_KEY refuses;
#   - no simulator task (cms-<stage>-sim-worker) runs a revision older than the family's latest ACTIVE one.
# EXPECT_FW_KEY=<FileKey> and EXPECT_TRIP_KEY=<FileKey> required; EXPECT_OEM_KEY=<FileKey> optional (option b only).
ifeq ($(filter vss-units-preflight,$(MAKECMDGOALS)),vss-units-preflight)
ifeq ($(strip $(EXPECT_FW_KEY)),)
$(error EXPECT_FW_KEY=<FileKey> is required for vss-units-preflight, e.g. fw-processor/<path-ver>/cms-telemetry-processor-1.0.0.zip)
endif
ifeq ($(strip $(EXPECT_TRIP_KEY)),)
$(error EXPECT_TRIP_KEY=<FileKey> is required for vss-units-preflight, e.g. trip-processor/<path-ver>/cms-telemetry-processor-1.0.0.zip (jars/cms-telemetry-processor-1.0.0.zip if the trip move was skipped))
endif
endif

vss-units-preflight: ## VSS 6.1 D7 step 4 gate before --apply. EXPECT_FW_KEY and EXPECT_TRIP_KEY required, EXPECT_OEM_KEY optional (without it the OEM app must be stopped).
	@.venv/bin/python scripts/vss_units_preflight.py --stage $(DEPLOYMENT_STAGE) --region $(AWS_REGION) --profile "$(AWS_PROFILE)" --expect-own-key "fw-telemetry-processor=$(EXPECT_FW_KEY)" --expect-own-key "trip-processor=$(strip $(EXPECT_TRIP_KEY))"$(if $(strip $(EXPECT_OEM_KEY)), --expect-own-key "oem-telemetry-processor=$(strip $(EXPECT_OEM_KEY))")

start-flink-apps: ## Idempotent: start ALL cms-{stage}-flink-* KDA apps that are READY (Flink stack + FleetWise stack)
	@# Why this exists: deploy-all → phase-streaming → phase4 (cdk deploy
	@# cms-{stage}-flink) deploys the flink-stack KDA apps but leaves them
	@# in `READY` status — KDA `CreateApplication` does not auto-start.
	@# Similarly `deploy-fleetwise` creates campaign-sync-processor in
	@# READY. Without this step, fresh-region deploys come up with all 10
	@# cms-{stage}-flink-* KDA apps READY (campaigns "Pending sync", no
	@# trips/telemetry until an operator manually `start-application`s
	@# each one). Hit on the 2026-06-15 Tokyo fresh deploy
	@# (issues/2026-06-16-staging-tokyo-campaign-sync-processor-not-started).
	@#
	@# Consolidated 2026-09-25 (spec 2026-09-25-cms-fleetwise-consolidation):
	@# previously two targets (`start-flink-stack-apps` starting 9 apps and
	@# `start-flink-campaign-sync-processor` starting the 10th). The split
	@# existed because campaign-sync-processor lives in the fwe-telemetry
	@# stack; but a single JMESPath prefix match `cms-{stage}-flink-*` covers
	@# ALL 10 apps regardless of which stack owns them. `phase-streaming`
	@# now runs this once, AFTER `deploy-fleetwise`, so all 10 exist.
	@#
	@# Idempotency: per-app `describe-application` first; only `READY`
	@# apps get `start-application`. Apps already RUNNING / STARTING /
	@# UPDATING / STOPPED are skipped with a status-tagged log line, so
	@# re-runs are safe (no double-start, no error). 5s spacing between
	@# starts to respect KDA throttle (matches deploy-flink-fast Step 4).
	@#
	@# `SKIP_RESTORE_FROM_SNAPSHOT` matches the deploy-flink-fast pattern
	@# — fresh-region deploys have no snapshots to restore from, and on
	@# subsequent re-runs we want fast cold-start over snapshot replay.
	@echo "$(BLUE)▶️  Starting cms-$(DEPLOYMENT_STAGE)-flink-* apps (READY → RUNNING; SKIP_RESTORE; 5s spacing)$(NC)"
	@# T3.3: critical-event-engine is excluded from the generic SKIP_RESTORE loop;
	@# start-critical-event-engine (called below) chooses the right restore type.
	@aws kinesisanalyticsv2 list-applications \
		--region $(AWS_REGION) --profile $(AWS_PROFILE) \
		--query "ApplicationSummaries[?starts_with(ApplicationName,'cms-$(DEPLOYMENT_STAGE)-flink-') && ApplicationName != 'cms-$(DEPLOYMENT_STAGE)-flink-critical-event-engine'].ApplicationName" \
		--output text 2>/dev/null | tr '\t' '\n' | while read app; do \
		if [ -n "$$app" ]; then \
			status=$$(aws kinesisanalyticsv2 describe-application --application-name $$app \
				--region $(AWS_REGION) --profile $(AWS_PROFILE) \
				--query 'ApplicationDetail.ApplicationStatus' --output text 2>/dev/null); \
			if [ "$$status" = "READY" ]; then \
				aws kinesisanalyticsv2 start-application --application-name $$app \
					--run-configuration '{"ApplicationRestoreConfiguration":{"ApplicationRestoreType":"SKIP_RESTORE_FROM_SNAPSHOT"}}' \
					--region $(AWS_REGION) --profile $(AWS_PROFILE) >/dev/null 2>&1 && \
					echo "  ▶ $${app##cms-$(DEPLOYMENT_STAGE)-flink-} → STARTING" || \
					echo "  ⚠ $${app##cms-$(DEPLOYMENT_STAGE)-flink-} start failed"; \
				sleep 5; \
			else \
				echo "  · $${app##cms-$(DEPLOYMENT_STAGE)-flink-} status=$$status (skip start)"; \
			fi; \
		fi; \
	done
	@echo "$(GREEN)✅ Flink apps start step complete (apps starting async — ~3 min to RUNNING)$(NC)"
	@# T3.3: critical-event-engine needs RESTORE_FROM_LATEST_SNAPSHOT when a snapshot
	@# exists; defer to its dedicated target so the right restore type is chosen.
	@$(MAKE) start-critical-event-engine \
		AWS_PROFILE=$(AWS_PROFILE) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) AWS_REGION=$(AWS_REGION)

start-critical-event-engine: ## Start cms-{stage}-flink-critical-event-engine: RESTORE_FROM_LATEST_SNAPSHOT when a snapshot exists, else SKIP_RESTORE
	@# T3.3 (spec 2026-12-08-critical-events-engine): the CE engine runs stateful keyed
	@# processing and enables ApplicationSnapshotConfiguration.SnapshotsEnabled.  On every
	@# restart after a clean stop it should restore from the latest snapshot so keyed state
	@# (open episodes, per-car signal windows) is preserved.  On first start there is no
	@# snapshot, so SKIP_RESTORE is correct.  The generic start-flink-apps target always
	@# uses SKIP_RESTORE; this target checks first.  It counts READY snapshots in
	@# SnapshotSummaries (the ListApplicationSnapshots output; it read SnapshotDetails, which
	@# does not exist, and always skipped the restore: issue
	@# 2026-12-13-start-critical-event-engine-snapshot-query).  --output json: with text output
	@# the CLI applies --query to each page and prints one count per page.  If the count can't
	@# be read it exits 1 without starting, rather than start the engine with its state
	@# dropped; a rejected start exits 1 too (the engine is down).
	@# Pinned by scripts/test_start_critical_event_engine.py.
	@CE_APP=cms-$(DEPLOYMENT_STAGE)-flink-critical-event-engine; \
	status=$$(aws kinesisanalyticsv2 describe-application --application-name $$CE_APP \
		--region $(AWS_REGION) --profile $(AWS_PROFILE) \
		--query 'ApplicationDetail.ApplicationStatus' --output text 2>/dev/null); \
	if [ "$$status" != "READY" ]; then \
		echo "  · critical-event-engine status=$$status (skip start)"; \
	else \
		ready_snapshots=$$(aws kinesisanalyticsv2 list-application-snapshots \
			--application-name $$CE_APP \
			--region $(AWS_REGION) --profile $(AWS_PROFILE) \
			--query "length(SnapshotSummaries[?SnapshotStatus=='READY'])" --output json); \
		list_rc=$$?; \
		case "$$list_rc:$$ready_snapshots" in \
			0:|0:*[!0-9]*) list_ok=no;; \
			0:*) list_ok=yes;; \
			*) list_ok=no;; \
		esac; \
		if [ "$$list_ok" != "yes" ]; then \
			echo "  ✗ critical-event-engine: could not count its snapshots (rc=$$list_rc, got '$$ready_snapshots'); not started, so its state is not dropped. Start it by hand with the right restore type."; \
			exit 1; \
		fi; \
		if [ "$$ready_snapshots" -gt 0 ]; then \
			restore_type=RESTORE_FROM_LATEST_SNAPSHOT; \
		else \
			restore_type=SKIP_RESTORE_FROM_SNAPSHOT; \
		fi; \
		aws kinesisanalyticsv2 start-application --application-name $$CE_APP \
			--run-configuration "{\"ApplicationRestoreConfiguration\":{\"ApplicationRestoreType\":\"$$restore_type\"}}" \
			--region $(AWS_REGION) --profile $(AWS_PROFILE) >/dev/null || { \
			echo "  ✗ critical-event-engine start failed ($$restore_type); the engine is not running."; \
			exit 1; }; \
		echo "  ▶ critical-event-engine → STARTING ($$restore_type)"; \
		sleep 5; \
	fi

start-flink-campaign-sync-processor: start-flink-apps ## DEPRECATED alias — use start-flink-apps directly (2026-09-25-cms-fleetwise-consolidation)
	@echo "$(YELLOW)⚠  start-flink-campaign-sync-processor is deprecated; delegating to start-flink-apps.$(NC)"
	@echo "$(YELLOW)   The 2026-09-25 fleetwise consolidation merged this into start-flink-apps.$(NC)"

flink-code-verify-live: ## Compare every app in config/flink_code_pins/<stage>-<region>.json with what it runs (read-only)
	@.venv/bin/python scripts/flink_code_check.py --verify-live --stage $(DEPLOYMENT_STAGE) --region $(AWS_REGION) --profile $(AWS_PROFILE)

flink-code-pins-record: ## Print the Flink code pins from the live apps; WRITE=1 writes the file, APP=<name> one entry (read-only on AWS)
	@.venv/bin/python scripts/flink_code_pins_record.py --stage $(DEPLOYMENT_STAGE) --region $(AWS_REGION) --profile $(AWS_PROFILE) $(if $(APP),--app $(APP)) $(if $(filter 1,$(WRITE)),--write)

validate-flink-deployment: ## Validate Flink deployment
	@echo "$(BLUE)🔍 Validating Flink deployment...$(NC)"
	@echo "Checking Flink applications..."
	@aws kinesisanalyticsv2 list-applications --region $(AWS_REGION) --profile $(AWS_PROFILE) --query 'ApplicationSummaries[?contains(ApplicationName, `cms-$(DEPLOYMENT_STAGE)`)].ApplicationName' --output text | grep -q . && echo "✅ Flink applications found" || echo "❌ No Flink applications found"
	@echo "Testing message publish..."
	@echo '{"test":"makefile-validation","timestamp":"'$$(date -u +%Y-%m-%dT%H:%M:%SZ)'"}' | base64 | xargs -I {} aws iot-data publish --topic "topic/telemetry" --payload {} --region $(AWS_REGION) --profile $(AWS_PROFILE) && echo "✅ Test message published" || echo "❌ Message publish failed"
	@echo "$(GREEN)✅ IoT-MSK integration validation complete$(NC)"
sync-manifests: ## Sync local manifests to S3 (deletes stale files like fleetwise-transform.json)
	@echo "$(BLUE)📤 Syncing transform manifests to S3$(NC)"
	@BUCKET=$$(aws cloudformation describe-stacks --stack-name cms-$(DEPLOYMENT_STAGE)-data-processing --query 'Stacks[0].Outputs[?OutputKey==`ManifestsBucketName`].OutputValue' --output text --profile $(AWS_PROFILE)); \
	aws s3 sync ../services/data_processing/manifests/ s3://$$BUCKET/manifests/ --delete --profile $(AWS_PROFILE)
	@echo "$(GREEN)✅ Manifests synced (stale files removed)$(NC)"

verify-manifests: ## Verify git-tracked transform manifests match the DEPLOYED ones (needs AWS creds; exit 2 = could not evaluate)
	@echo "$(BLUE)🔍 Verifying transform manifests: git vs deployed$(NC)"
	@BUCKET=$$(aws cloudformation describe-stacks --stack-name cms-$(DEPLOYMENT_STAGE)-data-processing --query 'Stacks[0].Outputs[?OutputKey==`ManifestsBucketName`].OutputValue' --output text --profile $(AWS_PROFILE)); \
	python3 ../scripts/verify_manifest_sync.py --stage $(DEPLOYMENT_STAGE) --region $(AWS_REGION) --bucket "$$BUCKET"; \
	rc=$$?; \
	case $$rc in \
	  0) echo "$(GREEN)✅ Manifests in sync (exit 0)$(NC)" ;; \
	  1) echo "$(RED)❌ DRIFT — see script output above (exit 1)$(NC)" ;; \
	  2) echo "$(YELLOW)⊘ Could not evaluate (exit 2 — NOT a drift finding)$(NC)" ;; \
	  *) echo "$(RED)❌ Unexpected exit code $$rc$(NC)" ;; \
	esac; \
	exit $$rc
# NOTE: the bucket is resolved from the same CloudFormation output `sync-manifests` uses,
# and passed in explicitly. The script can derive the name itself, but that derivation is a
# fallback for ad-hoc use only — deriving it here would make this target a second source of
# truth for the bucket name, which is precisely the class of defect the guard exists to
# catch. Spec .kiro/specs/2026-09-20-transform-manifest-contract-guards/ T2.2.
#
# Deliberately NOT wired into .github/workflows/ — it requires AWS credentials, and a guard
# that fails in CI for want of credentials gets switched off. Exit 2 means "could not
# evaluate" and must never be read as drift.


phase5: ## Phase 5: Telemetry Pipeline 4 (Flink Configuration)
	@echo "$(BLUE)🚀 Phase 5: Telemetry Pipeline 4 (Flink Configuration)$(NC)"
	@echo "Building JAR from source and configuring Flink applications"
	@$(MAKE) configure-flink AWS_PROFILE=$(AWS_PROFILE) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE)
	@echo "$(GREEN)✅ Phase 5 Complete: Flink applications configured with latest JAR and running$(NC)"

print-guard-ctx-flags: ## Print the -c context flags every cdk target passes (from config/<stage>.env); for a hand-run cdk diff/deploy
	@echo $(GUARD_CTX_FLAGS)

deploy-connector: ## Deploy OEM connector (ECS Fargate). Usage: make deploy-connector CONNECTOR_NAME=oem1-feed CONNECTOR_TYPE=grpc_streaming
	@if [ -z "$(CONNECTOR_NAME)" ]; then echo "$(RED)❌ CONNECTOR_NAME required. Usage: make deploy-connector CONNECTOR_NAME=oem1-feed CONNECTOR_TYPE=grpc_streaming$(NC)"; exit 1; fi
	@echo "$(BLUE)🔌 Deploying OEM Connector: $(CONNECTOR_NAME) ($(CONNECTOR_TYPE))$(NC)"
	@. .venv/bin/activate && \
	CDK_DEFAULT_ACCOUNT=$$(aws sts get-caller-identity --profile $(AWS_PROFILE) --query Account --output text) \
	CDK_DEFAULT_REGION=$(AWS_REGION) \
	DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) AWS_PROFILE=$(AWS_PROFILE) \
	CONNECTOR_NAME=$(CONNECTOR_NAME) CONNECTOR_TYPE=$(CONNECTOR_TYPE) \
	cdk deploy cms-$(DEPLOYMENT_STAGE)-connector-$(CONNECTOR_NAME) --exclusively $(GUARD_CTX_FLAGS) --require-approval never --profile $(AWS_PROFILE)
	@echo "$(GREEN)✅ Connector $(CONNECTOR_NAME) deployed$(NC)"

seed-manifest: ## Upload transform manifest to S3. Usage: make seed-manifest CONNECTOR_NAME=oem1-feed
	@if [ -z "$(CONNECTOR_NAME)" ]; then echo "$(RED)❌ CONNECTOR_NAME required$(NC)"; exit 1; fi
	@echo "$(BLUE)📤 Uploading transform manifest for $(CONNECTOR_NAME)$(NC)"
	@BUCKET=$$(aws cloudformation describe-stacks --stack-name cms-$(DEPLOYMENT_STAGE)-data-processing --query 'Stacks[0].Outputs[?OutputKey==`ManifestsBucketName`].OutputValue' --output text --profile $(AWS_PROFILE)); \
	aws s3 cp ../services/data_processing/manifests/$(CONNECTOR_NAME)-transform.json s3://$$BUCKET/manifests/$(CONNECTOR_NAME)-transform.json --profile $(AWS_PROFILE)
	@echo "$(GREEN)✅ Manifest uploaded for $(CONNECTOR_NAME)$(NC)"

deploy-ws-fanout: ## Deploy WebSocket fanout service (Kafka → WebSocket bridge)
	@echo "$(BLUE)🚀 Deploying WebSocket Fanout Service$(NC)"
	@. .venv/bin/activate && \
	CDK_DEFAULT_ACCOUNT=$$(aws sts get-caller-identity --profile $(AWS_PROFILE) --query Account --output text) \
	CDK_DEFAULT_REGION=$(AWS_REGION) \
	DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) AWS_PROFILE=$(AWS_PROFILE) \
	cdk deploy cms-$(DEPLOYMENT_STAGE)-ws-fanout --exclusively $(GUARD_CTX_FLAGS) --require-approval never --profile $(AWS_PROFILE)
	@echo "$(YELLOW)⚠️  Set BOOTSTRAP_SERVERS on the Fargate task:$(NC)"
	@MSK_CLUSTER_ARN=$$(aws cloudformation describe-stacks --stack-name cms-$(DEPLOYMENT_STAGE)-msk --query "Stacks[0].Outputs[?OutputKey=='MSKClusterArn'].OutputValue" --output text --profile $(AWS_PROFILE)); \
	BOOTSTRAP_SERVERS=$$(aws kafka get-bootstrap-brokers --cluster-arn $$MSK_CLUSTER_ARN --query 'BootstrapBrokerStringSaslIam' --output text --profile $(AWS_PROFILE)); \
	echo "$(GREEN)Bootstrap servers: $$BOOTSTRAP_SERVERS$(NC)"
	@echo "$(GREEN)✅ WebSocket Fanout Service deployed$(NC)"
	@echo "$(BLUE)🔄 Refreshing runtimeConfig.json (post-ws-fanout sibling-state hygiene)$(NC)"
	@# runtimeConfig endpoint-race hardening (issue
	@# 2026-06-15-runtimeconfig-endpoint-race-hardening): ws-fanout has no
	@# direct runtimeConfig endpoint key, but a partial deploy that includes
	@# deploy-ws-fanout may run AFTER siblings (data-processing/simulation/commands)
	@# came online while the UI stack's baked-in runtimeConfig still has them
	@# as "". Cheap idempotent refresh ensures every UI-touching phase leaves
	@# runtimeConfig consistent with deployed reality. Soft-fail.
	@$(MAKE) regenerate-runtime-config AWS_PROFILE=$(AWS_PROFILE) AWS_REGION=$(AWS_REGION) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) \
		|| echo "$(YELLOW)⚠️  regenerate-runtime-config failed; run it manually to refresh runtimeConfig.json$(NC)"
	@$(MAKE) verify-served-runtime-config AWS_PROFILE=$(AWS_PROFILE) AWS_REGION=$(AWS_REGION) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE)

phase6: ## Phase 6: Telemetry Pipeline 4 (Configuration)
	@echo "$(BLUE)🚀 Phase 6: Telemetry Pipeline 4 (Configuration)$(NC)"
	@echo "Configuring IoT rules, Flink applications, and starting services"
	@$(MAKE) configure-pipeline AWS_PROFILE=$(AWS_PROFILE) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE)
	@echo "$(GREEN)✅ Phase 6 Complete: Telemetry pipeline fully configured$(NC)"

configure-msk: ## Configure MSK with SCRAM secret and VPC destination
	@echo "$(BLUE)🔧 Configuring MSK cluster...$(NC)"
	@CLUSTER_ARN=$$(aws cloudformation describe-stacks --stack-name cms-$(DEPLOYMENT_STAGE)-msk --query 'Stacks[0].Outputs[?OutputKey==`MSKClusterArn`].OutputValue' --output text --profile $(AWS_PROFILE)); \
	SECRET_ARN=$$(aws cloudformation describe-stacks --stack-name cms-$(DEPLOYMENT_STAGE)-msk --query 'Stacks[0].Outputs[?OutputKey==`IoTUserSecretArn`].OutputValue' --output text --profile $(AWS_PROFILE)); \
	STATE=$$(aws kafka describe-cluster --cluster-arn $$CLUSTER_ARN --query 'ClusterInfo.State' --output text --profile $(AWS_PROFILE)); \
	if [ "$$STATE" = "ACTIVE" ]; then \
		echo "$(BLUE)Associating SCRAM secret with MSK cluster...$(NC)"; \
		RESULT=$$(aws kafka batch-associate-scram-secret --cluster-arn $$CLUSTER_ARN --secret-arn-list $$SECRET_ARN --profile $(AWS_PROFILE) 2>&1); \
		if echo "$$RESULT" | grep -q "already associated"; then \
			echo "$(GREEN)✅ SCRAM secret already associated$(NC)"; \
		else \
			echo "$(GREEN)✅ SCRAM secret associated$(NC)"; \
		fi; \
		echo "$(GREEN)✅ MSK SCRAM configuration complete$(NC)"; \
	else \
		echo "$(YELLOW)⏳ Cluster state: $$STATE - waiting for ACTIVE state$(NC)"; \
	fi

configure-msk-topics: ## Create canonical MSK topics (idempotent; uses AWS MSK control-plane API — no VPC presence required)
	@echo "$(BLUE)📝 Creating canonical MSK topics via AWS MSK control-plane API...$(NC)"
	@AWS_PROFILE=$(AWS_PROFILE) AWS_REGION=$(AWS_REGION) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) \
		python3 scripts/create_msk_topics.py
	@echo "$(GREEN)✅ Canonical MSK topics ensured$(NC)"

deploy-flink: ## Deploy Flink stack with MSK integration
	@echo "$(BLUE)⚡ Deploying Flink stack...$(NC)"
	@# JAR precondition: the flink stack's BucketDeployment globs only
	@# `cms-telemetry-processor-1.0.0.zip` from `../modules/flink/target`. It ran with
	@# prune=True until spec 2026-12-21-flink-code-pins (now prune=False): an absent
	@# .zip (e.g. `mvn clean` without re-staging — see modules/flink/build.sh) synced an
	@# empty asset and pruned the live JAR from S3, breaking every unpinned Flink app on
	@# next restart with InvalidRequest "fileKey ... not found".
	@# Fail loud BEFORE invoking cdk deploy. Hit on 2026-06-12 11:30 EDT during
	@# the v0.2.3 publish-gate cycle (issues/2026-06-11-flink-stack-deploy-blockers
	@# § "JAR-prune trap").
	@if [ ! -f ../modules/flink/target/cms-telemetry-processor-1.0.0.zip ]; then \
		echo "$(RED)❌ Required asset ../modules/flink/target/cms-telemetry-processor-1.0.0.zip is missing.$(NC)"; \
		echo "$(YELLOW)   Stage it via:  cd ../modules/flink && bash build.sh$(NC)"; \
		echo "$(YELLOW)   (build.sh runs mvn package + cp .jar .zip atomically; do NOT run mvn clean directly)$(NC)"; \
		exit 1; \
	fi
	@set -a; [ -f config/$(DEPLOYMENT_STAGE).env ] && . config/$(DEPLOYMENT_STAGE).env; set +a; \
	MSK_CLUSTER_ARN=$$(aws cloudformation describe-stacks --stack-name cms-$(DEPLOYMENT_STAGE)-msk --query 'Stacks[0].Outputs[?OutputKey==`MSKClusterArn`].OutputValue' --output text --profile $(AWS_PROFILE) 2>/dev/null || echo ""); \
	MSK_VPC_ID=$$(aws cloudformation describe-stacks --stack-name cms-$(DEPLOYMENT_STAGE)-msk --query 'Stacks[0].Outputs[?OutputKey==`MSKVpcId`].OutputValue' --output text --profile $(AWS_PROFILE) 2>/dev/null || echo ""); \
	MSK_SECURITY_GROUP_ID=$$(aws cloudformation describe-stacks --stack-name cms-$(DEPLOYMENT_STAGE)-msk --query 'Stacks[0].Outputs[?OutputKey==`MSKSecurityGroupId`].OutputValue' --output text --profile $(AWS_PROFILE) 2>/dev/null || echo ""); \
	MSK_SUBNET_IDS=$$(aws cloudformation describe-stacks --stack-name cms-$(DEPLOYMENT_STAGE)-msk --query 'Stacks[0].Outputs[?OutputKey==`MSKPrivateSubnetIds`].OutputValue' --output text --profile $(AWS_PROFILE) 2>/dev/null || echo ""); \
	REDIS_ENDPOINT=$$(aws cloudformation describe-stacks --stack-name cms-$(DEPLOYMENT_STAGE)-msk --query 'Stacks[0].Outputs[?OutputKey==`RedisEndpoint`].OutputValue' --output text --profile $(AWS_PROFILE) 2>/dev/null || echo ""); \
	BOOTSTRAP_SERVERS=$$(aws kafka get-bootstrap-brokers --cluster-arn $$MSK_CLUSTER_ARN --query 'BootstrapBrokerStringSaslIam' --output text --profile $(AWS_PROFILE) 2>/dev/null || echo ""); \
	export MSK_CLUSTER_ARN=$$MSK_CLUSTER_ARN; \
	export MSK_VPC_ID=$$MSK_VPC_ID; \
	export MSK_SECURITY_GROUP_ID=$$MSK_SECURITY_GROUP_ID; \
	export MSK_SUBNET_IDS=$$MSK_SUBNET_IDS; \
	export REDIS_ENDPOINT=$$REDIS_ENDPOINT; \
	export BOOTSTRAP_SERVERS=$$BOOTSTRAP_SERVERS; \
	. .venv/bin/activate && \
	CDK_DEFAULT_ACCOUNT=$$(aws sts get-caller-identity --profile $(AWS_PROFILE) --query Account --output text) \
	CDK_DEFAULT_REGION=$(AWS_REGION) \
	DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) AWS_PROFILE=$(AWS_PROFILE) \
	bash scripts/cdk_deploy_flink_checked.sh --check-stack cms-$(DEPLOYMENT_STAGE)-flink -- cms-$(DEPLOYMENT_STAGE)-flink --exclusively $(GUARD_CTX_FLAGS) --require-approval never --profile $(AWS_PROFILE)

configure-pipeline: ## Configure IoT rules and Flink applications
	@echo "$(BLUE)🔗 Configuring telemetry pipeline...$(NC)"
	@cd scripts && AWS_PROFILE=$(AWS_PROFILE) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) AWS_REGION=$(AWS_REGION) python3 complete_integration.py
	@echo "$(GREEN)✅ Pipeline configuration complete$(NC)"

# ── Grouped phases (for deploy-all ordering clarity) ─────────────────
# Order: phase3 (MSK) → phase1 (Storage/IoT/UI) → data-processing → phase3b
# (telemetry-integration) → configure-msk → configure-msk-topics.
#
# data-processing was previously FIRST in this list, but the H1 3775026
# auth-gaps fix (commit 2e8c200) made data_processing_stack import
# cms-{stage}-ui-user-pool-arn from ui_stack via Fn.import_value. That
# export only exists once phase1 (which deploys ui_stack) has run with
# the post-auth-fix template. Running data-processing first results in:
#
#   Resolution error: No export named cms-{stage}-ui-user-pool-arn found.
#
# CDK's add_dependency in app.py only enforces ordering for a single
# `cdk deploy --all` invocation; per-phase Makefile targets each call
# `cdk deploy <stack>` independently, so make-level ordering must mirror
# the import graph. See issues/2026-06-11-flink-stack-deploy-blockers
# § "phase-foundation ordering bug" for the staging-deploy repro.
phase-foundation: stage-owner-check phase3 phase1 deploy-campaign-status data-processing deploy-fleet-intelligence-analytics phase3b configure-msk configure-msk-topics ## MSK + Storage/IoT/UI + campaign-status + data-processing + FI analytics + telemetry-integration + canonical topics
	@echo "$(GREEN)✅ Foundation phase complete$(NC)"

phase-streaming: phase4 deploy-fleetwise start-flink-apps ## Flink apps + FleetWise integration + KDA app start (order matters: phase4 deploys flink stack → deploy-fleetwise creates campaign-sync-processor → start-flink-apps starts all 10)
	@echo "$(GREEN)✅ Streaming phase complete$(NC)"

phase-seeds: seed-signal-catalog seed-event-catalog seed-fleet-enrollment seed-vehicle-models seed-decoder-rows publish-model-manifests activate-vehicle-models seed-fleetwise-templates ## Catalogs + fleet enrollment + vehicle models (DRAFT→rows→publish→ACTIVE) + template/campaign rows (D10 order)
	@echo "$(GREEN)✅ Seed data phase complete$(NC)"

phase-services: deploy-simulation deploy-commands deploy-ws-fanout ## ECS/Lambda services (simulation, commands, ws-fanout)
	@echo "$(GREEN)✅ Services phase complete$(NC)"

phase-staging-demo-data: seed-drivers ## Staging-only demo seeds the simulator hard-requires (NOT chained from prod-deploy)
	@# Why this exists: deploy-all produces a working CMS infra deployment but
	@# leaves cms-{stage}-storage-drivers EMPTY by design (so real OEM
	@# customers do not get 75 phantom CDL drivers seeded into their
	@# production accounts on first deploy). However, the simulator service
	@# (deploy-simulation in phase-services) hard-asserts at trip start that
	@# at least one driver row exists, failing fast with:
	@#   "❌ Error publishing telemetry for VEH-...: Drivers table is empty
	@#    (cms-{stage}-storage-drivers). Run 'make seed-drivers ...'"
	@# For staging fresh-region deploys (us-west-2 + Tokyo + any future
	@# region), this manifested as "deploy-all completes successfully but
	@# the Trip Simulator immediately crashes on first trip". Hit
	@# 2026-06-16 in Tokyo (VEH-1781613024 sim-start failure); same gap
	@# class as the 'Flink start gap' P2 backlog row (deploy-all leaves
	@# KDA apps READY but never started).
	@#
	@# Scope is intentionally narrow: ONLY the seeds the simulator hard-
	@# requires for startup. seed-driver-users is omitted — it cross-
	@# references the VSA Cognito pool (CVX repo) which is currently
	@# us-west-2-only and would fail Tokyo deploys. Other demo-data
	@# seeds (seed-vehicle-lifecycle, seed-trip-history, seed-warranty,
	@# seed-recalls, seed-vfo-actions, seed-decision-journal) are still
	@# operator-opt-in via 'make seed-all-demo-data' since they aren't
	@# gating the simulator and grow demo-table footprint considerably.
	@#
	@# Chained from staging-deploy ONLY (see staging-deploy target);
	@# prod-deploy intentionally does NOT include this — prod customers
	@# bring their own driver records.
	@echo "$(GREEN)✅ Staging demo-data phase complete (drivers seeded for simulator)$(NC)"

deploy-eval-user: ## Deploy cms-{stage}-eval-user stack (staging only) + promote eval-runner password to permanent
ifeq ($(DEPLOYMENT_STAGE),staging)
	@echo "$(BLUE)🔐 Deploying cms-$(DEPLOYMENT_STAGE)-eval-user (Tier-3 eval pipeline user)$(NC)"
	@# Stage env + Federate creds in the cdk shell: `cdk deploy X` synthesizes the whole app, and the ui stack's
	@# provisioning guards refuse synthesis without them (same preamble as deploy-commands).
	@set -a; [ -f config/$(DEPLOYMENT_STAGE).env ] && . config/$(DEPLOYMENT_STAGE).env; set +a; \
	. scripts/load-federate-creds.sh; \
	. .venv/bin/activate && \
	CDK_DEFAULT_ACCOUNT=$$(aws sts get-caller-identity --profile $(AWS_PROFILE) --query Account --output text) \
	CDK_DEFAULT_REGION=$(AWS_REGION) \
	DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) AWS_PROFILE=$(AWS_PROFILE) \
	cdk deploy cms-$(DEPLOYMENT_STAGE)-eval-user --exclusively $(GUARD_CTX_FLAGS) --require-approval never --profile $(AWS_PROFILE)
	@$(MAKE) set-eval-user-password AWS_PROFILE=$(AWS_PROFILE) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) AWS_REGION=$(AWS_REGION)
	@echo "$(GREEN)✅ Eval-user stack deployed and password promoted to permanent$(NC)"
else
	@echo "$(YELLOW)⏭  Skipping cms-$(DEPLOYMENT_STAGE)-eval-user (staging-only stack)$(NC)"
endif

set-eval-user-password: ## Promote eval-runner Cognito user password to permanent (idempotent; safe to re-run)
	@# Cognito does NOT permit setting permanent passwords at create time
	@# via CloudFormation. The EvalUserStack creates the user in
	@# FORCE_CHANGE_PASSWORD state with an auto-generated Secrets Manager
	@# password; this target promotes that password to permanent so
	@# admin_initiate_auth (test_S5) succeeds.
	@#
	@# Idempotent: admin-set-user-password has PUT semantics — re-running
	@# resets the password to the same Secrets Manager value, no error.
ifeq ($(DEPLOYMENT_STAGE),staging)
	@echo "$(YELLOW)Promoting cms-eval-runner password to permanent...$(NC)"
	@USER_POOL_ID=$$(aws cloudformation describe-stacks \
	    --stack-name cms-$(DEPLOYMENT_STAGE)-ui --region $(AWS_REGION) --no-cli-pager \
	    --query "Stacks[0].Outputs[?OutputKey=='UserPoolId'].OutputValue" \
	    --output text --profile $(AWS_PROFILE) 2>/dev/null); \
	  EVAL_USERNAME=$$(aws cloudformation describe-stacks \
	    --stack-name cms-$(DEPLOYMENT_STAGE)-eval-user --region $(AWS_REGION) --no-cli-pager \
	    --query "Stacks[0].Outputs[?OutputKey=='EvalUserName'].OutputValue" \
	    --output text --profile $(AWS_PROFILE) 2>/dev/null); \
	  SECRET_ARN=$$(aws cloudformation describe-stacks \
	    --stack-name cms-$(DEPLOYMENT_STAGE)-eval-user --region $(AWS_REGION) --no-cli-pager \
	    --query "Stacks[0].Outputs[?OutputKey=='EvalPasswordSecretArn'].OutputValue" \
	    --output text --profile $(AWS_PROFILE) 2>/dev/null); \
	  if [ -z "$$USER_POOL_ID" ] || [ "$$USER_POOL_ID" = "None" ]; then \
	    echo "$(RED)❌ Could not resolve UserPoolId from cms-$(DEPLOYMENT_STAGE)-ui$(NC)"; exit 1; fi; \
	  if [ -z "$$EVAL_USERNAME" ] || [ "$$EVAL_USERNAME" = "None" ]; then \
	    echo "$(RED)❌ Could not resolve EvalUserName from cms-$(DEPLOYMENT_STAGE)-eval-user$(NC)"; exit 1; fi; \
	  if [ -z "$$SECRET_ARN" ] || [ "$$SECRET_ARN" = "None" ]; then \
	    echo "$(RED)❌ Could not resolve EvalPasswordSecretArn from cms-$(DEPLOYMENT_STAGE)-eval-user$(NC)"; exit 1; fi; \
	  EVAL_PW=$$(aws secretsmanager get-secret-value \
	    --secret-id "$$SECRET_ARN" --region $(AWS_REGION) --no-cli-pager \
	    --query SecretString --output text --profile $(AWS_PROFILE) 2>/dev/null); \
	  if [ -z "$$EVAL_PW" ]; then \
	    echo "$(RED)❌ Secret $$SECRET_ARN has empty SecretString$(NC)"; exit 1; fi; \
	  aws cognito-idp admin-set-user-password \
	    --user-pool-id "$$USER_POOL_ID" \
	    --username "$$EVAL_USERNAME" \
	    --password "$$EVAL_PW" \
	    --permanent \
	    --region $(AWS_REGION) --no-cli-pager --profile $(AWS_PROFILE) >/dev/null
	@echo "$(GREEN)✅ Eval-user password promoted to permanent$(NC)"
else
	@echo "$(YELLOW)⏭  Skipping eval-user password (staging-only)$(NC)"
endif

phase-finish: deploy-eval-user regenerate-runtime-config seed-demo-personas seed-first-run-fleet ## Last phase: staging eval-user, runtime config, demo persona users, and a first-run fleet of 3 cars for FleetManager@example.com (FIRST_RUN_FLEET=0 skips the fleet)
	@$(MAKE) verify-served-runtime-config AWS_PROFILE=$(AWS_PROFILE) AWS_REGION=$(AWS_REGION) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE)
	@echo "$(GREEN)✅ Finish phase complete$(NC)"

deploy-all: phase-foundation phase-streaming phase-seeds phase-services phase-finish ## Deploy everything in one command (the phases `make deploy` offers one at a time)
	@echo "$(GREEN)🎉 All phases deployed successfully!$(NC)"
	@echo "$(YELLOW)Optional next steps:$(NC)"
	@echo "$(YELLOW)  - make seed-all-demo-data    # Populate demo fleet data (drivers, trips, warranty)$(NC)"
	@echo "$(YELLOW)  - make phase2                # Interactive historical data injection$(NC)"
	@$(MAKE) status

regenerate-runtime-config: ## Regenerate runtimeConfig.json in the UI S3 bucket with current stack outputs and invalidate CloudFront
	@echo "$(BLUE)🔧 Regenerating runtimeConfig.json with outputs from all deployed stacks$(NC)"
	@# cognitoDomain: COGNITO_DOMAIN (environment, then config/$(DEPLOYMENT_STAGE).env)
	@# wins. When both are empty it is DERIVED from the UI user pool's own domain
	@# (CustomDomain, else <Domain>.auth.<region>.amazoncognito.com), so a pool that
	@# has a hosted-UI domain can never be written as `"cognitoDomain": ""` (which
	@# hides the Federate login button, SimpleAuthProvider.tsx) — the defect in
	@# issues/2026-09-14-regenerate-runtime-config-strips-cognito-domain/. A pool
	@# with no domain (fresh deploy, COGNITO_DOMAIN_PREFIX unset, no stage env file)
	@# gets an empty value: there is no hosted UI to link. If the pool cannot be
	@# read, the target refuses. issues/2026-12-10-clean-deploy-sources-primary-stage-env/.
	@# The document itself is built by scripts/build_runtime_config.py, which
	@# verify-served-runtime-config also reads, so the two share one key list
	@# (issues/2026-10-22-served-runtime-config-guard/). Every input reaches it
	@# through the environment. get_out drops the literal None that
	@# `--output text` prints for an output the stack lacks, so a present stack
	@# without its output is listed in _unresolved_endpoints, not written as "None".
	@PREFIX=cms-$(DEPLOYMENT_STAGE); \
	get_out() { \
		aws cloudformation describe-stacks --stack-name "$$1" --region $(AWS_REGION) --profile $(AWS_PROFILE) \
			--query "Stacks[0].Outputs[?OutputKey==\`$$2\`].OutputValue" --output text 2>/dev/null | tr -d '\n' | sed 's/^None$$//'; \
	}; \
	REGION=$(AWS_REGION); \
	UI_POOL=$$(get_out $$PREFIX-ui UserPoolId); \
	UI_CLIENT=$$(get_out $$PREFIX-ui UserPoolClientId); \
	UI_IDPOOL=$$(get_out $$PREFIX-ui IdentityPoolId); \
	UI_API=$$(get_out $$PREFIX-ui APIEndpoint); \
	UI_WS=$$(get_out $$PREFIX-ui WebSocketEndpoint); \
	UI_MAP_DEFAULT=$$(get_out $$PREFIX-ui LocationServicesMapName); \
	UI_MAP_HERE=$$(aws location list-maps --region $$REGION --profile $(AWS_PROFILE) \
		--query "Entries[?DataSource=='Here'].MapName | [0]" --output text 2>/dev/null \
		| tr -d '\n' | grep -v '^None$$' || true); \
	if [ -n "$$UI_MAP_HERE" ]; then UI_MAP=$$UI_MAP_HERE; else UI_MAP=$$UI_MAP_DEFAULT; fi; \
	echo "  UI_MAP: $$UI_MAP (preferred Here-source: $$UI_MAP_HERE; UI-stack default: $$UI_MAP_DEFAULT)"; \
	UI_PLACE=$$(get_out $$PREFIX-ui LocationServicesPlaceIndexName); \
	UI_ROUTE=$$(get_out $$PREFIX-ui RouteCalculatorName); \
	DP_API=$$(get_out $$PREFIX-data-processing APIEndpoint); \
	SIM_API=$$(get_out $$PREFIX-simulation SimulationApiUrl); \
	CMD_API=$$(get_out $$PREFIX-commands CommandsApiUrl); \
	VSA_API=$$(aws cloudformation describe-stacks --stack-name vsa-$(DEPLOYMENT_STAGE)-api --region $(AWS_REGION) --profile $(AWS_PROFILE) \
		--query "Stacks[0].Outputs[?OutputKey=='RestApiUrl'].OutputValue" --output text 2>/dev/null | tr -d '\n' | sed 's/^None$$//'); \
	COG_DOMAIN=$$(printf '%s' "$${COGNITO_DOMAIN:-}" | sed 's/^[[:space:]]*//;s/[[:space:]]*$$//'); \
	if [ -z "$$COG_DOMAIN" ]; then COG_DOMAIN=$$(sed -n 's/^COGNITO_DOMAIN=//p' config/$(DEPLOYMENT_STAGE).env 2>/dev/null | head -1 | sed 's/^[[:space:]]*//;s/[[:space:]]*$$//'); fi; \
	if [ -z "$$COG_DOMAIN" ]; then \
		if ! POOL_DOMS=$$(aws cognito-idp describe-user-pool --user-pool-id "$$UI_POOL" --region $$REGION --profile $(AWS_PROFILE) \
			--query "UserPool.[CustomDomain,Domain]" --output text 2>/dev/null); then \
			echo "$(RED)❌ COGNITO_DOMAIN is unset and the user pool $$UI_POOL could not be read to derive it — refusing to regenerate runtimeConfig.json.$(NC)" >&2; \
			echo "$(YELLOW)   Pass it explicitly: make regenerate-runtime-config DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) COGNITO_DOMAIN=<prefix>.auth.<region>.amazoncognito.com$(NC)" >&2; \
			echo "$(YELLOW)   See issues/2026-09-14-regenerate-runtime-config-strips-cognito-domain/$(NC)" >&2; \
			exit 1; \
		fi; \
		POOL_CUSTOM=$$(printf '%s' "$$POOL_DOMS" | awk '{print $$1}'); POOL_PREFIX=$$(printf '%s' "$$POOL_DOMS" | awk '{print $$2}'); \
		if [ -n "$$POOL_CUSTOM" ] && [ "$$POOL_CUSTOM" != "None" ]; then COG_DOMAIN=$$POOL_CUSTOM; \
		elif [ -n "$$POOL_PREFIX" ] && [ "$$POOL_PREFIX" != "None" ]; then COG_DOMAIN=$$POOL_PREFIX.auth.$$REGION.amazoncognito.com; fi; \
		if [ -n "$$COG_DOMAIN" ]; then echo "  cognitoDomain: $$COG_DOMAIN (derived from user pool $$UI_POOL)"; \
		else echo "  cognitoDomain: (none — user pool $$UI_POOL has no hosted-UI domain; COGNITO_DOMAIN_PREFIX unset)"; fi; \
	fi; \
	DMS_API=$${DMS_API_ENDPOINT:-}; \
	if [ -z "$$DMS_API" ]; then DMS_API=$$(sed -n 's/^DMS_API_ENDPOINT=//p' config/$(DEPLOYMENT_STAGE).env 2>/dev/null | head -1); fi; \
	if [ -n "$$DMS_API" ] && { [ "$$(printf '%s' "$$DMS_API" | wc -l | tr -d ' ')" != 0 ] || ! printf '%s\n' "$$DMS_API" | grep -Exq 'https://[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?)*(:[0-9]{1,5})?(/[A-Za-z0-9._~-]+)*/?'; }; then \
		echo "$(RED)❌ DMS_API_ENDPOINT must be an https:// URL with an optional plain path (got '$$DMS_API').$(NC)" >&2; exit 1; \
	fi; \
	export DMS_API; \
	DMS_UI_ORIGIN=$${DMS_UI_CALLBACK_ORIGIN:-}; \
	if [ -z "$$DMS_UI_ORIGIN" ]; then DMS_UI_ORIGIN=$$(sed -n 's/^DMS_UI_CALLBACK_ORIGIN=//p' config/$(DEPLOYMENT_STAGE).env 2>/dev/null | head -1); fi; \
	DMS_UI_ORIGIN=$${DMS_UI_ORIGIN%/}; \
	if [ -n "$$DMS_UI_ORIGIN" ] && { [ "$$(printf '%s' "$$DMS_UI_ORIGIN" | wc -l | tr -d ' ')" != 0 ] || ! printf '%s\n' "$$DMS_UI_ORIGIN" | grep -Exq 'https://[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?)*(:[0-9]{1,5})?'; }; then \
		echo "$(RED)❌ DMS_UI_CALLBACK_ORIGIN must be a bare https:// origin, no path (got '$$DMS_UI_ORIGIN').$(NC)" >&2; exit 1; \
	fi; \
	echo "  dmsUiOrigin: $${DMS_UI_ORIGIN:-(unset — CMS shows repair-order ids without a DMS link)}"; \
	export DMS_UI_ORIGIN; \
	stack_exists() { \
		aws cloudformation describe-stacks --stack-name "$$1" --region $$REGION --profile $(AWS_PROFILE) \
			--query "Stacks[0].StackStatus" --output text >/dev/null 2>&1; \
	}; \
	UNRESOLVED=""; \
	if [ -z "$$DP_API"  ] && stack_exists $$PREFIX-data-processing; then UNRESOLVED="$$UNRESOLVED dataProcessingApiEndpoint"; fi; \
	if [ -z "$$SIM_API" ] && stack_exists $$PREFIX-simulation;      then UNRESOLVED="$$UNRESOLVED simulationApiEndpoint";    fi; \
	if [ -z "$$CMD_API" ] && stack_exists $$PREFIX-commands;        then UNRESOLVED="$$UNRESOLVED commandsApiEndpoint";      fi; \
	if [ -z "$$VSA_API" ] && stack_exists vsa-$(DEPLOYMENT_STAGE)-api; then UNRESOLVED="$$UNRESOLVED vsaApiEndpoint";        fi; \
	if [ -n "$$UNRESOLVED" ]; then \
		echo "$(YELLOW)⚠️  Endpoints unresolved despite stack-exists: $$UNRESOLVED$(NC)"; \
	fi; \
	RESOLVED_AT=$$(date -u +"%Y-%m-%dT%H:%M:%SZ"); \
	BUCKET=$$(aws cloudformation list-stack-resources --stack-name $$PREFIX-ui --region $$REGION --profile $(AWS_PROFILE) \
		--query "StackResourceSummaries[?ResourceType=='AWS::S3::Bucket' && contains(LogicalResourceId, 'Frontend')].PhysicalResourceId" --output text); \
	CF_ID=$$(aws cloudformation list-stack-resources --stack-name $$PREFIX-ui --region $$REGION --profile $(AWS_PROFILE) \
		--query "StackResourceSummaries[?ResourceType=='AWS::CloudFront::Distribution'].PhysicalResourceId" --output text); \
	if [ -z "$$BUCKET" ] || [ -z "$$UI_POOL" ]; then \
		echo "$(RED)❌ Could not resolve UI stack outputs or bucket$(NC)"; exit 1; \
	fi; \
	echo "  Bucket: $$BUCKET"; \
	echo "  CF id: $$CF_ID"; \
	RC_FILE=$$(mktemp); trap 'rm -f "$$RC_FILE"' EXIT; \
	REGION="$$REGION" UI_POOL="$$UI_POOL" UI_CLIENT="$$UI_CLIENT" UI_IDPOOL="$$UI_IDPOOL" \
	UI_API="$$UI_API" UI_WS="$$UI_WS" UI_MAP="$$UI_MAP" UI_PLACE="$$UI_PLACE" UI_ROUTE="$$UI_ROUTE" \
	DP_API="$$DP_API" SIM_API="$$SIM_API" CMD_API="$$CMD_API" VSA_API="$$VSA_API" \
	COG_DOMAIN="$$COG_DOMAIN" DMS_API="$$DMS_API" DMS_UI_ORIGIN="$$DMS_UI_ORIGIN" \
	RESOLVED_AT="$$RESOLVED_AT" UNRESOLVED="$$UNRESOLVED" STAGE_FILE="config/$(DEPLOYMENT_STAGE).env" \
	python3 "$(MAKEFILE_DIR)scripts/build_runtime_config.py" > "$$RC_FILE" && python3 -m json.tool "$$RC_FILE" >/dev/null || { \
		echo "$(RED)❌ runtimeConfig.json generation failed — not uploading (the live file is left as it was).$(NC)" >&2; exit 1; }; \
	aws s3 cp "$$RC_FILE" s3://$$BUCKET/runtimeConfig.json --region $$REGION --profile $(AWS_PROFILE) \
		--cache-control "max-age=0, no-cache" --content-type "application/json" >/dev/null || { \
		echo "$(RED)❌ runtimeConfig.json upload failed.$(NC)" >&2; exit 1; }; \
	echo "$(GREEN)✅ runtimeConfig.json uploaded to s3://$$BUCKET/$(NC)"; \
	if [ -n "$$CF_ID" ]; then \
		INV_ID=$$(aws cloudfront create-invalidation --distribution-id $$CF_ID --paths "/runtimeConfig.json" "/index.html" --profile $(AWS_PROFILE) --query 'Invalidation.Id' --output text); \
		echo "$(GREEN)✅ CloudFront invalidation $$INV_ID created$(NC)"; \
	fi
	@echo "$(YELLOW)Set COGNITO_DOMAIN env var before running for Federate login support (e.g. COGNITO_DOMAIN=<your-cognito-prefix>.auth.<region>.amazoncognito.com)$(NC)"

verify-served-runtime-config: ## Fail if the served runtimeConfig.json lacks a key regenerate-runtime-config writes for this stage
	@# The last step of phase1, ui-quick-deploy and every target that chains
	@# regenerate-runtime-config. After a by-hand or --exclusively cms-<stage>-ui
	@# deploy, run `make regenerate-runtime-config` and then this.
	@# Read-only: waits for the distribution's in-progress invalidations, GETs
	@# /runtimeConfig.json with Cache-Control: no-cache, and fails on a missing or
	@# empty expected key, a non-empty _unresolved_endpoints, or a present
	@# bedrockAgent (the ui stack's own copy). The expected keys come from
	@# scripts/build_runtime_config.py, the generator itself. No caller swallows
	@# its exit code: an incomplete served config fails the deploy target. Not
	@# applicable (exit 0) while COGNITO_DOMAIN is unset for the stage or
	@# cms-<stage>-ui doesn't exist yet. REQUIRE_UI_STACK=1 (phase1 and
	@# ui-quick-deploy, which just deployed it) makes a missing ui stack an error.
	@# See issues/2026-10-22-served-runtime-config-guard/.
	@AWS_PROFILE=$(AWS_PROFILE) .venv/bin/python scripts/verify_served_runtime_config.py \
		--stage "$(DEPLOYMENT_STAGE)" --region "$(AWS_REGION)" $(if $(filter 1,$(REQUIRE_UI_STACK)),--require-ui-stack)

status: ## Show deployment status
	@echo "$(BLUE)📊 Deployment Status$(NC)"
	@echo "===================="
	@for stack in \
		cms-$(DEPLOYMENT_STAGE)-data-processing \
		cms-$(DEPLOYMENT_STAGE)-storage \
		cms-$(DEPLOYMENT_STAGE)-iot \
		cms-$(DEPLOYMENT_STAGE)-ui \
		cms-$(DEPLOYMENT_STAGE)-msk \
		cms-$(DEPLOYMENT_STAGE)-telemetry-integration \
		cms-$(DEPLOYMENT_STAGE)-flink \
		cms-$(DEPLOYMENT_STAGE)-fleetwise \
		cms-$(DEPLOYMENT_STAGE)-simulation \
		cms-$(DEPLOYMENT_STAGE)-commands \
		cms-$(DEPLOYMENT_STAGE)-ws-fanout \
		cms-$(DEPLOYMENT_STAGE)-tco; do \
		status=$$(aws cloudformation describe-stacks --stack-name $$stack --query 'Stacks[0].StackStatus' --output text --profile $(AWS_PROFILE) 2>/dev/null || echo "NOT_DEPLOYED"); \
		if [ "$$status" = "CREATE_COMPLETE" ] || [ "$$status" = "UPDATE_COMPLETE" ]; then \
			echo "├── $$stack: $(GREEN)✅ $$status$(NC)"; \
		elif [ "$$status" = "NOT_DEPLOYED" ]; then \
			echo "├── $$stack: $(YELLOW)⏳ NOT_DEPLOYED$(NC)"; \
		else \
			echo "├── $$stack: $(RED)❌ $$status$(NC)"; \
		fi; \
	done

clean-logs: ## Clean orphaned Flink log groups (run before deploy if CDK fails on existing log groups)
	@echo "$(BLUE)🧹 Cleaning orphaned Flink log groups...$(NC)"
	@for lg in $$(aws logs describe-log-groups --log-group-name-prefix "/aws/kinesis-analytics/cms-$(DEPLOYMENT_STAGE)-flink" --region $(AWS_REGION) --profile $(AWS_PROFILE) --query "logGroups[*].logGroupName" --output text 2>/dev/null); do \
		echo "  Deleting $$lg"; \
		aws logs delete-log-group --log-group-name "$$lg" --region $(AWS_REGION) --profile $(AWS_PROFILE) 2>/dev/null || true; \
	done
	@echo "$(GREEN)✅ Log groups cleaned$(NC)"

clean: ## Clean build artifacts
	@echo "$(BLUE)🧹 Cleaning build artifacts...$(NC)"
	@rm -rf cdk.out*
	@find . -name "__pycache__" -type d -exec rm -rf {} + 2>/dev/null || true
	@echo "$(GREEN)✅ Clean completed$(NC)"

seed-vehicle-lifecycle: ## Enrich vehicles with purchase data, depreciation, insurance, warranty, cost/mile
	@echo "$(YELLOW)Enriching vehicles with lifecycle data...$(NC)"
	@cd $(CURDIR)/.. && AWS_REGION=$(AWS_REGION) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) \
	python3 deployment/scripts/seed_vehicle_lifecycle.py
	@echo "$(GREEN)✅ Vehicle lifecycle data enriched$(NC)"

seed-service-warranty: ## Seed service history + warranty claims + DTCs with PDFs (invoices, work orders, claim docs)
	@echo "$(YELLOW)Generating service records, warranty claims, DTCs, and PDFs ($(or $(HISTORY_YEARS),2) years)...$(NC)"
	@cd $(CURDIR)/.. && DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) \
	python3 services/simulation/generate_kb_data.py --region $(AWS_REGION)
	@echo "$(GREEN)✅ Service history, warranty claims, DTCs, and PDFs generated$(NC)"

seed-trip-history: ## Seed trip history from purchase date to now (matches odometer)
	@echo "$(YELLOW)Seeding trip history for all vehicles...$(NC)"
	@cd $(CURDIR)/.. && AWS_REGION=$(AWS_REGION) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) \
	python3 deployment/scripts/seed_trip_history.py
	@echo "$(GREEN)✅ Trip history seeded$(NC)"

seed-drivers: ## Seed driver records (75 drivers with CDL, safety scores, experience)
	@echo "$(YELLOW)Seeding driver records...$(NC)"
	@cd $(CURDIR)/.. && AWS_REGION=$(AWS_REGION) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) \
	python3 deployment/scripts/seed_drivers.py
	@echo "$(GREEN)✅ Drivers seeded$(NC)"

seed-driver-users: ## Create/update a VSA Cognito user for each active driver (idempotent)
	@echo "$(YELLOW)Syncing drivers → VSA Cognito users...$(NC)"
	@# Region-aware resolution: prefer the freshly-deployed cms-{stage}-ui
	@# stack's UserPoolId CFN output over the cdk.json hardcoded value.
	@# Closes the cross-region defect surfaced by clean-deploy run 17 (seed
	@# phase failed because the staging Cognito user pool did not exist
	@# in the secondary region).
	@# Issue: issues/2026-06-04-cms-vsa-pool-id-region-aware-fallback/
	@RESOLVED_POOL=$$(aws cloudformation describe-stacks \
	    --stack-name cms-$(DEPLOYMENT_STAGE)-ui \
	    --region $(AWS_REGION) --no-cli-pager \
	    --query "Stacks[0].Outputs[?OutputKey=='UserPoolId'].OutputValue" \
	    --output text 2>/dev/null) ; \
	  if [ -z "$$RESOLVED_POOL" ] || [ "$$RESOLVED_POOL" = "None" ]; then \
	    RESOLVED_POOL="$(VSA_USER_POOL_ID)" ; \
	    echo "  ⚠ ui stack not deployed; falling back to cdk.json vsaUserPoolId: $$RESOLVED_POOL" ; \
	  else \
	    echo "  ✓ resolved VSA pool from CFN: $$RESOLVED_POOL" ; \
	  fi ; \
	  cd $(CURDIR)/.. && AWS_REGION=$(AWS_REGION) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) \
	    VSA_USER_POOL_ID=$$RESOLVED_POOL \
	    python3 deployment/scripts/seed_driver_users.py
	@echo "$(GREEN)✅ Driver users synced$(NC)"

seed-first-run-fleet: ## Give FleetManager@example.com a fleet of 3 enrolled cars (EV, gasoline, diesel) it can simulate; idempotent; FIRST_RUN_FLEET=0 skips
	@# Last step of deploy-all: without it a fresh deploy's demo user signs in to an empty console
	@# (fleet-operator, no custom:fleetIds). Enrols through the deployed main API (certificate, Thing,
	@# telemetry campaign), writes fleet-enrollment and one driver per car, adds the fleet to the user's
	@# custom:fleetIds; never changes its groups. issues/2026-12-23-fresh-deploy-demo-user-sees-no-cars/
	@if [ "$(FIRST_RUN_FLEET)" = "0" ]; then \
	  echo "$(YELLOW)Skipping the first-run fleet (FIRST_RUN_FLEET=0)$(NC)"; \
	else \
	  echo "$(BLUE)🚗 Seeding the first-run fleet for FleetManager@example.com$(NC)"; \
	  . .venv/bin/activate && \
	  AWS_PROFILE=$(AWS_PROFILE) AWS_REGION=$(AWS_REGION) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) \
	  python3 scripts/seed_first_run_fleet.py; \
	fi

seed-demo-personas: ## Seed iOS demo persona users (Samantha Carter / Marcus Reyes / Priya Shah) into VSA Cognito (idempotent)
	@# seed_driver_users.py is in .publish-exclude, so a public clone doesn't have it; skip rather than fail
	@# the last step of deploy-all (issue 2026-12-15-deploy-all-demo-personas-public-clone).
	@if [ ! -f $(CURDIR)/scripts/seed_driver_users.py ]; then \
	  echo "$(YELLOW)Skipping demo personas: deployment/scripts/seed_driver_users.py is not in this copy$(NC)"; \
	else \
	  echo "$(YELLOW)Seeding iOS demo persona users...$(NC)"; \
	  cd $(CURDIR)/.. && AWS_REGION=$(AWS_REGION) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) \
	  python3 deployment/scripts/seed_driver_users.py --demo-personas && \
	  echo "$(GREEN)✅ Demo persona users seeded$(NC)"; \
	fi

seed-all-demo-data: seed-generic-fleets seed-drivers seed-driver-users seed-fleet-enrollment seed-signal-catalog seed-event-catalog seed-vehicle-lifecycle seed-trip-history seed-service-warranty seed-vehicle-models seed-decoder-rows publish-model-manifests activate-vehicle-models seed-fleetwise-templates seed-vfo-actions seed-decision-journal ## Seed all demo data (granular scripts)
	@# seed-vehicle-models seeds 7 Meridian models as DRAFT; seed-decoder-rows writes per-model
	@# SIGNAL_DECODER# rows; publish-model-manifests builds and publishes per-model .bin files;
	@# activate-vehicle-models moves models DRAFT→ACTIVE; seed-fleetwise-templates seeds
	@# campaign/template rows into the per-model partitions (no generate-and-upload call).
	@echo "$(GREEN)✅ All demo data seeded$(NC)"

inject-everything: seed-vehicle-models seed-decoder-rows publish-model-manifests activate-vehicle-models seed-fleetwise-templates ## Run the enhanced injector + full D10 seed chain (models DRAFT → rows → publish → ACTIVE → templates) + campaigns in one pass. Writes: fleets/vehicles/drivers/trips/safety/maintenance/service-history/DTC/TCO/charging/decoder-manifests/campaigns.
	@echo "$(BLUE)🚀 Running enhanced historical data injector (all-in-one)$(NC)"
	@echo "$(YELLOW)  Stage=$(DEPLOYMENT_STAGE) Region=$(AWS_REGION) Days=$(or $(INJECT_DAYS),730)$(NC)"
	@echo "$(YELLOW)  Flags (pre-reqs: drivers, fleet-enrollment, event-catalog, signal-catalog must already be seeded)$(NC)"
	@cd $(CURDIR)/.. && AWS_REGION=$(AWS_REGION) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) AWS_PROFILE=$(AWS_PROFILE) \
		NUM_FLEETS=$(or $(NUM_FLEETS),5) VEHICLES_PER_FLEET=$(or $(VEHICLES_PER_FLEET),10) \
		USE_LOCATION_SERVICES=$(or $(USE_LOCATION_SERVICES),true) SELECTED_CITIES=$(or $(SELECTED_CITIES),1,2,3,4,5) \
		LOCATION_MAP_NAME=cms-$(DEPLOYMENT_STAGE)-ui-vehicle-map \
		LOCATION_ROUTE_CALCULATOR_NAME=cms-$(DEPLOYMENT_STAGE)-ui-route-calculator \
		LOCATION_PLACE_INDEX_NAME=cms-$(DEPLOYMENT_STAGE)-ui-place-index \
		PYTHONUNBUFFERED=1 \
		python3 -u services/simulation/enhanced_historical_data_injector.py \
			--days $(or $(INJECT_DAYS),730) \
			--region $(AWS_REGION) \
			$(INJECT_FLAGS)
	@echo "$(GREEN)✅ Injector completed$(NC)"

inject-derived-only: ## Quick rerun: refresh only derived aggregates (charging + TCO) from existing DDB state.
	@echo "$(BLUE)🔄 Regenerating derived aggregates only$(NC)"
	@$(MAKE) inject-everything INJECT_FLAGS="--skip-warranty"

inject-warranty-only: ## Quick rerun: refresh only service-history and DTC history.
	@echo "$(BLUE)🔄 Regenerating service/DTC only$(NC)"
	@$(MAKE) inject-everything INJECT_FLAGS="--skip-derived"

# ─── bootstrap-demo: one command to seed a fresh environment end-to-end ───
preflight-demo: ## Validate prerequisites before seeding (stacks deployed, tables exist, deps installed)
	@cd $(CURDIR)/.. && AWS_PROFILE=$(AWS_PROFILE) AWS_REGION=$(AWS_REGION) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) \
		python3 deployment/scripts/preflight_demo.py

verify-demo-data: ## Verify seeded data: DDB row counts, S3 PDFs, Fleet API endpoint health
	@cd $(CURDIR)/.. && AWS_PROFILE=$(AWS_PROFILE) AWS_REGION=$(AWS_REGION) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) \
		python3 deployment/scripts/verify_demo_data.py

bootstrap-demo: preflight-demo ## ONE COMMAND: preflight + all catalogs + FWE seeds + enhanced injector + verification. Use after deploy-all.
	@echo ""
	@echo "$(BLUE)════════════════════════════════════════════════════════════════$(NC)"
	@echo "$(BLUE) CMS Demo Bootstrap$(NC)"
	@echo "$(BLUE)════════════════════════════════════════════════════════════════$(NC)"
	@echo ""
	@echo "$(YELLOW)Configuration:$(NC)"
	@echo "  DEPLOYMENT_STAGE      = $(DEPLOYMENT_STAGE)"
	@echo "  AWS_REGION            = $(AWS_REGION)"
	@echo "  AWS_PROFILE           = $(AWS_PROFILE)"
	@echo "  INJECT_DAYS           = $(or $(INJECT_DAYS),730)"
	@echo "  NUM_FLEETS            = $(or $(NUM_FLEETS),5)"
	@echo "  VEHICLES_PER_FLEET    = $(or $(VEHICLES_PER_FLEET),10)"
	@echo "  USE_LOCATION_SERVICES = $(or $(USE_LOCATION_SERVICES),true)"
	@echo ""
	@echo "$(BLUE)━━━ Step 1/6: Signal catalog ━━━$(NC)"
	@$(MAKE) seed-signal-catalog AWS_PROFILE=$(AWS_PROFILE) AWS_REGION=$(AWS_REGION) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE)
	@echo ""
	@echo "$(BLUE)━━━ Step 2/6: Event catalog ━━━$(NC)"
	@$(MAKE) seed-event-catalog AWS_PROFILE=$(AWS_PROFILE) AWS_REGION=$(AWS_REGION) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE)
	@echo ""
	@echo "$(BLUE)━━━ Step 3/6: Drivers ━━━$(NC)"
	@$(MAKE) seed-drivers AWS_PROFILE=$(AWS_PROFILE) AWS_REGION=$(AWS_REGION) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE)
	@echo ""
	@echo "$(BLUE)━━━ Step 4/6: FWE decoder manifest + campaign — full D10 chain ━━━$(NC)"
	@echo "$(YELLOW)  Seeds 7 Meridian model manifests DRAFT → per-model decoder rows → publishes 7 .bin pointers → activates → templates$(NC)"
	@echo "$(YELLOW)  On a fresh environment the publish guard passes (no pointers yet).$(NC)"
	@$(MAKE) seed-vehicle-models         AWS_PROFILE=$(AWS_PROFILE) AWS_REGION=$(AWS_REGION) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE)
	@$(MAKE) seed-decoder-rows           AWS_PROFILE=$(AWS_PROFILE) AWS_REGION=$(AWS_REGION) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE)
	@$(MAKE) publish-model-manifests     AWS_PROFILE=$(AWS_PROFILE) AWS_REGION=$(AWS_REGION) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE)
	@$(MAKE) activate-vehicle-models     AWS_PROFILE=$(AWS_PROFILE) AWS_REGION=$(AWS_REGION) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE)
	@$(MAKE) seed-fleetwise-templates    AWS_PROFILE=$(AWS_PROFILE) AWS_REGION=$(AWS_REGION) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE)
	@echo ""
	@echo "$(BLUE)━━━ Step 5/6: Enhanced historical injector ($(or $(INJECT_DAYS),730) days, $(or $(NUM_FLEETS),5) fleets x $(or $(VEHICLES_PER_FLEET),10) vehicles) ━━━$(NC)"
	@echo "$(YELLOW)  Writes: fleets, vehicles, trips, safety events, maintenance alerts,$(NC)"
	@echo "$(YELLOW)          service history, DTCs,$(NC)"
	@echo "$(YELLOW)          IoT certificates, TCO rollups, charging sessions$(NC)"
	@echo "$(YELLOW)  ETA: 60-90 min with USE_LOCATION_SERVICES=true, 5-10 min without$(NC)"
	@cd $(CURDIR)/.. && AWS_REGION=$(AWS_REGION) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) AWS_PROFILE=$(AWS_PROFILE) \
		NUM_FLEETS=$(or $(NUM_FLEETS),5) VEHICLES_PER_FLEET=$(or $(VEHICLES_PER_FLEET),10) \
		USE_LOCATION_SERVICES=$(or $(USE_LOCATION_SERVICES),true) SELECTED_CITIES=$(or $(SELECTED_CITIES),1,2,3,4,5) \
		LOCATION_MAP_NAME=cms-$(DEPLOYMENT_STAGE)-ui-vehicle-map \
		LOCATION_ROUTE_CALCULATOR_NAME=cms-$(DEPLOYMENT_STAGE)-ui-route-calculator \
		LOCATION_PLACE_INDEX_NAME=cms-$(DEPLOYMENT_STAGE)-ui-place-index \
		PYTHONUNBUFFERED=1 \
		python3 -u services/simulation/enhanced_historical_data_injector.py \
			--days $(or $(INJECT_DAYS),730) \
			--region $(AWS_REGION)
	@echo ""
	@echo "$(BLUE)━━━ Step 6/6: Fleet enrollment + PDF knowledge base ━━━$(NC)"
	@$(MAKE) seed-fleet-enrollment AWS_PROFILE=$(AWS_PROFILE) AWS_REGION=$(AWS_REGION) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE)
	@echo ""
	@echo "$(YELLOW)  PDFs + fleet context markdown (required for VFO knowledge base RAG):$(NC)"
	@cd $(CURDIR)/.. && DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) AWS_PROFILE=$(AWS_PROFILE) \
		python3 services/simulation/generate_kb_data.py --region $(AWS_REGION) || \
		echo "$(YELLOW)  WARNING: PDF generation failed - dashboards still work, VFO RAG will be missing docs$(NC)"
	@echo ""
	@echo "$(BLUE)━━━ Post-seeding verification ━━━$(NC)"
	@$(MAKE) verify-demo-data AWS_PROFILE=$(AWS_PROFILE) AWS_REGION=$(AWS_REGION) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE)
	@echo ""
	@echo "$(GREEN)════════════════════════════════════════════════════════════════$(NC)"
	@echo "$(GREEN) Demo bootstrap complete$(NC)"
	@echo "$(GREEN)════════════════════════════════════════════════════════════════$(NC)"
	@echo ""
	@CF_URL=$$(aws cloudformation describe-stacks --stack-name cms-$(DEPLOYMENT_STAGE)-ui --region $(AWS_REGION) --profile $(AWS_PROFILE) --query "Stacks[0].Outputs[?OutputKey=='CloudFrontURL'].OutputValue" --output text 2>/dev/null); \
	echo "$(YELLOW)Next steps:$(NC)"; \
	echo "  1. Visit the UI:   $$CF_URL"; \
	echo "  2. Sign in with:   FleetManager@example.com (password: Secrets Manager cms-$(DEPLOYMENT_STAGE)-demo-user-password)"; \
	echo "  3. Every dashboard should populate with real data"; \
	echo ""; \
	echo "$(YELLOW)To re-seed portions later:$(NC)"; \
	echo "  make inject-derived-only    # TCO + charging"; \
	echo "  make inject-warranty-only   # service-history + DTC"

# ===== Staging vs prod deploy abstraction (Group 3a) =====
#
# Wraps the existing phased-deploy targets (deploy-all etc.) with environment
# config sourced from deployment/config/{staging,prod}.env. Single AWS account
# (your-staging-account) two-region model: staging in us-west-2, prod in us-east-1.
# Region separation + IAM role separation + tag-based cost attribution provide
# the isolation layer.

.PHONY: staging-deploy prod-deploy tear-down-staging staging-status bootstrap-staging

staging-deploy: ## Deploy CMS to staging (us-west-2)
	@if [ ! -f config/staging.env ]; then echo 'config/staging.env missing'; exit 1; fi
	@# 2026-08-30 outage-repro fix: `set -a` auto-exports every var in
	@# config/staging.env, and load-federate-creds.sh fetches the Federate OIDC
	@# client id, issuer and secret version from Secrets Manager and exports them (never the secret).
	@# Each recipe line runs in its own shell, so the load has to happen on
	@# EVERY line — otherwise a sub-make's cdk synth of cms-<stage>-ui produces
	@# a template WITHOUT the AmazonFederateIdP resource, CFN deletes the pool-
	@# level IdP, and every Federate user loses access. See
	@# issues/2026-08-30-federate-idp-guard-trust-without-cred/summary.md.
	@# The synth-time guard in aspects/provisioning_guards.py catches a missed
	@# load and fails synth loudly rather than silently deleting the IdP.
	@set -a; . config/staging.env; set +a; \
	  . scripts/load-federate-creds.sh; \
	  MODEL_ID=$(BEDROCK_AGENT_MODEL) REGION=$$AWS_REGION PROFILE=$(AWS_PROFILE) \
	  ./scripts/validate-bedrock-model.sh
	@set -a; . config/staging.env; set +a; \
	  . scripts/load-federate-creds.sh; \
	  AWS_REGION=$$AWS_REGION DEPLOYMENT_STAGE=$$DEPLOYMENT_STAGE \
	  $(MAKE) deploy-all
	@# phase-staging-demo-data: drivers (and any other simulator-hard-required seeds).
	@# Staging-only — prod-deploy intentionally does NOT chain this (real customers
	@# bring their own driver data). See phase-staging-demo-data target for rationale.
	@set -a; . config/staging.env; set +a; \
	  . scripts/load-federate-creds.sh; \
	  AWS_REGION=$$AWS_REGION DEPLOYMENT_STAGE=$$DEPLOYMENT_STAGE \
	  $(MAKE) phase-staging-demo-data

prod-deploy: ## Deploy CMS to prod (us-east-1) — requires confirmation unless CI=true
	@if [ ! -f config/prod.env ]; then echo 'config/prod.env missing'; exit 1; fi
	@if [ "$$CI" != "true" ]; then \
	  printf 'Confirm prod deploy [y/N]: '; \
	  read ans; \
	  if [ "$$ans" != "y" ]; then echo 'aborted'; exit 1; fi; \
	fi
	@set -a; . config/prod.env; set +a; \
	  . scripts/load-federate-creds.sh; \
	  MODEL_ID=$(BEDROCK_AGENT_MODEL) REGION=$$AWS_REGION PROFILE=$(AWS_PROFILE) \
	  ./scripts/validate-bedrock-model.sh
	@set -a; . config/prod.env; set +a; \
	  . scripts/load-federate-creds.sh; \
	  AWS_REGION=$$AWS_REGION DEPLOYMENT_STAGE=$$DEPLOYMENT_STAGE \
	  $(MAKE) deploy-all

tear-down-staging: ## Destroy ALL staging resources (irreversible) — requires explicit confirmation
	@if [ ! -f config/staging.env ]; then echo 'config/staging.env missing'; exit 1; fi
	@printf "Type 'destroy-staging' to confirm: "; \
	  read ans; \
	  if [ "$$ans" != "destroy-staging" ]; then echo 'aborted'; exit 1; fi
	@# The stage's us-east-1 stacks carry termination protection (spec 2026-12-15-us-east-1-stage-owner); release
	@# them (owner Region only, refuses otherwise) after the confirmation above, so the destroy can delete them.
	@$(MAKE) --no-print-directory release-stage-owner-stacks DEPLOYMENT_STAGE=staging CONFIRM_STAGE=staging AWS_PROFILE=$(AWS_PROFILE)
	@. config/staging.env; \
	  AWS_REGION=$$AWS_REGION DEPLOYMENT_STAGE=$$DEPLOYMENT_STAGE \
	  cdk destroy --all --force || { echo "$(YELLOW)⚠  destroy failed: termination protection is off on the stage's us-east-1 stacks; make deploy-stage-owner-stacks DEPLOYMENT_STAGE=staging restores it.$(NC)"; exit 1; }

staging-status: ## Show CDK stack status in staging us-west-2
	@. config/staging.env; \
	  AWS_REGION=$$AWS_REGION cdk list

bootstrap-staging: ## Idempotently bootstrap CDK Toolkit in staging us-west-2
	@. config/staging.env; \
	  AWS_REGION=$$AWS_REGION cdk bootstrap aws://$$(aws sts get-caller-identity --query Account --output text)/$$AWS_REGION

# OEM1 proto pipeline (delegates to services/connectors/oem1/Makefile)
.PHONY: protos-oem1
protos-oem1: ## Regenerate OEM1 gRPC Python bindings (run once per SDK version upgrade)
	$(MAKE) -C ../services/connectors/oem1 protos-oem1

# OEM1 seed + deploy targets (C1.1 of spec 2026-06-01-cms-oem1-transform-manifest-staging-e2e)
.PHONY: seed-vehicles-oem1 seed-manifest-oem1 deploy-connector-oem1 unseed-vehicles-oem1

seed-vehicles-oem1: ## Enumerate OEM1 fleet via Enrollment Status + vehicleData APIs; seed cms-staging-storage-vehicles + cms-staging-storage-fleet-enrollment
	@echo "✨ Seeding OEM1 vehicles for $(DEPLOYMENT_STAGE)..."
	@test -x .venv/bin/python3 || { echo "❌ deployment/.venv/bin/python3 missing — run 'make install' first (PYTHON=python3.12 where python3 is older than 3.10)"; exit 1; }
	@AWS_PROFILE=$(AWS_PROFILE) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) AWS_REGION=$(AWS_REGION) \
	.venv/bin/python3 ../services/connectors/oem1/seed_vehicles.py
	@echo "✅ OEM1 vehicles seeded"

unseed-vehicles-oem1: ## Backout: delete all OEM1 rows from vehicles + fleet-enrollment tables (safe to use if telemetry never materialises and you need to escalate to OEM1)
	@echo "🧹 Unseeding OEM1 vehicles for $(DEPLOYMENT_STAGE)..."
	@test -x .venv/bin/python3 || { echo "❌ deployment/.venv/bin/python3 missing"; exit 1; }
	@AWS_PROFILE=$(AWS_PROFILE) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) AWS_REGION=$(AWS_REGION) \
	.venv/bin/python3 ../services/connectors/oem1/seed_vehicles.py --unseed
	@echo "✅ OEM1 vehicles unseeded"

seed-manifest-oem1: ## Upload validated oem1-transform.json to S3
	@echo "📦 Uploading OEM1 manifest..."
	@test -x .venv/bin/python3 || { echo "❌ deployment/.venv/bin/python3 missing — run 'make install' first (PYTHON=python3.12 where python3 is older than 3.10)"; exit 1; }
	@AWS_PROFILE=$(AWS_PROFILE) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) AWS_REGION=$(AWS_REGION) \
	.venv/bin/python3 ../services/connectors/oem1/seed_manifest.py
	@echo "✅ OEM1 manifest uploaded"

deploy-connector-oem1: ## CDK deploy ConnectorStack for OEM1 + post-deploy smoke test
	@echo "🚀 Deploying OEM1 connector..."
	@bash scripts/deploy_connector_oem1.sh
	@echo "✅ OEM1 connector deployed"

# Clean-deploy integration test (Group 3.2).
#
# Wraps `deployment/scripts/run_clean_deploy_test.sh`, which runs the
# full first-time-deployment harness: pre-flight → bootstrap → strict
# gate → deploy → seed → pytest e2e → teardown (trap) → audit (trap)
# → report.json. See `docs/DEPLOYMENT.md` (Group 5) for the full
# runbook.
#
# Default REGION = ap-northeast-1 (per `config/clean-deploy.env`).
# Override on the command line: `make clean-deploy-test REGION=eu-west-2`.
.PHONY: clean-deploy-test
clean-deploy-test: ## Clean-deploy integration test (default REGION=ap-northeast-1)
	@. config/clean-deploy.env; \
	  if [ -n "$(REGION)" ]; then \
	    AWS_REGION=$(REGION) ./scripts/run_clean_deploy_test.sh --region $(REGION); \
	  else \
	    ./scripts/run_clean_deploy_test.sh --region $$AWS_REGION; \
	  fi

# SOVD (Remote Diagnostics) post-deploy smoke test
# -----------------------------------------------------------------------
# smoke-sovd-staging: run the SOVD smoke test against the staging environment.
# smoke-sovd-prod:    run the SOVD smoke test against prod — requires ALLOW_PROD=1 guard.
#
# smoke-sovd-staging fires a synthetic SOVD read_dtcs command and asserts the
# DynamoDB commands row reaches SUCCEEDED within 15 s. Idempotent — each run
# uses a fresh correlation_id and cleans up the test row on exit.
#
# Usage:
#   make smoke-sovd-staging
#   ALLOW_PROD=1 make smoke-sovd-prod
.PHONY: smoke-sovd-staging smoke-sovd-prod

smoke-sovd-staging: ## SOVD post-deploy smoke test on staging — asserts read_dtcs SUCCEEDED within 15 s
	@bash scripts/smoke_sovd.sh staging

smoke-sovd-prod: ## SOVD post-deploy smoke test on prod — requires ALLOW_PROD=1
	@if [ "$${ALLOW_PROD:-0}" != "1" ]; then \
	  echo "ERROR: smoke-sovd-prod requires ALLOW_PROD=1 to prevent accidental prod invocations."; \
	  echo "  Run: ALLOW_PROD=1 make smoke-sovd-prod"; \
	  exit 1; \
	fi
	@bash scripts/smoke_sovd.sh prod


# Connected Services UI Stack — synth-only target
# -----------------------------------------------------------------------
# Synthesizes only the cms-{DEPLOYMENT_STAGE}-connected-services-ui stack
# in isolation so T1.5's test suite can verify the CDK template.
#
# GUARD_CTX_FLAGS is required: the domain-alias guard in app.py runs on
# every cdk synth regardless of target stack (Makefile:77-78), so the
# UI custom-domain context must always be carried.
#
# Provider settings: CLIENT_EXTRA_IDPS and CMS_UI_IDENTITY_PROVIDER come from config/<stage>.env, and
# load-federate-creds.sh reads the Federate client id and issuer when the stage names FEDERATE_OIDC_SECRET_ID, so a
# staging synth needs AWS credentials with secretsmanager:GetSecretValue on that secret (the call returns the
# client secret too; the script never prints or exports it). It also turns on `set -euo pipefail` for the rest of
# the recipe, so later variables are read as $${VAR:-}. A stage that sets no CLIENT_EXTRA_IDPS
# synths as cognito-only, as before. This target used to force CLIENT_EXTRA_IDPS=cognito-only, which stopped
# synthesizing on staging once CMS_UI_IDENTITY_PROVIDER=AmazonFederate landed (prompt 366): ui_stack.py
# refuses a UI provider its app client does not permit. See
# issues/2026-09-22-deploy-connected-services-missing-exclusively/.
#
# The six connectedServicesUi* context keys below are either read from
# config/$(DEPLOYMENT_STAGE).env (if set) or from inline placeholder
# values. All placeholder values are RFC 2606 .invalid — they are never
# real AWS account IDs or internal hostnames.
#
# Usage:
#   make synth-connected-services DEPLOYMENT_STAGE=staging
#   make synth-connected-services DEPLOYMENT_STAGE=dev
.PHONY: synth-connected-services
synth-connected-services: ## Synth the Connected Services UI stack (T2.1). Needs AWS credentials on a stage that sets FEDERATE_OIDC_SECRET_ID
	@echo "Building the Connected Services frontend bundle..."
	@# Included in synth, not just deploy: the bundle is a CDK asset, so a stale
	@# `dist/` also makes `cdk diff` misleading — it reports no asset-hash change
	@# while the source has in fact changed. Same rationale as the deploy target.
	@cd $(CURDIR)/../modules/connected_services_ui && npm run build
	@echo "Frontend build complete"
	@# Offline preview: client id and passwordSignIn come from env or placeholders, not from the UI
	@# export the deploy target resolves (scripts/resolve_cs_portal_client.py), so runtime-config.js
	@# here can differ from what deploy-connected-services ships. Set CS_PORTAL_PASSWORD_SIGN_IN=false
	@# and COGNITO_CLIENT_ID=<portal client> to preview the Federate-only shape.
	@set -a; [ -f config/$(DEPLOYMENT_STAGE).env ] && . config/$(DEPLOYMENT_STAGE).env; set +a; \
	. scripts/load-federate-creds.sh; \
	COGNITO_USER_POOL_ID=$${COGNITO_USER_POOL_ID:-us-west-2_SYNTH}; \
	COGNITO_CLIENT_ID=$${COGNITO_CLIENT_ID:-synthclientid0001}; \
	COGNITO_DOMAIN=$${COGNITO_DOMAIN:-placeholder.example.invalid}; \
	CONNECTED_SERVICES_API_ENDPOINT=$${CONNECTED_SERVICES_API_ENDPOINT:-https://api.example.invalid}; \
	CONNECTED_SERVICES_UI_CALLBACK_ORIGIN=$${CONNECTED_SERVICES_UI_CALLBACK_ORIGIN:-https://connected-services.example.invalid}; \
	CONNECTED_SERVICES_UI_CUSTOM_DOMAIN=$${CONNECTED_SERVICES_UI_CUSTOM_DOMAIN:-}; \
	CONNECTED_SERVICES_UI_CUSTOM_DOMAIN_CERT_ARN=$${CONNECTED_SERVICES_UI_CUSTOM_DOMAIN_CERT_ARN:-}; \
	CONNECTED_SERVICES_UI_HOSTED_ZONE_ID=$${CONNECTED_SERVICES_UI_HOSTED_ZONE_ID:-}; \
	WAF_WEB_ACL_ARN=$${WAF_WEB_ACL_ARN:-}; \
	CONNECTED_SERVICES_UI_ENABLED=$${CONNECTED_SERVICES_UI_ENABLED:-false}; \
	CONNECTED_SERVICES_UI_SUBSCRIPTIONS_API_ENDPOINT=$${CONNECTED_SERVICES_UI_SUBSCRIPTIONS_API_ENDPOINT:-}; \
	CONNECTED_SERVICES_UI_SIMULATION_API_ENDPOINT=$${CONNECTED_SERVICES_UI_SIMULATION_API_ENDPOINT:-}; \
	CONNECTED_SERVICES_UI_DATA_PROCESSING_API_ENDPOINT=$${CONNECTED_SERVICES_UI_DATA_PROCESSING_API_ENDPOINT:-}; \
	CONNECTED_SERVICES_UI_OTA_API_ENDPOINT=$${CONNECTED_SERVICES_UI_OTA_API_ENDPOINT:-}; \
	. .venv/bin/activate && \
	CDK_DEFAULT_ACCOUNT=$$(aws sts get-caller-identity --profile $(AWS_PROFILE) --query Account --output text 2>/dev/null || echo "123456789012") \
	CDK_DEFAULT_REGION=$(AWS_REGION) \
	DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) \
	CLIENT_EXTRA_IDPS=$${CLIENT_EXTRA_IDPS:-cognito-only} \
	DEPLOY_CONNECTED_SERVICES_UI=true \
	cdk synth cms-$(DEPLOYMENT_STAGE)-connected-services-ui \
	  $(GUARD_CTX_FLAGS) \
	  -c connectedServicesUiCognitoUserPoolId=$$COGNITO_USER_POOL_ID \
	  -c connectedServicesUiCognitoClientId=$$COGNITO_CLIENT_ID \
	  -c connectedServicesUiPasswordSignIn=$${CS_PORTAL_PASSWORD_SIGN_IN:-true} \
	  -c connectedServicesUiIdentityProvider=$${CS_PORTAL_IDENTITY_PROVIDER:-} \
	  -c connectedServicesUiSignInLabel="$${CS_PORTAL_SIGN_IN_LABEL:-}" \
	  -c connectedServicesUiCognitoDomain=$$COGNITO_DOMAIN \
	  -c connectedServicesUiApiEndpoint=$$CONNECTED_SERVICES_API_ENDPOINT \
	  -c connectedServicesUiCallbackOrigin=$$CONNECTED_SERVICES_UI_CALLBACK_ORIGIN \
	  -c connectedServicesUiCustomDomain=$$CONNECTED_SERVICES_UI_CUSTOM_DOMAIN \
	  -c connectedServicesUiCustomDomainCertArn=$$CONNECTED_SERVICES_UI_CUSTOM_DOMAIN_CERT_ARN \
	  -c connectedServicesUiHostedZoneId=$$CONNECTED_SERVICES_UI_HOSTED_ZONE_ID \
	  -c wafWebAclArn=$$WAF_WEB_ACL_ARN \
	  -c connectedServicesUiEnabled=$$CONNECTED_SERVICES_UI_ENABLED \
	  -c connectedServicesUiSubscriptionsApiEndpoint=$$CONNECTED_SERVICES_UI_SUBSCRIPTIONS_API_ENDPOINT \
	  -c connectedServicesUiSimulationApiEndpoint=$$CONNECTED_SERVICES_UI_SIMULATION_API_ENDPOINT \
	  -c connectedServicesUiDataProcessingApiEndpoint=$$CONNECTED_SERVICES_UI_DATA_PROCESSING_API_ENDPOINT \
	  -c connectedServicesUiOtaApiEndpoint=$$CONNECTED_SERVICES_UI_OTA_API_ENDPOINT \
	  --quiet

.PHONY: deploy-subscriptions
deploy-subscriptions: ## Deploy the Connected Services subscription plane (cms-{stage}-subscriptions).
	@# Added 2026-09-20. This stack had NO Makefile target despite being deployed
	@# and carrying the /simulate/vehicles + /simulate/start Lambdas, so every
	@# deploy of it was a bespoke `cdk deploy` incantation — the hand-waved path
	@# ~/.kiro/steering/deploy-validation.md § "Deploy Discovery" exists to stop.
	@#
	@# --exclusively is LOAD-BEARING, not tidiness. Without it CDK also deploys
	@# dependency stacks, and those DO read context keys this target does not
	@# thread. That is the mechanism behind the 2026-08-11 outage and its
	@# 2026-09-15 staging repeat: a narrow deploy silently reaching cms-{stage}-ui
	@# without its Federate/WAF/custom-domain context and dropping the pool-level
	@# IdP. Precedent: commit ae1561b9 added --exclusively to deploy-commands for
	@# exactly this. subscriptions_stack.py itself reads NO try_get_context keys
	@# (verified). GUARD_CTX_FLAGS satisfies app.py's synth-time provisioning guards
	@# and carries connectedServicesUiCallbackOrigin, which app.py passes to the
	@# stack as the API's only CORS origin (falling back to the env var from
	@# config/<stage>.env). Unset = no CORS headers (issue 2026-11-12-subscriptions-cors-wildcard).
	@#
	@# load-federate-creds.sh is likewise NOT optional: `cdk deploy X` still
	@# SYNTHS the whole app, so ui_stack's _require_client_idp_config runs even
	@# though this target deploys only the subscription plane. Without the creds
	@# it fails closed and the target cannot run at all — which is exactly what
	@# happened on the first attempt here. The helper is a no-op when
	@# FEDERATE_OIDC_SECRET_ID is unset, so cognito-only stages are unaffected.
	@# Do NOT 'fix' that failure with CLIENT_EXTRA_IDPS=cognito-only: staging DOES
	@# have Federate, and asserting otherwise is how the IdP gets deleted.
	@set -a; [ -f config/$(DEPLOYMENT_STAGE).env ] && . config/$(DEPLOYMENT_STAGE).env; set +a; \
	. scripts/load-federate-creds.sh; \
	. .venv/bin/activate && \
	CDK_DEFAULT_ACCOUNT=$$(aws sts get-caller-identity --profile $(AWS_PROFILE) --query Account --output text) \
	CDK_DEFAULT_REGION=$(AWS_REGION) \
	DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) \
	DEPLOY_SUBSCRIPTIONS=true \
	cdk deploy cms-$(DEPLOYMENT_STAGE)-subscriptions \
	  --exclusively \
	  $(GUARD_CTX_FLAGS) \
	  --require-approval never
	@echo "$(GREEN)✅ Subscription plane deployed$(NC)"

.PHONY: diff-subscriptions
diff-subscriptions: ## Dry-run the subscription-plane deploy (same flags, cdk diff).
	@set -a; [ -f config/$(DEPLOYMENT_STAGE).env ] && . config/$(DEPLOYMENT_STAGE).env; set +a; \
	. scripts/load-federate-creds.sh; \
	. .venv/bin/activate && \
	CDK_DEFAULT_ACCOUNT=$$(aws sts get-caller-identity --profile $(AWS_PROFILE) --query Account --output text) \
	CDK_DEFAULT_REGION=$(AWS_REGION) \
	DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) \
	DEPLOY_SUBSCRIPTIONS=true \
	cdk diff cms-$(DEPLOYMENT_STAGE)-subscriptions \
	  --exclusively \
	  $(GUARD_CTX_FLAGS)

.PHONY: diff-cs-portal-backends
diff-cs-portal-backends: ## Dry-run CS_PORTAL_COGNITO_CLIENT_ID=<id> on the 5 stacks that pin the CS portal client (read-only cdk diff, prints what the override changes). Out: CS_PORTAL_DIFF_OUT (default /tmp/cs-portal-diff-<stage>).
	@[ -n "$(CS_PORTAL_COGNITO_CLIENT_ID)" ] || { echo "Usage: make diff-cs-portal-backends CS_PORTAL_COGNITO_CLIENT_ID=<app client id> DEPLOYMENT_STAGE=<stage>"; exit 2; }
	@AWS_PROFILE=$(AWS_PROFILE) bash scripts/diff_cs_portal_backends.sh $(DEPLOYMENT_STAGE) "$(CS_PORTAL_COGNITO_CLIENT_ID)" "$${CS_PORTAL_DIFF_OUT:-/tmp/cs-portal-diff-$(DEPLOYMENT_STAGE)}"

.PHONY: diff-fwe-lake deploy-fwe-lake destroy-fwe-lake _fwe-lake
diff-fwe-lake: ## Dry-run the FWE sample lake deploy (cms-{stage}-fwe-lake). Env: FWE_LAKE_ALARM_EMAIL; DEPLOY_FWE_LAKE_WRITER=true, FWE_LAKE_RETENTION_ENABLED=true (see docs/DEPLOYMENT.md § FWE sample lake).
	@# --method=template --no-change-set: compares with the deployed template and writes nothing. The default
	@# method uploads the template to the CDK assets bucket and creates a change set, so a plain "dry run" writes to the
	@# account (older CLIs ignore --method; --no-change-set covers them).
	@$(MAKE) --no-print-directory _fwe-lake CDK_VERB="diff --method=template --no-change-set"

deploy-fwe-lake: ## Deploy the FWE sample lake (cms-{stage}-fwe-lake). Refuses to delete a running writer or switch off retention unless FWE_LAKE_REMOVE_WRITER=yes / FWE_LAKE_DISABLE_RETENTION=yes.
	@$(MAKE) --no-print-directory _fwe-lake CDK_VERB="deploy --require-approval never"

destroy-fwe-lake: ## Destroy cms-{stage}-fwe-lake (the KMS keys, bucket, Glue database and tables are RETAIN and stay).
	@$(MAKE) --no-print-directory _fwe-lake CDK_VERB="destroy --force" FWE_LAKE_REMOVE_WRITER=yes FWE_LAKE_DISABLE_RETENTION=yes

_fwe-lake:
	@# Spec 2026-12-01-fwe-every-sample-stored. --exclusively and load-federate-creds.sh
	@# are load-bearing for the same reasons as deploy-subscriptions above.
	@# The env file is read first so the guards see what app.py will see. Every variable
	@# is read as $${VAR:-}: load-federate-creds.sh turns on set -u in this shell.
	@# Guard 1: the writer app exists in the stack only with DEPLOY_FWE_LAKE_WRITER=true,
	@#   so a lake deploy without it DELETES a running writer.
	@# Guard 2: the retention schedule is ENABLED only with FWE_LAKE_RETENTION_ENABLED=true,
	@#   so a deploy without it switches retention off.
	@# Both refuse unless the lookup answers ResourceNotFoundException (absent); the retention
	@#   guard also proceeds when the schedule's state is exactly DISABLED. Any other answer refuses.
	@# Test: stacks/tests/test_fwe_lake_make_recipe.py runs this recipe with fake aws/cdk.
	@set -a; [ -f config/$(DEPLOYMENT_STAGE).env ] && . config/$(DEPLOYMENT_STAGE).env; set +a; \
	if [ -z "$${FWE_LAKE_ALARM_EMAIL:-}" ]; then echo "$(RED)❌ FWE_LAKE_ALARM_EMAIL is not set (the retention alarms need an address)$(NC)"; exit 1; fi; \
	if [ "$${DEPLOY_FWE_LAKE_WRITER:-}" != "true" ] && [ "$${FWE_LAKE_REMOVE_WRITER:-}" != "yes" ]; then \
	  if out=$$(aws kinesisanalyticsv2 describe-application --application-name cms-$(DEPLOYMENT_STAGE)-fwe-lake-writer \
	      --region $(AWS_REGION) --profile $(AWS_PROFILE) --query ApplicationDetail.ApplicationStatus --output text 2>&1); then \
	    echo "$(RED)❌ cms-$(DEPLOYMENT_STAGE)-fwe-lake-writer exists ($$out) and DEPLOY_FWE_LAKE_WRITER is not true: this would delete it.$(NC)"; \
	    echo "$(YELLOW)   Set DEPLOY_FWE_LAKE_WRITER=true to keep it, or FWE_LAKE_REMOVE_WRITER=yes to remove it on purpose.$(NC)"; \
	    exit 1; \
	  elif ! printf '%s' "$$out" | grep -q ResourceNotFoundException; then \
	    echo "$(RED)❌ Can't tell whether cms-$(DEPLOYMENT_STAGE)-fwe-lake-writer exists:$(NC) $$out"; exit 1; \
	  fi; \
	fi; \
	if [ "$${FWE_LAKE_RETENTION_ENABLED:-}" != "true" ] && [ "$${FWE_LAKE_DISABLE_RETENTION:-}" != "yes" ]; then \
	  err=$$(mktemp); \
	  if out=$$(aws scheduler get-schedule --name cms-$(DEPLOYMENT_STAGE)-fwe-lake-retention-daily \
	      --region $(AWS_REGION) --profile $(AWS_PROFILE) --query State --output text 2>"$$err"); then \
	    if [ "$$out" != "DISABLED" ]; then \
	      echo "$(RED)❌ The retention schedule is '$$out' and FWE_LAKE_RETENTION_ENABLED is not true: this would switch retention off.$(NC)"; \
	      echo "$(YELLOW)   Set FWE_LAKE_RETENTION_ENABLED=true to keep it, or FWE_LAKE_DISABLE_RETENTION=yes to switch it off on purpose.$(NC)"; \
	      rm -f "$$err"; exit 1; \
	    fi; \
	  elif ! grep -q ResourceNotFoundException "$$err"; then \
	    echo "$(RED)❌ Can't read the retention schedule's state:$(NC) $$(cat "$$err")"; rm -f "$$err"; exit 1; \
	  fi; \
	  rm -f "$$err"; \
	fi; \
	. scripts/load-federate-creds.sh; \
	if [ "$${DEPLOY_FWE_LAKE_WRITER:-}" = "true" ]; then \
	  MSK_CLUSTER_ARN=$$(aws cloudformation describe-stacks --stack-name cms-$(DEPLOYMENT_STAGE)-msk --query 'Stacks[0].Outputs[?OutputKey==`MSKClusterArn`].OutputValue' --output text --region $(AWS_REGION) --profile $(AWS_PROFILE)); \
	  BOOTSTRAP_SERVERS=$$(aws kafka get-bootstrap-brokers --cluster-arn $$MSK_CLUSTER_ARN --query BootstrapBrokerStringSaslIam --output text --region $(AWS_REGION) --profile $(AWS_PROFILE)); \
	  export BOOTSTRAP_SERVERS; \
	fi; \
	. .venv/bin/activate && \
	CDK_DEFAULT_ACCOUNT=$$(aws sts get-caller-identity --profile $(AWS_PROFILE) --query Account --output text) \
	CDK_DEFAULT_REGION=$(AWS_REGION) \
	DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) \
	DEPLOY_FWE_LAKE=true \
	cdk $(CDK_VERB) cms-$(DEPLOYMENT_STAGE)-fwe-lake \
	  --exclusively \
	  --profile $(AWS_PROFILE) \
	  $(GUARD_CTX_FLAGS) \
	  -c fwe_lake_alarm_email=$$FWE_LAKE_ALARM_EMAIL \
	  -c fwe_lake_retention_enabled=$${FWE_LAKE_RETENTION_ENABLED:-false}

deploy-connected-services: ## Deploy the Connected Services UI stack (T4.1). Custom-domain triplet must be set in staging.env.
	@echo "Building the Connected Services frontend bundle..."
	@# The stack ships `Source.asset(".../connected_services_ui/dist")`, and `dist/`
	@# is gitignored — so without this step the deploy publishes whatever bundle
	@# happens to be on the operator's disk, corresponding to no particular commit.
	@# That is not hypothetical: the 2026-09-12 deploy shipped a 5-day-old bundle
	@# containing none of T3.5/T3.6, while `runtime-config.js` (Source.data,
	@# generated at synth) updated correctly and made the deploy look successful.
	@# See issues/2026-09-13-cs-ui-deploy-ships-stale-dist-no-build-step/.
	@# Precedent: `refresh-recalls-ui` above builds before redeploying for the
	@# same reason.
	@cd $(CURDIR)/../modules/connected_services_ui && npm run build
	@echo "Frontend build complete"
	@# --exclusively and load-federate-creds.sh are load-bearing, for the reasons deploy-subscriptions gives:
	@# `cdk deploy X` synths the whole app, so ui_stack.py's provider checks run here too, and without
	@# --exclusively a dependency edge added to this stack later would deploy cms-{stage}-ui with this
	@# target's context. The provider settings (CLIENT_EXTRA_IDPS, CMS_UI_IDENTITY_PROVIDER, ...) come from
	@# config/<stage>.env. This target used to set CLIENT_EXTRA_IDPS=cognito-only, which asserts the stage has
	@# no Federate provider: on staging it failed synth (CMS_UI_IDENTITY_PROVIDER names AmazonFederate), and a
	@# deploy that reached cms-{stage}-ui with it would delete the pool's Federate IdP.
	@# issues/2026-09-22-deploy-connected-services-missing-exclusively/. The loader leaves `set -euo pipefail` on
	@# for the rest of this shell: read any new variable as $${VAR:-}.
	@set -a; [ -f config/$(DEPLOYMENT_STAGE).env ] && . config/$(DEPLOYMENT_STAGE).env; set +a; \
	. scripts/load-federate-creds.sh; \
	COGNITO_USER_POOL_ID=$${COGNITO_USER_POOL_ID:?COGNITO_USER_POOL_ID must be set for deploy}; \
	_cs_client=$$(.venv/bin/python scripts/resolve_cs_portal_client.py --stage $(DEPLOYMENT_STAGE) --pool-id $$COGNITO_USER_POOL_ID --region $(AWS_REGION) --profile "$(AWS_PROFILE)") || exit 1; \
	CS_PORTAL_CLIENT_ID=$$(echo "$$_cs_client" | cut -d' ' -f1); CS_PORTAL_PASSWORD_SIGN_IN=$$(echo "$$_cs_client" | cut -d' ' -f2); CS_PORTAL_IDP=$$(echo "$$_cs_client" | cut -d' ' -f3); \
	echo "CS portal app client: $$CS_PORTAL_CLIENT_ID (password sign-in: $$CS_PORTAL_PASSWORD_SIGN_IN, identity provider: $$CS_PORTAL_IDP)"; \
	COGNITO_DOMAIN=$${COGNITO_DOMAIN:?COGNITO_DOMAIN must be set for deploy}; \
	CONNECTED_SERVICES_API_ENDPOINT=$${CONNECTED_SERVICES_API_ENDPOINT:-https://api.example.invalid}; \
	CONNECTED_SERVICES_UI_CALLBACK_ORIGIN=$${CONNECTED_SERVICES_UI_CALLBACK_ORIGIN:?CONNECTED_SERVICES_UI_CALLBACK_ORIGIN must be set for deploy}; \
	CONNECTED_SERVICES_UI_CUSTOM_DOMAIN=$${CONNECTED_SERVICES_UI_CUSTOM_DOMAIN:-}; \
	CONNECTED_SERVICES_UI_CUSTOM_DOMAIN_CERT_ARN=$${CONNECTED_SERVICES_UI_CUSTOM_DOMAIN_CERT_ARN:-}; \
	CONNECTED_SERVICES_UI_HOSTED_ZONE_ID=$${CONNECTED_SERVICES_UI_HOSTED_ZONE_ID:-}; \
	WAF_WEB_ACL_ARN=$${WAF_WEB_ACL_ARN:-}; \
	CONNECTED_SERVICES_UI_ENABLED=$${CONNECTED_SERVICES_UI_ENABLED:-false}; \
	CONNECTED_SERVICES_UI_SUBSCRIPTIONS_API_ENDPOINT=$${CONNECTED_SERVICES_UI_SUBSCRIPTIONS_API_ENDPOINT:-}; \
	CONNECTED_SERVICES_UI_SIMULATION_API_ENDPOINT=$${CONNECTED_SERVICES_UI_SIMULATION_API_ENDPOINT:-}; \
	CONNECTED_SERVICES_UI_DATA_PROCESSING_API_ENDPOINT=$${CONNECTED_SERVICES_UI_DATA_PROCESSING_API_ENDPOINT:-}; \
	CONNECTED_SERVICES_UI_OTA_API_ENDPOINT=$${CONNECTED_SERVICES_UI_OTA_API_ENDPOINT:-}; \
	. .venv/bin/activate && \
	CDK_DEFAULT_ACCOUNT=$$(aws sts get-caller-identity --profile $(AWS_PROFILE) --query Account --output text) \
	CDK_DEFAULT_REGION=$(AWS_REGION) \
	DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE) \
	DEPLOY_CONNECTED_SERVICES_UI=true \
	cdk deploy cms-$(DEPLOYMENT_STAGE)-connected-services-ui \
	  --exclusively \
	  $(GUARD_CTX_FLAGS) \
	  -c connectedServicesUiCognitoUserPoolId=$$COGNITO_USER_POOL_ID \
	  -c connectedServicesUiCognitoClientId=$$CS_PORTAL_CLIENT_ID \
	  -c connectedServicesUiPasswordSignIn=$$CS_PORTAL_PASSWORD_SIGN_IN \
	  -c connectedServicesUiIdentityProvider=$$CS_PORTAL_IDP \
	  -c connectedServicesUiSignInLabel="$${CS_PORTAL_SIGN_IN_LABEL:-}" \
	  -c connectedServicesUiCognitoDomain=$$COGNITO_DOMAIN \
	  -c connectedServicesUiApiEndpoint=$$CONNECTED_SERVICES_API_ENDPOINT \
	  -c connectedServicesUiCallbackOrigin=$$CONNECTED_SERVICES_UI_CALLBACK_ORIGIN \
	  -c connectedServicesUiCustomDomain=$$CONNECTED_SERVICES_UI_CUSTOM_DOMAIN \
	  -c connectedServicesUiCustomDomainCertArn=$$CONNECTED_SERVICES_UI_CUSTOM_DOMAIN_CERT_ARN \
	  -c connectedServicesUiHostedZoneId=$$CONNECTED_SERVICES_UI_HOSTED_ZONE_ID \
	  -c wafWebAclArn=$$WAF_WEB_ACL_ARN \
	  -c connectedServicesUiEnabled=$$CONNECTED_SERVICES_UI_ENABLED \
	  -c connectedServicesUiSubscriptionsApiEndpoint=$$CONNECTED_SERVICES_UI_SUBSCRIPTIONS_API_ENDPOINT \
	  -c connectedServicesUiSimulationApiEndpoint=$$CONNECTED_SERVICES_UI_SIMULATION_API_ENDPOINT \
	  -c connectedServicesUiDataProcessingApiEndpoint=$$CONNECTED_SERVICES_UI_DATA_PROCESSING_API_ENDPOINT \
	  -c connectedServicesUiOtaApiEndpoint=$$CONNECTED_SERVICES_UI_OTA_API_ENDPOINT \
	  --require-approval never --profile $(AWS_PROFILE)


# ===== Deploy main guard (issues/2026-12-11-deploy-main-guard) =====
#
# A staging deploy refuses to run unless HEAD contains origin/main: a deploy from a branch cut
# before another landing replaces the live staging stacks with older code and says nothing
# (AVX 2026-12-10, issues/2026-12-11-ce-deploy-rolled-back-main-on-staging in the AVX repo).
#
# Checked here, at parse time, because deploy targets chain through prerequisites
# (deploy-all: phase-foundation ...), which run before a goal's own recipe. The check runs when
# any goal is in DEPLOY_MAIN_GUARD_GOALS and DEPLOYMENT_STAGE=staging, or in
# DEPLOY_MAIN_GUARD_ALWAYS_GOALS whatever DEPLOYMENT_STAGE says. The second list holds goals whose
# recipe settles the stage itself and lands on staging when the caller sets none: staging-deploy
# sources config/staging.env, and deploy-connector-oem1 calls a script that defaults
# DEPLOYMENT_STAGE to staging (make's own default here is dev, and a $(shell) default is not
# exported, so the stage test above would read dev while the script deploys staging).
#
# Active only when the tracked marker ../.kiro/deploy-main-guard exists. .kiro/ is in
# .publish-exclude, so a public-mirror checkout has no marker and nothing here runs.
# Skipped under make -n (nothing deploys). A sub-make of a parent that passed, at the same HEAD,
# skips the re-check: re-fetching mid-deploy would refuse half-way through deploy-all if main
# moved meanwhile.
#
# Override: DEPLOY_ALLOW_NOT_MAIN=1 (exactly 1; prints a warning naming the missing-commit count),
# as an env prefix or a make argument. It is passed into the $(shell) explicitly: before make 4.4,
# $(shell) does not see command-line variables. Make 3.81 drops newlines from the $(shell) command
# text, so "exactly 1" is after newlines are removed: 1<newline> and <newline>1 also override.
#
# Limits (aimed at accidents, not at someone bypassing it on purpose): the guard's own variables are
# `override`, so `make X DEPLOY_MAIN_GUARD_RC=0` and the like don't skip it, but MAKELEVEL=1 plus
# DEPLOY_MAIN_GUARD_PASSED=<HEAD sha> in the env does, and so does MAKEFILE_DIR=<elsewhere>. Only
# committed HEAD is checked; uncommitted changes in the working tree deploy too. A branch cut before
# this block landed has no guard at all. DEPLOY_MAIN_GUARD_FLAGS uses ^ as a word placeholder, so on
# make 4 an include directory whose name contains ^-n (-I/tmp/a^-n) reads as a dry run and skips the
# guard; make 3.81 has no -I in parse-time MAKEFLAGS.
#
# The goal lists are pinned by deployment/scripts/tests/test_deploy_main_guard.py: every target whose
# recipe runs a deploy command (shell CLI or one of the repo's Python deploy helpers), or reaches one
# through a prerequisite or $(MAKE) <target>, must be listed here or in that test's EXEMPT table with
# a reason; and every such deploy target whose recipe calls a script (scripts/*.sh or any *.py) that
# defaults its stage to staging (${DEPLOYMENT_STAGE:-staging}, ${DEPLOYMENT_STAGE:=staging},
# os.environ.get/os.getenv("DEPLOYMENT_STAGE", "staging")), on a line that doesn't pass
# DEPLOYMENT_STAGE=, must be in DEPLOY_MAIN_GUARD_ALWAYS_GOALS. seed-manifest-oem1 stays
# stage-conditional only because its recipe passes DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE).
override DEPLOY_MAIN_GUARD_GOALS := \
	deploy deploy-all phase-foundation phase-streaming phase-services phase-finish \
	phase1 phase3 phase3b phase4 phase5 phase6 data-processing configure-flink configure-pipeline \
	deploy-campaign-status deploy-commands deploy-connected-services deploy-connected-services-consumer \
	deploy-connector deploy-device-policy-check deploy-eval-user deploy-fleet-intelligence-analytics _deploy-fleet-intelligence-analytics \
	deploy-stage-owner-stacks \
	deploy-fleetwise deploy-flink deploy-flink-fast deploy-fwe-lake deploy-ota deploy-simulation \
	deploy-subscriptions deploy-ws-fanout fw-processor-own-key fw-processor-shared-key \
	regenerate-runtime-config seed-manifest seed-manifest-oem1 sync-manifests ui-quick-deploy
override DEPLOY_MAIN_GUARD_ALWAYS_GOALS := staging-deploy deploy-connector-oem1

# $(call DEPLOY_MAIN_GUARD_DRY_RUN,<MAKEFLAGS>) is non-empty when the flags ask for a dry run. From make 4,
# the words after a standalone -- are command-line variable assignments (X="a -n b" gives `-n\`), so
# they are cut off first; the rest reads short-flag words only (--no-print-directory is not -n).
override DEPLOY_MAIN_GUARD_EMPTY :=
override DEPLOY_MAIN_GUARD_SPACE := $(DEPLOY_MAIN_GUARD_EMPTY) $(DEPLOY_MAIN_GUARD_EMPTY)
override DEPLOY_MAIN_GUARD_FLAGS = $(strip $(subst ^, ,$(patsubst @%,%,$(firstword $(subst ^--^,^ ,@^$(subst $(DEPLOY_MAIN_GUARD_SPACE),^,$(strip $(1)))^)))))
override DEPLOY_MAIN_GUARD_DRY_RUN = $(findstring n,$(filter-out --% -O% -W% -o% -I% -l% -j%,$(firstword -$(call DEPLOY_MAIN_GUARD_FLAGS,$(1))) $(filter -%,$(call DEPLOY_MAIN_GUARD_FLAGS,$(1)))))

# An empty or whitespace DEPLOYMENT_STAGE (`make deploy-flink DEPLOYMENT_STAGE=`) counts as staging: a
# script defaulting the stage to staging deploys staging with it.
override DEPLOY_MAIN_GUARD_HIT := $(strip $(filter $(DEPLOY_MAIN_GUARD_ALWAYS_GOALS),$(MAKECMDGOALS)) \
	$(if $(or $(filter staging,$(strip $(DEPLOYMENT_STAGE))),$(if $(strip $(DEPLOYMENT_STAGE)),,empty)),$(filter $(DEPLOY_MAIN_GUARD_GOALS),$(MAKECMDGOALS))))

ifneq ($(DEPLOY_MAIN_GUARD_HIT),)
ifneq ($(wildcard $(MAKEFILE_DIR)../.kiro/deploy-main-guard),)
ifneq ($(call DEPLOY_MAIN_GUARD_DRY_RUN,$(MAKEFLAGS)),)
$(if $(filter 0,$(MAKELEVEL)),$(shell echo "deploy main guard: skipped under make -n (dry run)" >&2))
else
# The repo-locating GIT_* variables are dropped so an inherited GIT_DIR can't read another repo's HEAD.
override DEPLOY_MAIN_GUARD_HEAD := $(shell env -u GIT_DIR -u GIT_WORK_TREE -u GIT_INDEX_FILE -u GIT_COMMON_DIR \
	-u GIT_OBJECT_DIRECTORY -u GIT_ALTERNATE_OBJECT_DIRECTORIES -u GIT_NAMESPACE git -C '$(MAKEFILE_DIR)..' rev-parse --verify --quiet 'HEAD^{commit}' 2>/dev/null)
ifeq ($(if $(filter-out 0,$(MAKELEVEL)),$(if $(DEPLOY_MAIN_GUARD_HEAD),$(filter $(DEPLOY_MAIN_GUARD_HEAD),$(DEPLOY_MAIN_GUARD_PASSED)))),)
override DEPLOY_MAIN_GUARD_RC := $(shell DEPLOY_ALLOW_NOT_MAIN='$(subst ','\'',$(DEPLOY_ALLOW_NOT_MAIN))' bash '$(MAKEFILE_DIR)scripts/require_main_ancestor.sh' 1>&2; echo $$?)
ifneq ($(DEPLOY_MAIN_GUARD_RC),0)
$(error deploy main guard refused '$(DEPLOY_MAIN_GUARD_HIT)' (DEPLOYMENT_STAGE=$(strip $(DEPLOYMENT_STAGE))); see the message above. Override: DEPLOY_ALLOW_NOT_MAIN=1)
endif
override DEPLOY_MAIN_GUARD_PASSED := $(DEPLOY_MAIN_GUARD_HEAD)
export DEPLOY_MAIN_GUARD_PASSED
endif
endif
endif
endif

# ===== CDK pin guard (prompt 368) =====
#
# A CDK deploy or diff refuses to run unless deployment/.venv holds exactly the aws-cdk-lib, Flink alpha and
# constructs versions requirements.txt pins. Another aws-cdk-lib synthesizes other templates: from a venv on
# 2.257.0, `make diff-ota` showed the CDK provider Lambdas going nodejs24.x -> nodejs22.x against stacks
# deployed from 2.272.0 (prompt 357).
#
# Checked at parse time for the same reason as the deploy main guard above (deploy targets chain through
# prerequisites), for every goal in its two lists except the ones that run no CDK (CDK_PIN_GUARD_NO_CDK_GOALS:
# aws CLI, S3 and Flink-API recipes with no prerequisites), plus the CDK diff/synth targets below, on every stage.
# Skipped under make -n, and when requirements.txt is absent (the main guard's test sandbox copies only the
# Makefile; MAKEFILE_DIR=<elsewhere> on the command line reaches the same skip, as it bypasses the main guard).
# Override: CDK_PIN_ALLOW_MISMATCH=1 as a make argument (exactly 1; prints a warning; reaches sub-makes). From the
# environment it is ignored, so an export left in a shell can't turn the guard into a warning (except inside an
# exported MAKEFLAGS, which make treats as command line: that is how it reaches sub-makes). Not guarded, on purpose: bootstrap targets
# (cdk bootstrap), tear-down-staging (cdk destroy) and staging-status (cdk list), which deploy no app template.
# destroy-fwe-lake is checked anyway, at its child $(MAKE) _fwe-lake. prod-deploy and clean-deploy-test are
# listed so they refuse before their prompts and early phases, not only at their child deploy-all. Pinned by
# deployment/scripts/tests/test_check_cdk_pin.py: every diff-*/synth-* target must be in CDK_PIN_GUARD_EXTRA_GOALS,
# and no CDK_PIN_GUARD_NO_CDK_GOALS recipe may run cdk, $(MAKE) or have a prerequisite.
override CDK_PIN_GUARD_EXTRA_GOALS := diff-ota diff-stage-owner-stacks diff-subscriptions diff-cs-portal-backends \
	diff-fwe-lake synth-connected-services _fwe-lake prod-deploy clean-deploy-test
override CDK_PIN_GUARD_NO_CDK_GOALS := fw-processor-own-key fw-processor-shared-key seed-manifest seed-manifest-oem1 \
	sync-manifests regenerate-runtime-config configure-flink
override CDK_PIN_GUARD_HIT := $(strip $(filter $(filter-out $(CDK_PIN_GUARD_NO_CDK_GOALS),$(DEPLOY_MAIN_GUARD_GOALS) \
	$(DEPLOY_MAIN_GUARD_ALWAYS_GOALS)) $(CDK_PIN_GUARD_EXTRA_GOALS),$(MAKECMDGOALS)))

ifneq ($(CDK_PIN_GUARD_HIT),)
ifneq ($(wildcard $(MAKEFILE_DIR)requirements.txt),)
ifeq ($(call DEPLOY_MAIN_GUARD_DRY_RUN,$(MAKEFLAGS)),)
override CDK_PIN_GUARD_RC := $(shell if [ -x '$(MAKEFILE_DIR).venv/bin/python' ]; then \
	'$(MAKEFILE_DIR).venv/bin/python' '$(MAKEFILE_DIR)scripts/check_cdk_pin.py' --requirements '$(MAKEFILE_DIR)requirements.txt' 1>&2; \
	else echo "❌ CDK pin check: deployment/.venv/bin/python missing; run 'make install' first" >&2; false; fi; echo $$?)
ifneq ($(CDK_PIN_GUARD_RC),0)
ifeq ($(origin CDK_PIN_ALLOW_MISMATCH) $(strip $(CDK_PIN_ALLOW_MISMATCH)),command line 1)
$(warning CDK pin guard: CDK_PIN_ALLOW_MISMATCH=1, running '$(CDK_PIN_GUARD_HIT)' from a venv that differs from requirements.txt)
else
$(error CDK pin guard refused '$(CDK_PIN_GUARD_HIT)'; see the message above. Override (make argument): CDK_PIN_ALLOW_MISMATCH=1)
endif
endif
endif
endif
endif
