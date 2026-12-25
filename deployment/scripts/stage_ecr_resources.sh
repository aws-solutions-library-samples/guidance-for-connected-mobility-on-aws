#!/usr/bin/env bash
#
# stage_ecr_resources.sh — stage simulation container build contexts under
# deployment/ecr/<image-name>/ per the AWS Solutions Engineering public-ECR
# convention (dir name == public repo name). Consumed by `make publish-public-ecr`
# (and, if CMS later onboards to the full AWS Solutions pipeline, by the
# PublishPublicECR CodeBuild project, which discovers dirs under deployment/ecr/).
#
# deployment/ecr/ is a BUILD-TIME staging dir — gitignored, never committed.
#
# Both images derive from services/simulation/ (shared context):
#   - cms-sim-service  -> Dockerfile
#   - cms-fwe-agent    -> Dockerfile.fwe (staged as Dockerfile)
#
# Idempotent + non-interactive. Run from anywhere.
#
# Spec: .kiro/specs/2026-06-16-cms-sim-images-codebuild-ecr/spec.md
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEPLOYMENT_DIR="$(dirname "$SCRIPT_DIR")"
REPO_ROOT="$(dirname "$DEPLOYMENT_DIR")"

SRC_DIR="$REPO_ROOT/services/simulation"
SHARED_SRC_DIR="$REPO_ROOT/services/_shared"
VSS_RENAMES_SRC="$DEPLOYMENT_DIR/config/vss/renames-6.1.json"
ECR_DIR="$DEPLOYMENT_DIR/ecr"

SIM_SERVICE_NAME="cms-sim-service"
FWE_AGENT_NAME="cms-fwe-agent"

log()  { printf '\033[0;34m[stage-ecr]\033[0m %s\n' "$*"; }
ok()   { printf '\033[0;32m[stage-ecr]\033[0m %s\n' "$*"; }
err()  { printf '\033[0;31m[stage-ecr]\033[0m %s\n' "$*" >&2; }

# Overlay services/_shared/ into a staged sim-service context at _shared/. The
# Dockerfile at services/simulation/Dockerfile (since c3f4a49d, 2026-09-08) does
# `COPY _shared/ ./_shared/` so the sidecar can `import _shared.routine_catalog`
# for the F2.3 fail-closed safety_class check. The asset-mode synth path handles
# this in simulation_stack._stage_sim_service_context(); the published-mode path
# (this script) must too, or `make publish-public-ecr` fails at build with "no
# such file or directory: _shared/". Source-of-truth is services/_shared/ — do
# NOT copy modules into services/simulation/. Ignore patterns mirror the synth
# path (__pycache__, tests, *.pyc, .pytest_cache).
overlay_shared() {
  local dest="$1"
  [ -d "$SHARED_SRC_DIR" ] || {
    err "shared source dir not found: $SHARED_SRC_DIR"
    exit 1
  }
  rm -rf "$dest/_shared"
  mkdir -p "$dest/_shared"
  # cp -R with .dockerignore-style prune afterward; use rsync-free approach so
  # this script has no non-coreutils dependency.
  cp -R "$SHARED_SRC_DIR"/. "$dest/_shared"/
  find "$dest/_shared" -depth \( \
      -name __pycache__ -o -name tests -o -name '*.pyc' -o -name '.pytest_cache' \
    \) -exec rm -rf {} + 2>/dev/null || true
  # VSS 6.1 renames file (spec 2026-12-07-vss-6-1-signal-alignment D5/D8): one copy in source, copied at build
  # time next to _shared/vss_aliases.py, as simulation_stack._overlay_vss_renames() does for asset mode.
  [ -f "$VSS_RENAMES_SRC" ] || {
    err "VSS renames file not found: $VSS_RENAMES_SRC"
    exit 1
  }
  mkdir -p "$dest/_shared/vss"
  cp "$VSS_RENAMES_SRC" "$dest/_shared/vss/renames-6.1.json"
}

# Prune a staged dir so it holds what an asset-mode build sends to Docker
# (simulation_stack._stage_sim_service_context, then Docker's .dockerignore), so a
# published image and an asset image carry the same files.
#  1. The asset copy's own ignores, at any depth: __pycache__, tests, *.pyc,
#     .pytest_cache, .build. (Key material is pruned separately, at any depth,
#     by prune_key_material after the overlays.)
#  2. services/simulation/.dockerignore with Docker's semantics: a slash-free
#     pattern matches at the context root only (`*.json` = top-level JSON, not
#     scenarios/conversions-6.1.json or can/signal_fqn.json, which the simulator
#     reads). Until 2026-12-18 this matched by basename at every depth and dropped
#     both (issues/2026-12-18-published-sim-image-drops-nested-json/).
# Blank lines and comments (#...) are skipped. A pattern with a slash or `**`,
# and a negation (!...) that would re-include a root entry an earlier pattern
# excluded, are refused, so a new pattern can't be applied with the wrong
# semantics without someone noticing.
prune_per_dockerignore() {
  local dest="$1" di="$SRC_DIR/.dockerignore" pat pos entry
  local -a positives=()
  find "$dest" -depth \( -name __pycache__ -o -name tests -o -name '*.pyc' \
      -o -name .pytest_cache -o -name .build \) -exec rm -rf {} + 2>/dev/null || true
  [ -f "$di" ] || return 0
  while IFS= read -r pat || [ -n "$pat" ]; do
    pat="${pat%$'\r'}"                            # strip trailing CR (CRLF safety)
    case "$pat" in ''|\#*) continue ;; esac       # skip blank / comment
    pat="${pat%/}"                                # dir entries: strip trailing slash
    [ -n "$pat" ] || continue
    case "$pat" in
      */*|*\*\**)
        err ".dockerignore pattern '$pat' has a slash or '**'; this script applies only root-level patterns"
        exit 1 ;;
    esac
    case "$pat" in
      !*)
        # Docker re-includes a negated entry; this script doesn't, so refuse a
        # negation that would bring back a root entry an earlier pattern excluded.
        for entry in "$dest"/* "$dest"/.[!.]*; do
          [ -e "$entry" ] || continue
          entry="${entry##*/}"
          # shellcheck disable=SC2254
          case "$entry" in ${pat#!}) ;; *) continue ;; esac
          for pos in ${positives[@]+"${positives[@]}"}; do
            # shellcheck disable=SC2254
            case "$entry" in $pos)
              err ".dockerignore negation '$pat' re-includes '$entry' (excluded by '$pos'); not supported here"
              exit 1 ;;
            esac
          done
        done
        continue ;;
    esac
    positives+=("$pat")
  done < "$di"
  for pat in ${positives[@]+"${positives[@]}"}; do
    find "$dest" -mindepth 1 -maxdepth 1 -name "$pat" -exec rm -rf {} + 2>/dev/null || true
  done
}

