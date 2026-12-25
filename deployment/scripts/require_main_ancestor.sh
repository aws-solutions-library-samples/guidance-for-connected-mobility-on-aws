#!/usr/bin/env bash
# Deploy main guard: refuse a staging deploy from a commit that does not contain the remote main.
#
#   bash deployment/scripts/require_main_ancestor.sh    # exit 0 = deploy may run, non-zero = refuse
#
# Called by the parse-time guard at the bottom of deployment/Makefile for guarded goals when
# DEPLOYMENT_STAGE=staging (and for staging-deploy always). See docs/DEPLOYMENT.md § "Deploy main guard"
# and issues/2026-12-11-deploy-main-guard/.
#
# Active only when the tracked marker <repo>/.kiro/deploy-main-guard exists (anything at that path; a
# non-file is refused). .kiro/ is in .publish-exclude,
# so a public-mirror checkout has no marker and this script exits 0 silently. The marker on disk decides
# first: with the marker present, a missing git, a git that can't resolve the checkout (a worktree whose
# parent repo moved, a .git-less copy), or a git top level that isn't this checkout (a .git-less copy
# nested in another repo) is refused, not read as inactive. GIT_DIR and the other repo-locating GIT_*
# variables are unset, so an inherited value (git hooks export GIT_DIR) can't point the check elsewhere.
#
# Rule: git fetch <remote> <branch> (timeout DEPLOY_MAIN_GUARD_FETCH_TIMEOUT seconds, default 20), then
# git merge-base --is-ancestor <remote>/<branch> HEAD. Fails closed when the fetch fails or the ref can't be
# resolved. Override: DEPLOY_ALLOW_NOT_MAIN=1 (exactly "1"); prints a warning and exits 0.
#
# All output goes to stderr and names only SHAs and counts.
set -u
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_COMMON_DIR GIT_OBJECT_DIRECTORY \
  GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_NAMESPACE

say() { printf '%s\n' "$*" >&2; }

script_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)
repo_root=$(cd "$script_dir/../.." && pwd -P)
marker="$repo_root/.kiro/deploy-main-guard"

# Anything at the marker path turns the guard on, as the Makefile's $(wildcard) does; a path that is
# not a regular file (a directory, a dangling symlink) is refused below rather than read as "off".
[ -e "$marker" ] || [ -L "$marker" ] || exit 0

override="${DEPLOY_ALLOW_NOT_MAIN-}"
ref="the marker's ref"

# refuse <reason...>: honour the override (exactly "1") or exit 1.
refuse() {
  if [ "$override" = "1" ]; then
    say ""
    say "!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!"
    say "!! DEPLOY MAIN GUARD OVERRIDDEN (DEPLOY_ALLOW_NOT_MAIN=1)"
    for line in "$@"; do say "!! $line"; done
    say "!! This deploy can roll back changes already live from $ref."
    say "!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!"
    say ""
    exit 0
  fi
  say "deploy main guard: REFUSED."
  for line in "$@"; do say "  $line"; done
  if [ -n "$override" ]; then
    say "  DEPLOY_ALLOW_NOT_MAIN is set but not to 1; only the exact value 1 overrides."
  fi
  say "  Merge or rebase onto $ref, or set DEPLOY_ALLOW_NOT_MAIN=1 to deploy anyway."
  exit 1
}

# The marker is on disk, so from here on git must resolve this checkout or the deploy is refused.
if ! command -v git >/dev/null 2>&1; then
  refuse "Marker .kiro/deploy-main-guard is present but git is not on PATH; main can't be checked."
fi
top=$(git -C "$repo_root" rev-parse --show-toplevel 2>/dev/null) || top=""
if [ -z "$top" ]; then
  refuse "Marker .kiro/deploy-main-guard is present but git can't resolve the checkout" \
         "(rev-parse failed: a worktree whose parent repo moved, a .git-less copy?); main can't be checked."
fi
if [ "$(cd "$top" 2>/dev/null && pwd -P)" != "$repo_root" ]; then
  refuse "Marker .kiro/deploy-main-guard is present but git's top level is another directory" \
         "(a .git-less copy inside another repo?); main can't be checked."
fi

