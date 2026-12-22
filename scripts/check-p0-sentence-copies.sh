#!/usr/bin/env bash
# check-p0-sentence-copies.sh — verify CMS's p0FirstSentences.json is a byte copy
# of the AVX file at the pinned commit (spec S3), that AVX HEAD has not drifted,
# and that CMS _ALERT_TEMPLATE matches AVX DTC_TO_TEMPLATE EVT_ rows.
# Also checks that CMS's evt_codes.json is a byte copy of AVX
# agents/supervisor/evt_codes.json at its pinned commit and at AVX HEAD
# (critical events stage 2, T4.3).
#
# Usage:
#   scripts/check-p0-sentence-copies.sh [AVX_REPO] [AVX_REF]
#
# Defaults:
#   AVX_REPO  ~/guidance-for-connected-vehicle-experience-on-aws
#   AVX_REF   the commit stored in modules/connected_services_ui/src/data/p0FirstSentences.avx-commit
#             for p0_first_sentences.json, and the commit stored in
#             modules/flink/src/main/resources/critical-events/evt_codes.avx-commit for
#             evt_codes.json. An explicit AVX_REF is used for both.
#
# Env-var overrides (for testing):
#   CMS_SENTENCES_FILE   override CMS p0FirstSentences.json path
#   CMS_ROUTES_FILE      override CMS critical_events_routes.py path
#   CMS_EVT_CODES_FILE   override CMS evt_codes.json path
#
# Exit codes:
#   0  all checks pass
#   1  files differ or template mismatch
#   2  setup error (repo missing, ref not found, file missing, etc.)

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

COMMIT_FILE="${REPO_ROOT}/modules/connected_services_ui/src/data/p0FirstSentences.avx-commit"
CMS_FILE="${CMS_SENTENCES_FILE:-${REPO_ROOT}/modules/connected_services_ui/src/data/p0FirstSentences.json}"
CMS_ROUTES="${CMS_ROUTES_FILE:-${REPO_ROOT}/modules/cms_ui/source/handlers/main_api/critical_events_routes.py}"
EVT_COMMIT_FILE="${REPO_ROOT}/modules/flink/src/main/resources/critical-events/evt_codes.avx-commit"
CMS_EVT="${CMS_EVT_CODES_FILE:-${REPO_ROOT}/modules/flink/src/main/resources/critical-events/evt_codes.json}"

AVX_REPO="${1:-${HOME}/guidance-for-connected-vehicle-experience-on-aws}"

# Resolve AVX_REF: explicit arg wins; otherwise read from .avx-commit file.
if [[ -n "${2:-}" ]]; then
  AVX_REF="${2}"
  EVT_REF="${2}"
else
  if [[ ! -f "${COMMIT_FILE}" ]]; then
    echo "ERROR: no AVX_REF given and ${COMMIT_FILE} not found" >&2
    exit 2
  fi
  AVX_REF="$(< "${COMMIT_FILE}" tr -d '[:space:]')"
  if [[ ! -f "${EVT_COMMIT_FILE}" ]]; then
    echo "ERROR: no AVX_REF given and ${EVT_COMMIT_FILE} not found" >&2
    exit 2
  fi
  EVT_REF="$(< "${EVT_COMMIT_FILE}" tr -d '[:space:]')"
fi

echo "check-p0-sentence-copies: comparing against AVX ${AVX_REPO} @ pinned=${AVX_REF} (evt_codes pinned=${EVT_REF})"

# Setup check: AVX repo must exist and be a git repo (directory or worktree).
if [[ ! -e "${AVX_REPO}/.git" ]]; then
  echo "ERROR: AVX repo not found or not a git repository: ${AVX_REPO}" >&2
  exit 2
fi

# CMS files must exist.
if [[ ! -f "${CMS_FILE}" ]]; then
  echo "ERROR: CMS p0FirstSentences.json not found: ${CMS_FILE}" >&2
  exit 2