# Key material and the FWE key directory at ANY depth, by case-insensitive name:
# stricter than an asset build on purpose, since this context becomes a public
# image and the publish scan has no private-key rule (security review c1 W1, c2
# W1). Runs on the whole staged dir AFTER every overlay (a key under
# services/_shared/ would otherwise ship through COPY _shared/), then checks that
# nothing matching is left, so a failed delete stops the publish.
prune_key_material() {
  local dest="$1" left
  find "$dest" -depth \( -iname '*.pem' -o -iname '*.key' -o -iname '*.crt' \
      -o -iname '*.p12' -o -iname '*.pfx' -o -iname 'id_rsa*' -o -iname 'id_ecdsa*' \
      -o -iname 'id_ed25519*' -o -name fwe_config \) -exec rm -rf {} + 2>/dev/null || true
  left="$(find "$dest" \( -iname '*.pem' -o -iname '*.key' -o -iname '*.crt' \
      -o -iname '*.p12' -o -iname '*.pfx' -o -iname 'id_rsa*' -o -iname 'id_ecdsa*' \
      -o -iname 'id_ed25519*' -o -name fwe_config \) -print)"
  if [ -n "$left" ]; then
    err "key material still in $dest after pruning:"
    printf '%s\n' "$left" >&2
    exit 1
  fi
}

if [ ! -d "$SRC_DIR" ]; then
  err "source context not found: $SRC_DIR"
  exit 1
fi
if [ ! -f "$SRC_DIR/Dockerfile" ]; then
  err "missing $SRC_DIR/Dockerfile"
  exit 1
fi
if [ ! -f "$SRC_DIR/Dockerfile.fwe" ]; then
  err "missing $SRC_DIR/Dockerfile.fwe"
  exit 1
fi

# Copy the shared build context into a target dir, excluding noise + the
# staging tree itself, then set the target's Dockerfile.
stage_one() {
  local name="$1" dockerfile="$2"
  local dest="$ECR_DIR/$name"
  log "staging $name (Dockerfile: $dockerfile)"
  rm -rf "$dest"
  mkdir -p "$dest"
  # -R copy of context; prune caches afterward. SRC_DIR is outside ECR_DIR so
  # there is no recursive-copy risk.
  cp -R "$SRC_DIR"/. "$dest"/
  # Honor services/simulation/.dockerignore: `cp -R` does NOT, so without this
  # the staged tree (which `make publish-public-ecr` scans) would contain local
  # dev venvs (can_env/, sim_env/), per-developer config (fwe_config/), key
  # material (*.pem/*.key/*.crt) and dev/seed scripts that the real `docker
  # build` context excludes and the published image never ships. Prune by
  # reading .dockerignore (root-level, as Docker does); key material and
  # fwe_config/ go at every depth in prune_key_material, after the overlays.
  prune_per_dockerignore "$dest"
  # Normalize the Dockerfile for this image: the dir must expose exactly one
  # canonical "Dockerfile".
  if [ "$dockerfile" != "Dockerfile" ]; then
    cp "$SRC_DIR/$dockerfile" "$dest/Dockerfile"
    rm -f "$dest/$dockerfile"
  fi
  ok "staged $dest"
}

log "repo root: $REPO_ROOT"
mkdir -p "$ECR_DIR"
stage_one "$SIM_SERVICE_NAME" "Dockerfile"
# sim-service Dockerfile does `COPY _shared/ ./_shared/`; overlay from services/_shared/.
overlay_shared "$ECR_DIR/$SIM_SERVICE_NAME"
ok "overlaid _shared/ into $ECR_DIR/$SIM_SERVICE_NAME"
prune_key_material "$ECR_DIR/$SIM_SERVICE_NAME"
stage_one "$FWE_AGENT_NAME" "Dockerfile.fwe"
prune_key_material "$ECR_DIR/$FWE_AGENT_NAME"
# fwe-agent Dockerfile clones aws-iot-fleetwise-edge; no _shared/ overlay needed.
ok "done — staged: $SIM_SERVICE_NAME, $FWE_AGENT_NAME under $ECR_DIR"
