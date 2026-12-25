"""Simulation container-image source configuration + reference resolver.

Single source of truth for how ``SimulationStack`` decides which container
images to run for the two simulation workloads (``sim-service`` and
``fwe-agent``). Pure stdlib — **no CDK imports** — so it is trivially unit
testable (``deployment/scripts/test_sim_image_resolution.py``) and importable
from both the stack (at synth) and any tooling.

Design: spec ``.kiro/specs/2026-06-16-cms-sim-images-codebuild-ecr/spec.md``,
verified patterns in ``docs/tech.md`` (ADDENDUM 2026-06-16 (2)).

Two modes (env ``SIM_IMAGE_MODE``):

* ``published`` (default) — reference a prebuilt image from the AWS Solutions
  public ECR registry via ``ecs.ContainerImage.from_registry(...)``. No local
  container builder required. This is the fresh-customer / release path.
* ``asset`` — build locally from ``services/simulation`` via
  ``ecs.ContainerImage.from_asset(..., platform=LINUX_ARM64)`` (Option A; needs
  a builder + ``CDK_DOCKER``). Dev inner-loop escape for editing the sim source.

The published registry + tag follow the AWS Solutions Engineering public-ECR
convention (env ``PUBLIC_ECR_REGISTRY`` / ``PUBLIC_ECR_TAG``), with safe
defaults so an unset environment still resolves to a concrete, non-empty
reference. An explicitly-empty value is a hard error (no synth-time-empty
foot-gun — mirrors the runtimeConfig-race discipline, commit ``1a96302``).
"""
from __future__ import annotations

from typing import Mapping

# --- Pinned defaults -------------------------------------------------------
# Tracks the solution release / public-mirror tag. Bump in lockstep with the
# image publish (``make publish-public-ecr``). CMS release at authoring: v0.2.6.
# Bumped to v0.2.8 on 2026-08-03: images pushed to public.ecr.aws/o0q5e8r2 and the
# publish_preflight gate (spec 2026-08-02-publish-flow-extract) now enforces that this
# constant equals the tag being published, so v0.2.7/v0.2.8 drift cannot recur silently.
# Bumped to v0.3.2 on 2026-08-19: republished so the pinned image carries the
# simulation_api.py argv fix (request-reachable code execution via python -c
# source interpolation) - issues/2026-08-19-cms-sim-api-subprocess-source-interpolation/.
# Superseded comment for v0.3.1 follows:
# Bumped to v0.3.1 on 2026-08-19: republished so the pinned image carries the
# presenceOwner fencing token (defect C). Prior: v0.3.0 carried the heartbeat.
# Superseded comment for v0.3.0 follows:
# Bumped to v0.3.0 on 2026-08-19: republished so the pinned image carries the
# PresenceLoop.heartbeat() lastSeenAt fix
# (issues/2026-08-19-cms-presence-lastseenat-stale-and-no-reaper/). The v0.2.9
# republish earlier the same day carried the presence loop itself.
# Bumped to v0.4.0 on 2026-09-25: republished so the pinned image carries the
# SOVD sidecar handlers (routine_sims.py, sovd_payload_sizing.py,
# uds_freeze_frame_fixtures.py) and the _shared/routine_catalog overlay that
# the sidecar imports for F2.3's fail-closed safety_class check. v0.3.2 was
# built from 4ca1b7ce (2026-08-19), which predates the SOVD sidecar and the
# _shared/ Dockerfile COPY that landed in c3f4a49d (2026-09-08). Also required
# an update to scripts/stage_ecr_resources.sh to overlay services/_shared/
# into ecr/cms-sim-service/, mirroring the synth-path staging in
# simulation_stack._stage_sim_service_context() — the asset and published
# paths had silently diverged since c3f4a49d.
# Bumped to v0.5.0 on 2026-11-10 for the next CMS release: v0.4.1 was built from
# 927b2fcd, and 93 files under services/simulation had changed since (among them
# the Dockerfile, simulation_api.py, realtime_telemetry_simulator.py,
# routine_sims.py, can_encoder.py and the new live_tier/ package).
# Both images rebuilt from the commit below; services/simulation/Dockerfile.fwe and
# fwe_patches/ are unchanged since v0.4.1, so cms-fwe-agent differs only by its
# refreshed ubuntu:22.04 base layers.
# Bumped to v0.5.1 on 2026-12-06 for FWE parity 2a's C3 window-function fix (user's go,
# deploy-plan-g10.md § "Patch 6 rollout and T10.3 re-run"): Dockerfile.fwe now applies
# fwe_patches/0006-window-function-condition-not-static.patch. ONLY ``cms-fwe-agent`` is
# published at v0.5.1 (``PUBLISH_IMAGES=cms-fwe-agent``); it differs from v0.5.0 only by
# patch 6 (one three-line hunk in InspectionMatrixExtractor.cpp, compiled in).
# ``cms-sim-service:v0.5.1`` does NOT exist (user, 2026-12-06: no retag of the v0.5.0
# build from 140cc6d5d). Until ``cms-sim-service`` is republished at this tag, every
# simulation-stack deploy must run ``SIM_IMAGE_MODE_CMS_SIM_SERVICE=asset`` (with
# ``SIM_IMAGE_MODE_CMS_FWE_AGENT=published``): a published-mode sim-service reference
# would name a missing tag, which the provenance gate below cannot see.
# Bumped to v0.5.2 on 2026-12-08 for FWE parity stage 4 (spec 2026-12-02-fwe-edge-interfaces,
# deploy-plan-g11.md step 8.3; user's go): Dockerfile.fwe builds FWE v1.3.5 with SOME/IP on, patches
# 0004-0007 (0007: no device shadow over SOME/IP), the 5 s minimum fetch interval, and CMS's launcher
# (/usr/bin/aws-iot-fleetwise-edge starts the SOME/IP simulator, then execs the binary in
# /usr/libexec/aws-iot-fleetwise/). ONLY ``cms-fwe-agent`` is published at v0.5.2; the tested candidate
# was built at 5d4893322 (agent inputs unchanged since). ``cms-sim-service:v0.5.2`` does NOT exist:
# sim-stack deploys keep ``SIM_IMAGE_MODE_CMS_SIM_SERVICE=asset`` (see the v0.5.1 note above).
# Bumped to v0.5.0 on 2026-12-10 for the CMS v0.5.0 release (the git tag and this pin must match:
# publish_preflight in scripts/lib/publish-config.sh). BOTH images republish at v0.5.0 from the commit
# below (G15 finding 11: cms-fwe-agent:v0.5.2 and cms-sim-service were both stale against main). This
# reuses the v0.5.0 tag: the earlier v0.5.0 images (cms-fwe-agent sha256:df53f38a..., cms-sim-service
# sha256:059d612d...) predate stage 4 and are overwritten by the release publish. UNTIL THAT PUBLISH
# RUNS, a published-mode simulation deploy from this commit pulls those OLD v0.5.0 images (the
# provenance gate cannot see image content); deploy the simulation stack with SIM_IMAGE_MODE=asset
# until `make -C deployment publish-public-ecr VERSION=v0.5.0` has run.
# Superseded: v0.5.2 (2026-12-08, cms-fwe-agent only, stage 4; note above).
# Bumped to v0.6.0 on 2026-12-20 for the CMS v0.6.0 release. BOTH images republish at v0.6.0 from the
# commit below (they carry VSS 6.1, critical events 2a/2b, the towed bus hold, urllib3 2.8.1 + certifi and
# the published-context fix of issue 2026-12-18-published-sim-image-drops-nested-json). Until
# `make -C deployment publish-public-ecr VERSION=v0.6.0` has run, `cms-sim-service:v0.6.0` and
# `cms-fwe-agent:v0.6.0` don't exist: deploy the simulation stack with SIM_IMAGE_MODE=asset.
# Superseded: v0.5.0 (2026-12-10, note above).
# Bumped to v0.6.1 on 2026-12-22 for the CMS v0.6.1 release. Only cms-sim-service is rebuilt (it adds
# --ce-onset-s); cms-fwe-agent:v0.6.1 is the v0.6.0 image retagged (its inputs are unchanged since
# 520813d28). Until `make -C deployment publish-public-ecr VERSION=v0.6.1 PUBLISH_IMAGES=cms-sim-service` and the
# agent retag have run, neither v0.6.1 tag exists: deploy the simulation stack with SIM_IMAGE_MODE=asset.
# Superseded: v0.6.0 (2026-12-20, note above).
# Bumped to v0.6.2 on 2026-12-24 for the CMS v0.6.2 release. BOTH images are rebuilt: cms-fwe-agent builds FWE with
# MicroPython custom functions (Dockerfile.fwe --with-micropython-support, fwe_patches/0008) and cms-sim-service
# carries realtime_telemetry_simulator.py's changes since v0.6.1. Until
# `make -C deployment publish-public-ecr VERSION=v0.6.2` has run, neither v0.6.2 tag exists: deploy the simulation
# stack with SIM_IMAGE_MODE=asset. Superseded: v0.6.1 (2026-12-22, note above).
# Published 2026-12-24 12:59Z: cms-sim-service:v0.6.2 = sha256:3553c77d94115f626c2418d5828e05e00af65198fec16881df91f818402dfb56,
# cms-fwe-agent:v0.6.2 = sha256:03cc0ed2b930c7fc64ad44a1aa4cc70279a9f0a1116ed8d5c1a6bdef78b3a3ff (FWE 1.3.5 with MicroPython).
SIM_IMAGE_VERSION: str = "v0.6.2"