fi
if [[ ! -f "${CMS_ROUTES}" ]]; then
  echo "ERROR: CMS critical_events_routes.py not found: ${CMS_ROUTES}" >&2
  exit 2
fi
if [[ ! -f "${CMS_EVT}" ]]; then
  echo "ERROR: CMS evt_codes.json not found: ${CMS_EVT}" >&2
  exit 2
fi

# Get AVX HEAD.
AVX_HEAD="$(git -C "${AVX_REPO}" rev-parse HEAD 2>/dev/null)" || {
  echo "ERROR: could not resolve HEAD in ${AVX_REPO}" >&2
  exit 2
}

echo "check-p0-sentence-copies: HEAD=${AVX_HEAD}"

# Temp files.
TMP_PIN="$(mktemp)"
TMP_HEAD="$(mktemp)"
AVX_CATALOG_TMP="$(mktemp)"
EVT_PIN="$(mktemp)"
EVT_HEAD="$(mktemp)"
trap 'rm -f "${TMP_PIN}" "${TMP_HEAD}" "${AVX_CATALOG_TMP}" "${EVT_PIN}" "${EVT_HEAD}"' EXIT

# Extract AVX file at pinned ref.
if ! git -C "${AVX_REPO}" show "${AVX_REF}:agents/supervisor/p0_first_sentences.json" > "${TMP_PIN}" 2>/dev/null; then
  echo "ERROR: could not read agents/supervisor/p0_first_sentences.json at ${AVX_REF} in ${AVX_REPO}" >&2
  exit 2
fi

# Extract AVX file at HEAD.
if ! git -C "${AVX_REPO}" show "${AVX_HEAD}:agents/supervisor/p0_first_sentences.json" > "${TMP_HEAD}" 2>/dev/null; then
  echo "ERROR: could not read agents/supervisor/p0_first_sentences.json at HEAD (${AVX_HEAD}) in ${AVX_REPO}" >&2
  exit 2
fi

# Extract AVX DTC_TO_TEMPLATE catalog at HEAD.
if ! git -C "${AVX_REPO}" show "${AVX_HEAD}:agents/supervisor/dtc_response_catalog.py" > "${AVX_CATALOG_TMP}" 2>/dev/null; then
  echo "ERROR: could not read agents/supervisor/dtc_response_catalog.py at HEAD (${AVX_HEAD}) in ${AVX_REPO}" >&2
  exit 2
fi

# Extract AVX evt_codes.json at its pinned ref and at HEAD. Absence is a setup error, never a skip.
if ! git -C "${AVX_REPO}" show "${EVT_REF}:agents/supervisor/evt_codes.json" > "${EVT_PIN}" 2>/dev/null; then
  echo "ERROR: could not read agents/supervisor/evt_codes.json at ${EVT_REF} in ${AVX_REPO}" >&2
  exit 2
fi
if ! git -C "${AVX_REPO}" show "${AVX_HEAD}:agents/supervisor/evt_codes.json" > "${EVT_HEAD}" 2>/dev/null; then
  echo "ERROR: could not read agents/supervisor/evt_codes.json at HEAD (${AVX_HEAD}) in ${AVX_REPO}" >&2
  exit 2
fi

FAILED=0

# 1. Byte-level comparison against pinned ref.
if ! cmp -s "${CMS_FILE}" "${TMP_PIN}"; then
  echo "DIFFER: CMS p0FirstSentences.json does not match AVX @ ${AVX_REF} (pinned)" >&2
  echo "  CMS: ${CMS_FILE}" >&2
  echo "  AVX: ${AVX_REPO} @ ${AVX_REF}:agents/supervisor/p0_first_sentences.json" >&2
  FAILED=1
fi

# 2. Byte-level comparison against HEAD. A change on the AVX side after the pinned commit
#    is a mismatch — CMS must be updated and the pin bumped.
if ! cmp -s "${CMS_FILE}" "${TMP_HEAD}"; then
  echo "DIFFER: CMS p0FirstSentences.json does not match AVX HEAD @ ${AVX_HEAD} (pinned ref is ${AVX_REF})" >&2
  echo "  CMS: ${CMS_FILE}" >&2
  echo "  AVX HEAD: ${AVX_REPO} @ ${AVX_HEAD}:agents/supervisor/p0_first_sentences.json" >&2
  FAILED=1
