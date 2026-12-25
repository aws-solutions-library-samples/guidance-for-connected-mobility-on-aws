#!/usr/bin/env bash
# Create tests/e2e/.venv when it is missing and install tests/e2e/requirements.txt into it.
#
# Run by the clean-deploy harness (run_clean_deploy_test.sh, phase provision_e2e_venv) after
# preflight_env, before any deploy; tests_e2e uses the venv. The install runs every time, so a venv
# made by hand before a requirement was added (PyYAML for S7) gets it too. Fails closed: a missing
# requirements file, an interpreter older than Python 3.12 (constraints.txt is the whole closure from 3.11, where pytest
# stops pulling extra packages, and from 3.12 a new venv is seeded with pip only: 3.11's also carries setuptools), a failed venv create or
# install, an installed set that differs from requirements.txt + constraints.txt, or a required module that
# won't import exits non-zero.
# Issue: issues/2026-12-16-clean-deploy-e2e-s5-s7-fail-on-fresh-stage/.
#
# Usage: provision_e2e_venv.sh <repo-root>     (E2E_PYTHON overrides the interpreter, default python3)
set -euo pipefail

repo_root="${1:?usage: provision_e2e_venv.sh <repo-root>}"
venv="${repo_root}/tests/e2e/.venv"
requirements="${repo_root}/tests/e2e/requirements.txt"
python="${E2E_PYTHON:-python3}"
version_check='import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)'

constraints="${repo_root}/tests/e2e/constraints.txt"
for f in "${requirements}" "${constraints}"; do
  if [ ! -f "${f}" ]; then
    echo "provision_e2e_venv: ${f} not found" >&2
    exit 1
  fi
done

if [ ! -x "${venv}/bin/python3" ]; then
  if ! "${python}" -c "${version_check}"; then
    echo "provision_e2e_venv: ${python} is older than Python 3.12; set E2E_PYTHON to a newer interpreter" >&2
    exit 1
  fi
  echo "provision_e2e_venv: creating ${venv} with ${python}"
  "${python}" -m venv "${venv}"
elif ! "${venv}/bin/python3" -c "${version_check}"; then
  echo "provision_e2e_venv: ${venv} runs a Python older than 3.12 (or can't run); remove it and re-run" >&2
  exit 1
fi

# One index (PyPI), no operator pip config (an extra or untrusted index there would otherwise be searched),
# wheels only (no build code runs at install). Transitive versions come from tests/e2e/constraints.txt.
PIP_CONFIG_FILE=/dev/null "${venv}/bin/python3" -m pip install --isolated --index-url https://pypi.org/simple \
  --only-binary :all: --no-input --disable-pip-version-check -q -r "${requirements}"
# The installed set must be exactly the pinned closure: a package no file pins (a new transitive) or a
# different version fails here instead of floating.
# Names compare normalised (PEP 503: case-insensitive, runs of "-", "_", "." equal).
normalise() { awk -F'==' '{ n = tolower($1); gsub(/[-_.]+/, "-", n); print n "==" $2 }' | sort; }
pins() { sed -e 's/#.*//' -e 's/[[:space:]]//g' "$@" | grep -v -e '^$' -e '^-' | normalise; }
expected="$(pins "${requirements}" "${constraints}")" \
  || { echo "provision_e2e_venv: could not read the pins in ${requirements} and ${constraints}" >&2; exit 1; }
installed="$("${venv}/bin/python3" -m pip list --format=freeze --exclude pip --disable-pip-version-check | normalise)" \
  || { echo "provision_e2e_venv: pip list failed in ${venv}" >&2; exit 1; }
if [ "${installed}" != "${expected}" ]; then
  echo "provision_e2e_venv: ${venv} differs from requirements.txt + constraints.txt (a hand-made venv: remove it and re-run):" >&2
  diff <(echo "${expected}") <(echo "${installed}") >&2 || true
  exit 1
fi
# One import per requirement (PyYAML imports as yaml); the offline test keeps this list in step with
# requirements.txt.
"${venv}/bin/python3" -c "import boto3, pytest, requests, yaml"
echo "provision_e2e_venv: ${venv} ready"