# Git commit the images at ``SIM_IMAGE_VERSION`` were built from.
#
# Bump this in the SAME commit as ``SIM_IMAGE_VERSION`` on every
# ``make publish-public-ecr`` (Guard 1 in that target enforces the tag half;
# ``check_published_image_provenance`` below enforces this half).
#
# Why it exists: ``published`` is the DEFAULT mode, so a plain
# ``make deploy-simulation`` pulls this pinned tag. When simulation source moves
# ahead of the published image, the container silently runs old code — which is
# precisely what the ``get_sim_image_mode`` docstring below warned about on
# 2026-08-04 and what happened anyway on 2026-08-13: task-def rev 18 pinned
# v0.2.8 (published 08-03) while ``PresenceLoop`` had landed in source on 08-05,
# so the vehicle-ecu sidecar ran an image with no presence loop at all, exited 0
# after 3.6s, and was never restarted. A warning in a docstring did not prevent
# it; a synth-time gate does. See
# ``issues/2026-08-19-cms-vehicle-ecu-presence-not-resident/``.
#
# Value below is ``9b1db9a85`` (2026-12-06): the 2a commit just before the v0.5.1 bump,
# i.e. ``main`` 41084281d (2b landed) plus FWE patch 6. The bump commit touches only this
# file, so the provenance check's paths are byte-equal at both commits.
# ``cms-fwe-agent:v0.5.1`` is built from it (Dockerfile.fwe + fwe_patches/0004-0006); it
# replaces ``cms-fwe-agent:v0.5.0`` = sha256:df53f38a3cd44c0df47990bc65a0d9f0afe6231c4d3be3a1113ff51a63bcdd38
# (still tagged v0.5.0). This commit does NOT describe a ``cms-sim-service`` image: none
# was published at v0.5.1 (see the SIM_IMAGE_VERSION comment), so the gate passing here
# says nothing about that image. Rollback of the staging deploy: re-register the saved
# pre-deploy task definitions (a stack deploy replaces and deregisters them), not a
# revert-and-redeploy, which would rebuild the sim-service asset from the current tree.
# Superseded comment for v0.5.0's eighth publish (2026-12-03 14:26Z) follows:
# Value below is ``140cc6d5d`` — the CMS commit cms-sim-service:v0.5.0 was republished from
# (2026-12-03 14:26Z, spec 2026-12-01-fwe-campaign-sync-correctness T7.3, PUBLISH_IMAGES=cms-sim-service, under the
# user's approval for that rollout). It adds CAN frame 457 DIAG_FAULT_STATUS (the 24 fault/status signals 300-323)
# to the DBC and the encoder: digest
# sha256:059d612d86b07cb6b3b3a1cb587f60357cd9f7b6a49aaf85c18452f72adb15bd. The image it replaces is
# sha256:43ee80bed9e6a94a4aa09b7a03a63eac79f9288a2090a7cf2948778e95260a0c (pushed 2026-11-11; the rollback: pull it by
# digest, tag it v0.5.0, push, and revert this commit). cms-fwe-agent:v0.5.0 was not rebuilt: its inputs
# (Dockerfile.fwe, fwe_patches/) are unchanged since 4aa359c2f, so it is still
# sha256:df53f38a3cd44c0df47990bc65a0d9f0afe6231c4d3be3a1113ff51a63bcdd38.
# Superseded comment for v0.5.0's seventh publish (2026-12-02, spec 2e) follows:
# Value below is ``4aa359c2f`` — the CMS commit whose image inputs both v0.5.0 images
# match (2026-12-02, spec 2026-12-02-fwe-agent-feature-flags, under the user's standing approval
# for this rollout). cms-fwe-agent:v0.5.0 was republished at 16:41Z with FleetWise Edge v1.3.5 built
# --with-custom-function-examples --with-store-and-forward-support on top of the earlier flags, and
# patch 5 (no IoT Jobs receivers or handler): digest
# sha256:df53f38a3cd44c0df47990bc65a0d9f0afe6231c4d3be3a1113ff51a63bcdd38, image ID
# sha256:df9eb52a882c..., the same image that passed the staging live check as task definition
# revision cms-staging-fwe-agent:67. cms-sim-service:v0.5.0 was not rebuilt: its inputs are unchanged
# since 5d49bd189 (only Dockerfile.fwe and fwe_patches/0005 differ from 138deda13). The agent it
# replaces is sha256:9fdaf4a94f9b9d0ac7e364ccd6d46944bf728582d69ea0b4728f3b542163c1fe (FWE v1.3.5 without
# the two flags), still in the repository untagged (the rollback: pull it by digest, tag it v0.5.0,
# push).
# Superseded comment for v0.5.0's sixth publish (2026-12-02 12:47Z, spec 2d) follows:
# Value below is ``138deda13`` — the CMS commit whose image inputs both v0.5.0 images
# match (2026-12-02, spec 2026-12-01-fwe-agent-v1-3-5, user go for G3). cms-fwe-agent:v0.5.0
# was republished at 12:47Z with FleetWise Edge v1.3.5 (Dockerfile.fwe: FWE_VERSION v1.3.5,
# FWE_COMMIT d5933ee2, four patches with counting build checks): digest
# sha256:9fdaf4a94f9b9d0ac7e364ccd6d46944bf728582d69ea0b4728f3b542163c1fe, image ID
# sha256:4ecaeced5c77..., the same image that passed the staging live check as task
# definition revision cms-staging-fwe-agent:66. cms-sim-service:v0.5.0 was not rebuilt
# (sha256:43ee80bed9e6..., pushed 2026-11-11): its inputs are unchanged since 5d49bd189
# (check_published_image_provenance: no drift). The FWE 1.3.2 agent it replaces is
# sha256:dfdbc44a843fbb7a679907587fedcf6cc758945fa249121e7d40ae70a977e944, still in the
# repository untagged (the rollback: pull it by digest, tag it v0.5.0, push).
# Superseded comment for v0.5.0's fifth publish (2026-11-11) follows:
# Value below is ``5d49bd189`` — the CMS commit cms-sim-service:v0.5.0 was
# republished from a fifth time (2026-11-11, before the CMS v0.5.0 tag, per prompt
# 435 / user go "yes to all") to carry the EV scan fix
# (issues/2026-11-11-ev-scan-ecu-list/, realtime_telemetry_simulator.py): an electric
# car's full DTC scan reports the EV's own ECUs (Engine and EVAP only when they hold
# a code), and its MQTT telemetry carries no turboBoost key. It also carries the
# trip-start idle fix (issues/2026-11-11-trip-start-agent-idles-in-new-york/, Lambda
# side only). Dockerfile.fwe and fwe_patches/ are unchanged, so cms-fwe-agent:v0.5.0
# was not rebuilt (PUBLISH_IMAGES=cms-sim-service).
# Superseded comment for v0.5.0's fourth publish (2026-11-11 18:46Z) follows:
# Value was ``742f13557`` — CMS main HEAD when cms-sim-service:v0.5.0 and
# cms-fwe-agent:v0.5.0 were republished a fourth time (2026-11-11, before the CMS
# v0.5.0 tag, per prompt 424 / user go "yes to all") to carry two simulator fixes
# (issues/2026-11-11-dl1-n1-diagnostics-session-detail/): freeze frames that fit the
# code and the car's powertrain (uds_freeze_frame_fixtures.py; an EV's C0035 frame
# carries wheel speeds and brake pressure, not engine RPM), and a finished trip
# leaves the car at speed 0 (realtime_telemetry_simulator.py). Dockerfile.fwe and
# fwe_patches/ are unchanged.
# Superseded comment for v0.5.0's third publish (2026-11-11 15:54Z) follows:
# Value was ``1eeef1a4b`` — CMS main HEAD when cms-sim-service:v0.5.0 and
# cms-fwe-agent:v0.5.0 were republished a third time (2026-11-11, before the CMS
# v0.5.0 tag, per prompt 412 / PO go ~15:38Z) to carry the SOVD read CAN-bus fix
# in realtime_telemetry_simulator.py (reads open the car's own CAN_BUS0, not
# vcan0; issues/2026-11-11-sovd-read-dtcs-wrong-can-bus/). Dockerfile.fwe and
# fwe_patches/ are unchanged, so cms-fwe-agent differs only by refreshed base
# layers, if any. Read the pushed digests back with
# ``aws ecr-public describe-images --region us-east-1 --repository-name <name>
# --image-ids imageTag=v0.5.0``.
# Superseded comment for v0.5.0's second publish (2026-11-11 13:25Z) follows:
# Value was ``007084409`` — CMS main HEAD when cms-sim-service:v0.5.0 and
# cms-fwe-agent:v0.5.0 were republished (2026-11-11, before the CMS v0.5.0 tag,
# per prompt 418 / PO decisions 11-10 ~21:01Z) to carry the refusal-text fix
# in realtime_telemetry_simulator.py (issues/2026-11-11-sim-refusal-text-
# carries-internal-notes/). services/simulation/Dockerfile.fwe and fwe_patches/
# are unchanged since v0.4.1, so cms-fwe-agent differs only by this republish's
# refreshed ubuntu:22.04 base layers. Read the pushed digests back with
# ``aws ecr-public describe-images --region us-east-1 --repository-name <name>
# --image-ids imageTag=v0.5.0``.
# Superseded comment for v0.5.0's first publish (2026-11-10) follows:
# Value was ``317d24fc`` — CMS main HEAD when cms-sim-service:v0.5.0 and
# cms-fwe-agent:v0.5.0 were built and pushed (2026-11-10, from a clean detached
# worktree at the commit that carries this bump, whose services/simulation and
# services/_shared trees equal 317d24fc's). Read the pushed digests back with
# ``aws ecr-public describe-images --region us-east-1 --repository-name <name>
# --image-ids imageTag=v0.5.0``.
# Superseded comment for v0.4.1 follows:
# Value was ``927b2fcd`` — HEAD when cms-fwe-agent:v0.4.1 and
# cms-sim-service:v0.4.1 were built (2026-09-29T11:57:41Z / 11:57:55Z, pushed
# 12:00:01Z / 12:00:07Z, digests sha256:3e620466… / sha256:fc57b849…), with
# services/simulation clean against it. v0.4.1 therefore carries **Patch 4**
# (5821b28f) — the ISO-TP socket close on the UDS error paths — which v0.4.0 does
# NOT.
#
# This pin was corrected after the fact, not written at publish time, and the gap
# is the reason `cdk diff` could not run at all: the images were published and
# deployed via ``PUBLIC_ECR_TAG=v0.4.1``, and that override makes
# ``check_published_image_provenance`` return early ("provenance is unknowable
# rather than violated"), so nothing forced the bump. The pin was left describing
# v0.4.0 while staging ran v0.4.1. Deploying from the repo in that state would
# have rolled the agent BACK to v0.4.0 and reintroduced the leak the spec exists
# to fix. See issues/2026-09-29-fwe-agent-v0-4-1-image-tag-diverges-from-git-tag/.
# Superseded comment for v0.4.0's rebuild (2026-09-26) follows:
# Value was ``6d67193c`` — HEAD when cms-sim-service:v0.4.0 was rebuilt and
# re-pushed (2026-09-26, digest sha256:47215756…), with services/simulation and
# services/_shared/ clean against it. The rebuild adds the healthy-trip fix
# (48544764: random faults off by default, so healthy trips raise no
# P0299/P0562/P0001). cms-fwe-agent:v0.4.0 is unchanged (Dockerfile.fwe copies
# nothing from services/simulation).
# Superseded comment for the first v0.4.0 push (2026-09-25) follows:
# Value was ``c3e5a555`` — HEAD at the v0.4.0 publish (2026-09-25), with
# services/simulation and services/_shared/ clean against it. v0.4.0 therefore
# carries the SOVD sidecar (routine_sims.py, sovd_payload_sizing.py,
# uds_freeze_frame_fixtures.py from c3f4a49d + 89ac5f0c), the _shared/ overlay
# for `_shared.routine_catalog`, and every sim fix through the diagnostics-IA
# pre-deploy fixes at c3e5a555.
# Superseded comment for v0.3.0 follows:
# Value below is ``c4232950`` — HEAD at the v0.3.0 publish (2026-08-19), with
# services/simulation clean against it. v0.3.0 therefore carries PresenceLoop
# (03d012b4), every sim fix through a918ce35, and the lastSeenAt heartbeat
# (6492e31d).
# Value below (2026-12-08, v0.5.2) is the stage 4 commit just before the v0.5.2 bump: `main`
# dbca96159 plus stage 4 records; agent inputs equal 5d4893322's, where the tested candidate was built.
# Superseded: ``9b1db9a85`` for v0.5.1 (2a's patch 6).
# Value below (2026-12-10, v0.5.0 release) is the release branch commit just before this bump: `main`
# dcd2a2f83 (critical events landed) plus the release commits; the bump commit touches only this file,
# so the image source paths are byte-equal at both. Both images are built from it at publish.
# Superseded: ``ffbb5ad47`` for v0.5.2 (stage 4, cms-fwe-agent only).
# Value below (2026-12-20, v0.6.0 release) is the commit just before this bump (`main` 1f7ecfc69 plus the
# zstandard test pin and CHANGELOG); the bump touches only this file and a doc line, so the image source
# paths are byte-equal at both. Superseded: ``dafdc2c40`` for v0.5.0.
# Value below (2026-12-22, v0.6.1 release) is the commit just before this bump (`main` 496d3118d plus the
# CHANGELOG critical-campaigns line); the bump touches only this file and a doc line, so the image source paths
# are byte-equal at both. cms-fwe-agent's inputs equal 520813d28's too. Superseded: ``520813d28`` for v0.6.0.
# Value below (2026-12-24, v0.6.2 release) is `main` a4e151bdd, the commit both v0.6.2 images are built from; the
# release commits after it touch no image source path. Superseded: ``dbe99198f`` for v0.6.1.
SIM_IMAGE_SOURCE_COMMIT: str = "a4e151bdda9fc25ad9f8dcee79a68a9f2a23851c"