fi

# 2b. evt_codes.json: byte copy of AVX at the pinned ref and at HEAD (T4.3). Drift on either side fails.
if ! cmp -s "${CMS_EVT}" "${EVT_PIN}"; then
  echo "DIFFER: CMS evt_codes.json does not match AVX @ ${EVT_REF} (pinned)" >&2
  echo "  CMS: ${CMS_EVT}" >&2
  echo "  AVX: ${AVX_REPO} @ ${EVT_REF}:agents/supervisor/evt_codes.json" >&2
  FAILED=1
fi
if ! cmp -s "${CMS_EVT}" "${EVT_HEAD}"; then
  echo "DIFFER: CMS evt_codes.json does not match AVX HEAD @ ${AVX_HEAD} (pinned ref is ${EVT_REF})" >&2
  echo "  CMS: ${CMS_EVT}" >&2
  echo "  AVX HEAD: ${AVX_REPO} @ ${AVX_HEAD}:agents/supervisor/evt_codes.json" >&2
  FAILED=1
fi
if [[ "${FAILED}" -eq 0 ]]; then
  echo "OK: evt_codes.json matches AVX (pinned ${EVT_REF}, HEAD ${AVX_HEAD})"
fi

# 3. Template IDs: compare CMS _ALERT_TEMPLATE with AVX DTC_TO_TEMPLATE EVT_ rows.
python3 - "${CMS_ROUTES}" "${AVX_CATALOG_TMP}" <<'PYEOF' || FAILED=1
import ast, sys

def _extract_assign_value(tree, varname):
    """Return the dict-node for `varname = {...}` or `varname: type = {...}`."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name) and t.id == varname:
                    return node.value
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name) and node.target.id == varname:
                return node.value
    return None

def extract_alert_template(path):
    with open(path) as f:
        tree = ast.parse(f.read())
    d = _extract_assign_value(tree, "_ALERT_TEMPLATE")
    if d is None:
        return {}
    return {k.value: v.value for k, v in zip(d.keys, d.values)
            if isinstance(k, ast.Constant) and isinstance(v, ast.Constant)}

def extract_evt_templates(path):
    with open(path) as f:
        tree = ast.parse(f.read())
    d = _extract_assign_value(tree, "DTC_TO_TEMPLATE")
    if d is None:
        return {}
    result = {}
    for k, v in zip(d.keys, d.values):
        if not (isinstance(k, ast.Constant) and str(k.value).startswith("EVT_")):
            continue
        if not isinstance(v, ast.Dict):
            continue
        for fk, fv in zip(v.keys, v.values):
            if isinstance(fk, ast.Constant) and fk.value == "template" and isinstance(fv, ast.Constant):
                result[k.value] = fv.value
    return result

cms = extract_alert_template(sys.argv[1])
avx = extract_evt_templates(sys.argv[2])

mismatches = []
for code in sorted(set(list(cms.keys()) + list(avx.keys()))):
    cms_tmpl = cms.get(code)
    avx_tmpl = avx.get(code)
    if cms_tmpl != avx_tmpl:
        mismatches.append(f"  {code}: CMS={cms_tmpl!r}  AVX={avx_tmpl!r}")

if mismatches:
    print("DIFFER: _ALERT_TEMPLATE / DTC_TO_TEMPLATE EVT_ template mismatch:")
    for m in mismatches:
        print(m)
    sys.exit(1)
else:
    print("OK: _ALERT_TEMPLATE matches DTC_TO_TEMPLATE EVT_ rows")
PYEOF

if [[ "${FAILED}" -eq 0 ]]; then
  echo "OK: all checks passed (pinned ${AVX_REF}, HEAD ${AVX_HEAD})"
  exit 0
else
  exit 1
fi
