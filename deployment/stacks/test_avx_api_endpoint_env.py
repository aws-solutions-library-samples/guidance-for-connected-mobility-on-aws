#!/usr/bin/env python3
"""Guard: `AVX_API_ENDPOINT` reaches the main_api Lambda, and only main_api calls AVX's writes.

AVX spec `2026-10-02-fi-action-queue-stage-a`, Group 5, decision R4: approve,
decline and rule writes go browser -> CMS main_api -> AVX, with the operator's own
token. The handler reads `AVX_API_ENDPOINT`; if CDK sets any other key, or the
Makefile stops feeding it, every write answers 503 `approvals_unavailable`, which
is indistinguishable from an intentionally unconfigured stage. Same exposure and
same shape of guard as `test_dms_api_endpoint_env.py`.

Two delivery paths exist for `avxApiEndpoint`, and both are pinned here, because the
repo-wide threading lint (`stacks/tests/test_cdk_context_key_threading.py`) accepts
either one and so cannot see the loss of one of them:
  1. `GUARD_CTX_FLAGS` reads `AVX_API_ENDPOINT` from `config/<stage>.env` and passes
     `-c avxApiEndpoint=` to every `cdk deploy`, including `make phase1`;
  2. `staging-deploy` sources `config/staging.env`, so the env fallback sees it.

Run:
    python3 -m pytest deployment/stacks/test_avx_api_endpoint_env.py -v
"""
from __future__ import annotations

import re
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_MODULE = _REPO_ROOT / "modules/cms_ui/source/handlers/main_api/fi_action_queue.py"
_UI_STACK = _REPO_ROOT / "deployment/stacks/ui_stack.py"
_MAKEFILE = _REPO_ROOT / "deployment/Makefile"
_STAGING_ENV = _REPO_ROOT / "deployment/config/staging.env"
_FRONTEND = _REPO_ROOT / "modules/cms_ui/source/frontend/src"


def test_module_reads_exactly_one_avx_endpoint_env_var() -> None:
    keys = set(re.findall(r"environ\.get\(\"(AVX_API_[A-Z_]+)\"", _MODULE.read_text()))
    assert keys == {"AVX_API_ENDPOINT"}, keys


def test_ui_stack_sets_it_from_context_or_environment_with_no_literal() -> None:
    src = _UI_STACK.read_text()
    idx = src.index("'AVX_API_ENDPOINT':")
    block = src[idx: idx + 300]
    assert "try_get_context('avxApiEndpoint')" in block
    assert "or os.environ.get('AVX_API_ENDPOINT', '')" in block
    assert ").strip()" in block
    assert "https://" not in block, "a per-stage URL is baked into a file that ships"


def test_guard_ctx_flags_feeds_the_key_from_the_stage_config() -> None:
    line = next(l for l in _MAKEFILE.read_text().splitlines() if l.startswith("GUARD_CTX_FLAGS :="))
    m = re.search(r"(\w+)=\$\$\(sed -n 's/\^AVX_API_ENDPOINT=//p' \"\$\$cfg\"\)", line)
    assert m, "GUARD_CTX_FLAGS no longer reads AVX_API_ENDPOINT from config/<stage>.env"
    var = m.group(1)
    assert f'flags="$$flags -c avxApiEndpoint=$${var}"' in line, \
        "GUARD_CTX_FLAGS reads AVX_API_ENDPOINT but no longer passes -c avxApiEndpoint"
    phase1 = re.search(r"^phase1:.*?(?=^\S)", _MAKEFILE.read_text(), re.S | re.M).group(0)
    assert "$(GUARD_CTX_FLAGS)" in phase1 and "cms-$(DEPLOYMENT_STAGE)-ui" in phase1


def test_staging_config_names_an_https_execute_api_url() -> None:
    m = re.search(r"^AVX_API_ENDPOINT=(.*)$", _STAGING_ENV.read_text(), re.M)
    assert m, "config/staging.env does not set AVX_API_ENDPOINT"
    assert re.fullmatch(r"https://[a-z0-9]+\.execute-api\.[a-z0-9-]+\.amazonaws\.com/[a-z0-9]+/?", m.group(1)), m.group(1)


def test_no_frontend_source_calls_avx_write_routes_directly() -> None:
    """R4: the browser never calls AVX's approve, decline or rules routes itself.

    Calling them from the browser would hand it AVX's raw Action and rule bodies,
    which carry `decided_by.id`, `created_by` and audit `note`, all of which
    contract § 7 keeps server-side.
    """
    offenders, scanned = [], 0
    for path in _FRONTEND.rglob("*.ts*"):
        if "__tests__" in path.parts or path.name.endswith((".test.ts", ".test.tsx")):
            continue
        scanned += 1
        for n, line in enumerate(path.read_text(errors="ignore").splitlines(), 1):
            s = line.strip()
            if s.startswith(("//", "*", "/*")):
                continue
            if "approval-rules/fleet" in line or re.search(r"[\"'`/]findings/[^\"'`]*/(approve|decline)", line):
                offenders.append(f"{path.relative_to(_REPO_ROOT)}:{n}")
    assert scanned > 100, f"only {scanned} sources scanned"
    assert not offenders, offenders