# Default public registry that published images are pulled from when
# PUBLIC_ECR_REGISTRY is unset. TEMPORARY self-hosted namespace so fresh deploys
# pull with zero config; replace with a sanctioned / custom-alias registry once
# one is provisioned (one-line change here + the Makefile publish default).
DEFAULT_PUBLIC_ECR_REGISTRY: str = "public.ecr.aws/o0q5e8r2"

# Public ECR repository names — dir names under deployment/ecr/ MUST match
# these. Prefixed ``cms-`` to avoid collisions in the shared public namespace.
SIM_SERVICE_IMAGE_NAME: str = "cms-sim-service"
FWE_AGENT_IMAGE_NAME: str = "cms-fwe-agent"

# --- SDV-built FWE agent image (spec 2026-12-10-one-cloud-connection-per-car, D21, T4.4) ---
# After SDV D21 the car's FWE agent (FWE + the cms-vehicle-services extension) is built and
# published by the SDV repo, not from services/simulation/Dockerfile.fwe. It is pinned by
# DIGEST, not tag: CMS git cannot see the SDV image's content, so the tag-plus-git provenance
# gate below does not apply to it, and a digest is the only pin that names exactly one image.
#
# PLACEHOLDER. Group 5 publishes the image and records its digest; until this constant is
# replaced, published-mode synth of the simulation stack records a CDK error annotation on
# FweAgentTaskDef, so `cdk synth` and `cdk deploy` fail. SIM_IMAGE_ALLOW_STALE does NOT bypass
# it (a placeholder is not a stale image, it is no image). Keep this on its branch until
# Group 8 (tasks.md T4.4 Constraints).
SDV_FWE_AGENT_IMAGE_NAME: str = "cms-fwe-agent"
SDV_FWE_AGENT_IMAGE_DIGEST_PLACEHOLDER: str = "sha256:" + "0" * 64
SDV_FWE_AGENT_IMAGE_DIGEST: str = SDV_FWE_AGENT_IMAGE_DIGEST_PLACEHOLDER

