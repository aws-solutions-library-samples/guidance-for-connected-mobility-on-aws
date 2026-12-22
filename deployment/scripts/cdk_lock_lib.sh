# shellcheck shell=bash
# Helpers for run_clean_deploy_test.sh's cdk_lock_acquire phase. Sourced; bash 3.2 compatible.
#
# A cdk process in ANOTHER checkout doesn't share this checkout's deployment/cdk.out, so it can't corrupt this
# run; only a cdk process whose working directory is inside this checkout counts (issue
# 2026-12-15-clean-deploy-cdk-lock-refuses-other-checkouts). A process whose working directory can't be read
# counts too (fail closed: that is the old, stricter behaviour).

CDK_LOCK_PATTERN='cdk[[:space:]]+(deploy|synth|destroy|diff|bootstrap|ls)'

# cdk_pid_cwd <pid>: print the process's working directory (physical path), or nothing if it can't be read.
cdk_pid_cwd() {
  lsof -a -d cwd -p "$1" -Fn 2>/dev/null | sed -n 's/^n//p' | head -1
}

# cdk_pids_in_checkout <checkout_root> [exclude_pid]: print "<pid> <cwd|?>" for each running cdk process whose
# working directory is <checkout_root> or below it (or can't be read). exclude_pid defaults to $$.
cdk_pids_in_checkout() {
  local root exclude pid cwd
  root="$(cd "$1" && pwd -P)" || return 2
  exclude="${2:-$$}"
  for pid in $(pgrep -f "${CDK_LOCK_PATTERN}" 2>/dev/null || true); do
    [ "${pid}" = "${exclude}" ] && continue
    cwd="$(cdk_pid_cwd "${pid}")"
    if [ -z "${cwd}" ]; then
      ps -p "${pid}" >/dev/null 2>&1 || continue   # exited since pgrep
      echo "${pid} ?"
      continue
    fi
    case "${cwd}/" in
      "${root}/"*) echo "${pid} ${cwd}" ;;
    esac
  done
}

# harness_lock_acquire <file> <body>: create <file> holding <body> atomically (noclobber). Returns 0 when this call
# created it; 1 when a live process (its pid= line, checked with ps so another user's PID counts) holds it or another
# run created it first. A lock whose PID is gone is removed first (stale recovery).
harness_lock_acquire() {
  local file="$1" body="$2" pid
  if [ -f "${file}" ]; then
    pid="$(awk -F= '/^pid=/ {print $2; exit}' "${file}" 2>/dev/null || true)"
    if [ -z "${pid}" ]; then
      # Another run's noclobber create opens the file before it writes: give it a moment (review c2 S2).
      sleep 1
      pid="$(awk -F= '/^pid=/ {print $2; exit}' "${file}" 2>/dev/null || true)"
    fi
    if [ -n "${pid}" ] && ps -p "${pid}" >/dev/null 2>&1; then
      return 1
    fi
    rm -f "${file}"
  fi
  ( set -o noclobber; printf '%s\n' "${body}" > "${file}" ) 2>/dev/null
}

# harness_stage_lock_path <region> <stage>: the machine-wide lock for one Region and stage, shared by every checkout.
# CMS_CLEAN_DEPLOY_LOCK_DIR overrides the directory (tests).
harness_stage_lock_path() {
  local dir="${CMS_CLEAN_DEPLOY_LOCK_DIR:-${HOME}/.cms/clean-deploy/locks}"
  mkdir -p "${dir}" 2>/dev/null && [ -w "${dir}" ] || return 1
  printf '%s/%s--%s.lock\n' "${dir}" "$1" "$2"
}