# Marker: first line that is neither blank nor a comment, of the form <remote>/<branch>.
if [ ! -f "$marker" ] || [ ! -r "$marker" ]; then
  ref="<invalid marker>"
  refuse "Marker .kiro/deploy-main-guard exists but is not a readable regular file."
fi
ref=$(sed -e 's/#.*//' -e 's/[[:space:]]//g' "$marker" | sed -n '/./{p;q;}')
remote="${ref%%/*}"
branch="${ref#*/}"
if ! printf '%s' "$ref" | grep -Eq '^[A-Za-z0-9_][A-Za-z0-9._-]*/[A-Za-z0-9_][A-Za-z0-9._/-]*$' \
    || [ "${ref#*..}" != "$ref" ]; then
  ref="<invalid marker>"
  refuse "Marker .kiro/deploy-main-guard does not name a <remote>/<branch> ref."
fi

timeout_s="${DEPLOY_MAIN_GUARD_FETCH_TIMEOUT:-20}"
case "$timeout_s" in ''|*[!0-9]*) timeout_s=20 ;; esac

export GIT_TERMINAL_PROMPT=0 GCM_INTERACTIVE=never
export GIT_SSH_COMMAND="${GIT_SSH_COMMAND:-ssh -o BatchMode=yes -o ConnectTimeout=$timeout_s}"
# `set -m` gives the background fetch its own process group, led by $!, so the watchdog reaches the
# ssh transport and anything a caller's GIT_SSH_COMMAND wrapper forks, not just git's direct children.
set -m 2>/dev/null
git -c credential.interactive=never -C "$repo_root" fetch --quiet --no-tags "$remote" "+refs/heads/$branch:refs/remotes/$remote/$branch" </dev/null >/dev/null 2>&1 &
fetch_pid=$!
set +m
(
  trap 'kill "$sleep_pid" 2>/dev/null; exit 0' TERM
  sleep "$timeout_s" & sleep_pid=$!
  wait "$sleep_pid"
  # Only while the group still exists (a group ID is not reused while any member is alive). Stop the
  # group first (git would otherwise start a new transport when the first dies), TERM it, then let
  # it run so it sees the TERM.
  kill -0 -- -"$fetch_pid" 2>/dev/null || exit 0
  kill -STOP -- -"$fetch_pid" 2>/dev/null
  kill -TERM -- -"$fetch_pid" 2>/dev/null
  kill -CONT -- -"$fetch_pid" 2>/dev/null
) >/dev/null 2>&1 &
watchdog_pid=$!
wait "$fetch_pid" 2>/dev/null
fetch_rc=$?
kill "$watchdog_pid" 2>/dev/null
wait "$watchdog_pid" 2>/dev/null

head_sha=$(git -C "$repo_root" rev-parse --verify --quiet 'HEAD^{commit}') || head_sha=""
[ -n "$head_sha" ] || refuse "HEAD does not resolve to a commit."

if [ "$fetch_rc" -ne 0 ]; then
  refuse "git fetch $remote $branch failed or timed out after ${timeout_s}s (exit $fetch_rc)." \
         "HEAD ${head_sha:0:12}; $ref unknown, commits missing: unknown."
fi

main_sha=$(git -C "$repo_root" rev-parse --verify --quiet "refs/remotes/$remote/$branch^{commit}") || main_sha=""
[ -n "$main_sha" ] || refuse "$ref does not resolve after the fetch." "HEAD ${head_sha:0:12}."

git -C "$repo_root" merge-base --is-ancestor "$main_sha" "$head_sha"
rc=$?
if [ "$rc" -eq 0 ]; then
  say "deploy main guard: OK, HEAD ${head_sha:0:12} contains $ref ${main_sha:0:12}"
  exit 0
fi
if [ "$rc" -ne 1 ]; then
  refuse "git merge-base --is-ancestor failed (exit $rc)." "HEAD ${head_sha:0:12}, $ref ${main_sha:0:12}."
fi

missing=$(git -C "$repo_root" rev-list --count "$head_sha..$main_sha" 2>/dev/null) || missing="unknown"
refuse "HEAD ${head_sha:0:12} does not contain $ref ${main_sha:0:12}." \
       "HEAD lacks $missing commit(s) of $ref."