# Build context of the published images, as staged by
# ``deployment/scripts/stage_ecr_resources.sh`` (publish) and
# ``simulation_stack._stage_sim_service_context()`` (asset mode). Both images
# use ``services/simulation/`` as the context root; an overlay maps a top-level
# context directory to the repo directory staged into it. Keep these in step
# with those two staging paths. ``deployment/ecr/`` is NOT a source: it is the
# gitignored output of the staging script.
#
# The provenance gate watches what each Dockerfile COPYs or ADDs, derived by
# ``sim_image_source_paths`` below, instead of a hand-written path list. The
# hand list (``("services/simulation",)``) missed the ``_shared/`` overlay that
# the sim-service Dockerfile has copied since c3f4a49d (2026-09-08):
# issues/2026-11-10-sim-image-provenance-misses-shared/.
SIM_IMAGE_CONTEXT_ROOT: str = "services/simulation"
SIM_IMAGE_BUILDS: tuple[tuple[str, str, Mapping[str, str]], ...] = (
    # (image name, repo path of its Dockerfile, {context dir: repo dir} overlays)
    (SIM_SERVICE_IMAGE_NAME, "services/simulation/Dockerfile",
     {"_shared": "services/_shared"}),
    (FWE_AGENT_IMAGE_NAME, "services/simulation/Dockerfile.fwe", {}),
)

# --- Modes -----------------------------------------------------------------
SIM_IMAGE_MODE_PUBLISHED: str = "published"
SIM_IMAGE_MODE_ASSET: str = "asset"
_VALID_MODES = (SIM_IMAGE_MODE_PUBLISHED, SIM_IMAGE_MODE_ASSET)

# Env var names (AWS Solutions public-ECR convention)
ENV_MODE = "SIM_IMAGE_MODE"
ENV_REGISTRY = "PUBLIC_ECR_REGISTRY"
ENV_TAG = "PUBLIC_ECR_TAG"
# Explicit, auditable escape from the provenance gate below. Same philosophy as
# PUBLISH_SKIP_SIM_IMAGE_PREFLIGHT in scripts/lib/publish-config.sh: a gate with
# no documented override is a gate somebody deletes the first time it is
# inconvenient.
ENV_ALLOW_STALE = "SIM_IMAGE_ALLOW_STALE"


def get_sim_image_mode(env: Mapping[str, str], image_name: str | None = None) -> str:
    """Return the validated simulation image mode from the environment.

    Defaults to ``published`` when unset. Raises ``ValueError`` on an
    unrecognized value so a typo fails loudly rather than silently selecting
    a build path.

    ``image_name`` enables a **per-image override** via
    ``SIM_IMAGE_MODE_<IMAGE>`` (e.g. ``SIM_IMAGE_MODE_CMS_FWE_AGENT=published``
    alongside a global ``SIM_IMAGE_MODE=asset``). The per-image value wins when
    set; otherwise the global applies.

    Why this exists: the two simulation images have very different build costs.
    ``cms-sim-service`` is a Python image that builds in seconds, while
    ``cms-fwe-agent`` compiles aws-iot-fleetwise-edge (and the AWS SDK for C++)
    from source and takes tens of minutes. Iterating on Python behaviour should
    not require rebuilding an unchanged C++ image, and — worse — the reverse
    trap is silent: deploying wholly in ``published`` mode to avoid that
    rebuild ships a *stale* sim-service image, so new simulator code appears
    deployed while the container runs the last published build. This override
    lets each image pick the correct source independently, which is the only
    way to get a fast loop AND a truthful one.

    Added 2026-08-04 for spec ``2026-08-04-cms-vehicle-trip-lifecycle-split``
    Group 5, where verifying the new presence loop required an asset
    ``cms-sim-service`` while ``cms-fwe-agent`` was unchanged.
    """
    per_image = None
    if image_name and image_name.strip():
        suffix = image_name.strip().upper().replace("-", "_")
        per_image = env.get(f"{ENV_MODE}_{suffix}")

    raw = per_image if per_image is not None else env.get(ENV_MODE, SIM_IMAGE_MODE_PUBLISHED)
    mode = raw.strip()
    if mode not in _VALID_MODES:
        source = (
            f"{ENV_MODE}_{image_name.strip().upper().replace('-', '_')}"
            if per_image is not None else ENV_MODE
        )
        raise ValueError(
            f"{source}={mode!r} is invalid; expected one of {_VALID_MODES}"
        )
    return mode


def resolve_sim_image_ref(image_name: str, env: Mapping[str, str]) -> str:
    """Resolve the fully-qualified ``<registry>/<image_name>:<tag>`` reference
    for the ``published`` path.

    Registry/tag come from ``PUBLIC_ECR_REGISTRY`` / ``PUBLIC_ECR_TAG`` when
    set, else the pinned defaults. An **explicitly empty / whitespace** value
    is a hard error — the stack must never synthesize an empty image
    reference.
    """
    if not image_name or not image_name.strip():
        raise ValueError("image_name must be a non-empty string")

    registry = env.get(ENV_REGISTRY, DEFAULT_PUBLIC_ECR_REGISTRY)
    tag = env.get(ENV_TAG, SIM_IMAGE_VERSION)

    if not registry or not registry.strip():
        raise ValueError(
            f"{ENV_REGISTRY} resolved empty; refusing to synthesize an empty "
            "image reference. Unset it to use the default, or set a non-empty value."
        )
    if not tag or not tag.strip():
        raise ValueError(
            f"{ENV_TAG} resolved empty; refusing to synthesize an empty image "
            "reference. Unset it to use the default, or set a non-empty value."
        )

    return f"{registry.strip().rstrip('/')}/{image_name.strip()}:{tag.strip()}"


def resolve_sdv_fwe_agent_image_ref(env: Mapping[str, str],
                                    digest: str | None = None) -> str:
    """``<registry>/<SDV_FWE_AGENT_IMAGE_NAME>@<digest>`` for the SDV-built FWE agent.

    Registry follows ``PUBLIC_ECR_REGISTRY`` (empty is a hard error, as in
    ``resolve_sim_image_ref``). ``PUBLIC_ECR_TAG`` is ignored: this image is
    pinned by digest. A digest that is not ``sha256:<64 hex>`` is a hard error.
    """
    import re

    registry = env.get(ENV_REGISTRY, DEFAULT_PUBLIC_ECR_REGISTRY)
    if not registry or not registry.strip():
        raise ValueError(
            f"{ENV_REGISTRY} resolved empty; refusing to synthesize an empty "
            "image reference. Unset it to use the default, or set a non-empty value."
        )
    pinned = (SDV_FWE_AGENT_IMAGE_DIGEST if digest is None else digest).strip()
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", pinned):
        raise ValueError(f"SDV FWE agent digest {pinned!r} is not sha256:<64 hex>")
    return f"{registry.strip().rstrip('/')}/{SDV_FWE_AGENT_IMAGE_NAME}@{pinned}"


def sdv_fwe_agent_digest_refusal(digest: str | None = None) -> str | None:
    """Why the pinned SDV FWE agent digest must not deploy, or ``None`` if it may.

    The only refusal today is the placeholder. The simulation stack turns a
    non-``None`` result into a CDK error annotation (synth and deploy fail).
    """
    pinned = (SDV_FWE_AGENT_IMAGE_DIGEST if digest is None else digest).strip()
    if pinned == SDV_FWE_AGENT_IMAGE_DIGEST_PLACEHOLDER:
        return (
            "SDV_FWE_AGENT_IMAGE_DIGEST is the placeholder "
            f"{SDV_FWE_AGENT_IMAGE_DIGEST_PLACEHOLDER[:15]}...: the SDV-built FWE agent "
            "image is not published yet (spec 2026-12-10-one-cloud-connection-per-car "
            "Group 5). Record its digest in deployment/stacks/_sim_image_config.py "
            "before deploying the simulation stack."
        )
    return None


# --- SDV meridian-tcu-agent (OTA) image (SDV spec 2026-12-10-sdv-ota-v1a T11.1/T11.2) ---
# The OTA-capable agent (FWE + meridian-tcu-agent + meridian-tcu-supervisor, fleet flavour) for
# OTA-enrolled cars only: task family ``cms-<stage>-meridian-tcu-agent``. Every other car stays
# on ``cms-<stage>-fwe-agent``. Built and published by the SDV repo (T11.1: commit be1256a, tag
# ``sdv-be1256a``). Re-pinned 2026-12-17 to ``sdv-ffa5c29`` (built from SDV ``ffa5c29``; agent code as
# of ``af003db``; the supervisor's AWS credential-variable strip was added in ``2accd95``). Pinned by
# registry digest, never by tag: CMS git can't see the image's content, so the tag-plus-git
# provenance gate below can't apply to it.
MERIDIAN_TCU_AGENT_IMAGE_NAME: str = "meridian-tcu-agent"
MERIDIAN_TCU_AGENT_IMAGE_DIGEST: str = (
    "sha256:25aeb3c0e12a4dbb70afd890ce11f86d516df86bd4127fb7fb81406349b5bda3"
)


def resolve_meridian_tcu_agent_image_ref(env: Mapping[str, str],
                                         digest: str | None = None) -> str:
    """``<registry>/meridian-tcu-agent@<digest>``, the OTA agent image for the task family.

    Registry follows ``PUBLIC_ECR_REGISTRY`` (empty is a hard error, as in
    ``resolve_sim_image_ref``). ``PUBLIC_ECR_TAG`` and ``SIM_IMAGE_MODE`` don't apply: there is
    no asset build of this image in CMS. A digest that is not exactly ``sha256:<64 lowercase
    hex>`` (a tag, a placeholder of the wrong shape, an empty string) raises ``ValueError``, so
    synth fails rather than deploy an image nobody pinned.
    """
    import re

    registry = env.get(ENV_REGISTRY, DEFAULT_PUBLIC_ECR_REGISTRY)
    if not registry or not registry.strip():
        raise ValueError(
            f"{ENV_REGISTRY} resolved empty; refusing to synthesize an empty "
            "image reference. Unset it to use the default, or set a non-empty value."
        )
    pinned = MERIDIAN_TCU_AGENT_IMAGE_DIGEST if digest is None else digest
    if not isinstance(pinned, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", pinned):
        raise ValueError(
            f"meridian-tcu-agent image {pinned!r} is not a digest (sha256:<64 hex>); the OTA "
            "agent is pinned by digest only"
        )
    return f"{registry.strip().rstrip('/')}/{MERIDIAN_TCU_AGENT_IMAGE_NAME}@{pinned}"


# --- Guard 2: published-image source provenance ----------------------------
# issues/2026-08-19-cms-vehicle-ecu-presence-not-resident/
#
# ``published`` mode pulls a PINNED tag. Nothing previously related that tag to
# the simulation source in the checkout, so source could advance arbitrarily far
# ahead of the image while deploys reported success. This gate makes that state
# fail closed at synth.
#
# Deliberately git-provenance rather than a content digest: a digest would have
# to re-implement stage_ecr_resources.sh's prune_per_dockerignore to hash the
# same file set the image build sees, and would drift spuriously whenever that
# logic changed. Git already tracks "did these paths change".


def _repo_root() -> "Path":
    """Repo root, derived from this file's location (deployment/stacks/)."""
    from pathlib import Path

    return Path(__file__).resolve().parents[2]


# The staging script that assembles each published image's build context. It is
# a build input in its own right: an overlay added there changes what ships.
SIM_IMAGE_STAGING_SCRIPT: str = "deployment/scripts/stage_ecr_resources.sh"


def _dockerfile_instructions(text: str) -> list[str]:
    """Logical Dockerfile instructions: continuation lines joined, comments and
    blank lines dropped (Docker ignores both, including inside a continuation).
    Assumes the default ``\\`` escape character.
    """
    instructions: list[str] = []
    current: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.endswith("\\"):
            current.append(line[:-1].strip())
            continue
        current.append(line)
        instructions.append(" ".join(part for part in current if part))
        current = []
    if current:
        instructions.append(" ".join(part for part in current if part))
    return instructions


def dockerfile_copy_sources(text: str) -> list[str]:
    """Build-context sources named by every ``COPY``/``ADD`` in a Dockerfile.

    Handles the shell and JSON forms and leading flags (``--chown``, ``--link``
    ...). Skips ``--from=<stage>`` copies, which read another build stage rather
    than the context, heredoc sources, and remote ``ADD`` sources (URLs, git).

    Raises ``ValueError`` on an instruction it cannot read (malformed JSON form,
    no destination), so the caller can fall back to the whole build context.
    """
    import json

    sources: list[str] = []
    for instruction in _dockerfile_instructions(text):
        keyword, _, rest = instruction.partition(" ")
        if keyword.upper() not in ("COPY", "ADD"):
            continue
        rest = rest.strip()
        flags: list[str] = []
        while rest.startswith("--"):
            flag, _, rest = rest.partition(" ")
            flags.append(flag)
            rest = rest.strip()
        if any(flag.startswith("--from") for flag in flags):
            continue
        if rest.startswith("["):
            try:
                args = json.loads(rest)
            except json.JSONDecodeError as exc:
                raise ValueError(f"unreadable JSON form: {instruction!r}") from exc
            if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
                raise ValueError(f"JSON form is not a list of strings: {instruction!r}")
        else:
            args = rest.split()
        if len(args) < 2:
            raise ValueError(f"{keyword} needs a source and a destination: {instruction!r}")
        for source in args[:-1]:
            if source.startswith("<<"):  # heredoc: inline content, not a context file
                continue
            if "://" in source or source.startswith("git@"):  # remote ADD
                continue
            sources.append(source)
    return sources


def _context_source_repo_paths(source: str, overlays: Mapping[str, str]) -> list[str]:
    """Map one COPY source (relative to the build context) to repo paths."""
    import posixpath

    norm = posixpath.normpath(source.lstrip("/"))
    if norm == "." or norm == ".." or norm.startswith("../"):
        # ``COPY . .`` copies the whole context. Docker rejects sources outside
        # the context, so treat those as the whole context too.
        return [SIM_IMAGE_CONTEXT_ROOT, *overlays.values()]
    head, _, tail = norm.partition("/")
    if head in overlays:
        return [posixpath.join(overlays[head], tail) if tail else overlays[head]]
    return [posixpath.join(SIM_IMAGE_CONTEXT_ROOT, norm)]


def sim_image_source_paths(repo_root=None) -> tuple[str, ...]:
    """Repo-relative paths whose contents go into the published sim images.

    For each image in ``SIM_IMAGE_BUILDS``: its Dockerfile, the context's
    ``.dockerignore`` (it decides what a copied directory brings along), the
    staging script, and every ``COPY``/``ADD`` source mapped through the image's
    overlays. The results are git pathspecs, so a COPY glob stays a glob.

    Never raises. If a Dockerfile cannot be read or parsed, that image falls
    back to its whole build context, a superset of anything it could copy: a
    parse problem can over-report drift but never hide it.
    """
    from pathlib import Path

    root = Path(repo_root) if repo_root is not None else _repo_root()
    paths: set[str] = {SIM_IMAGE_STAGING_SCRIPT}
    for _image, dockerfile, overlays in SIM_IMAGE_BUILDS:
        paths.add(dockerfile)
        paths.add(f"{SIM_IMAGE_CONTEXT_ROOT}/.dockerignore")
        try:
            sources = dockerfile_copy_sources(
                (root / dockerfile).read_text(encoding="utf-8")
            )
        except (OSError, UnicodeDecodeError, ValueError):
            paths.add(SIM_IMAGE_CONTEXT_ROOT)
            paths.update(overlays.values())
            continue
        for source in sources:
            paths.update(_context_source_repo_paths(source, overlays))
    return tuple(sorted(paths))


def check_published_image_provenance(
    env: Mapping[str, str], repo_root=None
) -> tuple[list[str], str | None]:
    """Compare simulation source against the commit the pinned image was built from.

    The compared paths are ``sim_image_source_paths``: what the two images'
    Dockerfiles copy (including ``services/_shared`` via the sim-service
    overlay), the Dockerfiles themselves, ``.dockerignore`` and the staging
    script.

    Returns ``(drifted_paths, undeterminable_reason)``:

    * ``([], None)`` — in sync; the published image matches the source.
    * ``([paths...], None)`` — drift detected; the pinned image is stale.
    * ``([], "<reason>")`` — could not determine (no git metadata, unknown
      commit, explicit tag override). Callers MUST treat this as *allow* with a
      warning, never as a failure: the fresh-customer path is a release archive
      with no ``.git``, and that path is the entire reason ``published`` mode
      exists. Failing there would break the only consumer it serves.

    Never raises, never makes network calls, never needs AWS credentials.
    """
    import shutil
    import subprocess

    commit = (SIM_IMAGE_SOURCE_COMMIT or "").strip()
    if not commit:
        return [], "SIM_IMAGE_SOURCE_COMMIT is unset"

    # An explicit PUBLIC_ECR_TAG override selects an image this constant does not
    # describe, so provenance is unknowable rather than violated.
    tag_override = (env.get(ENV_TAG) or "").strip()
    if tag_override and tag_override != SIM_IMAGE_VERSION:
        return [], (
            f"{ENV_TAG}={tag_override} overrides the pinned "
            f"{SIM_IMAGE_VERSION}; SIM_IMAGE_SOURCE_COMMIT does not describe it"
        )

    if shutil.which("git") is None:
        return [], "git is not available on PATH"

    root = repo_root if repo_root is not None else _repo_root()
    if not (root / ".git").exists():
        return [], f"no git metadata at {root}"

    try:
        proc = subprocess.run(
            ["git", "diff", "--name-only", commit, "--", *sim_image_source_paths(root)],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:  # pragma: no cover
        return [], f"git invocation failed: {type(exc).__name__}: {exc}"

    if proc.returncode != 0:
        # Most common cause: shallow clone / release archive where the recorded
        # commit is not in the object store.
        detail = (proc.stderr or "").strip().splitlines()
        return [], (
            f"git could not compare against {commit[:12]}"
            + (f" ({detail[0]})" if detail else "")
        )

    drifted = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    return drifted, None


def assert_published_image_fresh(
    image_name: str, env: Mapping[str, str], repo_root=None
) -> None:
    """Fail closed when ``published`` mode would deploy a stale image.

    Called from the synth path (``simulation_stack._resolve_sim_container_image``)
    rather than from ``resolve_sim_image_ref``, so the reference resolver stays a
    pure function of its inputs and remains trivially unit-testable.
    """
    if (env.get(ENV_ALLOW_STALE) or "").strip() == "1":
        print(
            f"⚠️  {ENV_ALLOW_STALE}=1 — skipping published-image provenance gate "
            f"for {image_name}. The deployed container may run source older than "
            "this checkout."
        )
        return

    drifted, reason = check_published_image_provenance(env, repo_root=repo_root)

    if reason is not None:
        print(
            f"⚠️  published-image provenance not verified for {image_name}: "
            f"{reason}. Proceeding — this is expected for a release archive."
        )
        return

    if not drifted:
        return

    shown = "\n".join(f"    - {p}" for p in drifted[:10])
    more = f"\n    … and {len(drifted) - 10} more" if len(drifted) > 10 else ""
    raise ValueError(
        f"\n{image_name}: published image is STALE relative to this checkout.\n"
        f"  Pinned tag:      {SIM_IMAGE_VERSION}\n"
        f"  Built from:      {SIM_IMAGE_SOURCE_COMMIT[:12]}\n"
        f"  Drifted paths ({len(drifted)}):\n{shown}{more}\n"
        "\n"
        "  Deploying now would run OLD simulation code in a container that\n"
        "  reports success. Choose one:\n"
        f"    1. Build from this checkout:  SIM_IMAGE_MODE={SIM_IMAGE_MODE_ASSET}\n"
        "    2. Republish the image:       bump SIM_IMAGE_VERSION +\n"
        "       SIM_IMAGE_SOURCE_COMMIT, then make publish-public-ecr VERSION=<new>\n"
        f"    3. Accept the risk knowingly: {ENV_ALLOW_STALE}=1\n"
    )
