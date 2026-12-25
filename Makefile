
# ── Shared submodule ─────────────────────────────────────────────────────────
# shared/ is the aws-vehicle-platform-shared submodule (spec 2026-12-17-platform-core-modules D3). A fresh clone or
# `git worktree add` leaves it empty; every synth refuses until it is initialised (deployment/shared_guard.py).
# `make init` once per clone or worktree; again after a pull that moves the pointer. In a published copy (no
# .gitmodules: publish flattened shared/ into plain files) it only runs the guard.
# A linked worktree with shared/ initialised can only be removed with `git worktree remove --force`, which also
# deletes untracked files: first check `git -C <worktree> status --porcelain --ignore-submodules=none` is empty.
.PHONY: init shared-check
init:
	@if [ -f .gitmodules ]; then git submodule sync -- shared && git submodule update --init -- shared; fi
	@python3 deployment/shared_guard.py

shared-check:
	@python3 deployment/shared_guard.py

# ── Publish safety ───────────────────────────────────────────────────────────
# Runs the SAME check as the GitLab job `verify-publish-archive-clean`: builds
# the archive a publish would produce, applies `.publish-exclude`, and scans
# what survives — then runs the publish-safety invariant tests.
#
# Run this before pushing anything that adds prose to a shipped directory.
#
# Added 2026-08-11 after that job failed on commit b89e7de4. The cause was a
# customer canary written into a docstring in `deployment/aspects/`, which is
# not `.publish-exclude`d — the same leak class that had been fixed hours
# earlier in the same file. The script already existed and takes ~4 seconds;
# what was missing was any reason to remember it exists. A check that only
# runs in CI is a check you learn about after pushing.
#
# Note that this reads COMMITTED content (`git archive HEAD`), so commit first
# — uncommitted edits are invisible to it, which is a property of what publish
# actually ships, not a limitation to work around.
#
# Step 3 runs the public mirror's Lint Python steps, which need an interpreter
# with the CI job's packages (MIRROR_CI_PYTHON). `make mirror-ci-venv` builds one
# at $(MIRROR_CI_VENV); verify-publish uses it when MIRROR_CI_PYTHON is unset.
MIRROR_CI_VENV ?= .mirror-ci-venv
MIRROR_CI_BASE_PYTHON ?= python3.13
# Trailing slashes stripped, so `rm -rf` on a symlinked venv path removes the link, not its target.
_MIRROR_CI_VENV_DIR = $(patsubst %/,%,$(MIRROR_CI_VENV))

.PHONY: verify-publish
verify-publish:
	@if [ -z "$${MIRROR_CI_PYTHON:-}" ] && [ -x "$(MIRROR_CI_VENV)/bin/python" ]; then \
	  export MIRROR_CI_PYTHON="$(abspath $(MIRROR_CI_VENV))/bin/python"; \
	  echo "MIRROR_CI_PYTHON=$$MIRROR_CI_PYTHON"; \
	fi; \
	bash scripts/lib/verify-publish-safety.sh

# ── Mirror CI venv ───────────────────────────────────────────────────────────
# The packages the GitLab job `verify-publish-archive-clean` installs (its
# before_script; scripts/tests/test_mirror_ci_venv_target.py keeps the two in
# step), in a venv on Python 3.13 like the job's image. Rebuilt from scratch on
# each run. Then: MIRROR_CI_PYTHON=<venv>/bin/python bash scripts/lib/verify-publish-safety.sh
# (or `make verify-publish`, which picks it up).
.PHONY: mirror-ci-venv
mirror-ci-venv:
	@command -v $(MIRROR_CI_BASE_PYTHON) >/dev/null 2>&1 || { echo "$(MIRROR_CI_BASE_PYTHON) not found; set MIRROR_CI_BASE_PYTHON" >&2; exit 1; }
	@case "$$(basename "$(_MIRROR_CI_VENV_DIR)")" in *mirror*venv*) ;; *) echo "MIRROR_CI_VENV must name a directory matching *mirror*venv* (it is deleted and rebuilt): $(_MIRROR_CI_VENV_DIR)" >&2; exit 1;; esac
	rm -rf "$(_MIRROR_CI_VENV_DIR)"
	$(MIRROR_CI_BASE_PYTHON) -m venv "$(_MIRROR_CI_VENV_DIR)"
	"$(_MIRROR_CI_VENV_DIR)/bin/pip" install --quiet --no-input pytest==9.0.2 pyyaml==6.0.3
	"$(_MIRROR_CI_VENV_DIR)/bin/pip" install --quiet --no-input -r services/simulation/requirements-test.txt
	@echo "MIRROR_CI_PYTHON=$(abspath $(MIRROR_CI_VENV))/bin/python"

# ── Git hooks ────────────────────────────────────────────────────────────────
# Points core.hooksPath at .githooks, which chains git-defender and then scans
# the STAGED files for publish-scanner findings (~1-2s vs ~87s for the whole
# tree). Repo-local: does not affect any other repository.
#
# .githooks/pre-commit runs git-defender FIRST and fails closed if it cannot —
# taking over core.hooksPath means owning that responsibility. Undo with:
#   git config --unset core.hooksPath
.PHONY: install-hooks
install-hooks:
	@chmod +x .githooks/* scripts/lib/scan-staged-publish.sh
	@git config core.hooksPath .githooks
	@echo "core.hooksPath -> .githooks (git-defender chained, staged publish scan enabled)"
	@echo "verify with: make verify-hooks"

.PHONY: verify-hooks
verify-hooks:
	@printf 'core.hooksPath      : %s\n' "$$(git config --get core.hooksPath || echo '<unset — repo-local hook NOT active>')"
	@printf 'pre-commit hook     : %s\n' "$$(test -x .githooks/pre-commit && echo 'present, executable' || echo 'MISSING or not executable')"
	@printf 'staged scan script  : %s\n' "$$(test -x scripts/lib/scan-staged-publish.sh && echo 'present, executable' || echo 'MISSING or not executable')"
	@printf 'git-defender binary : %s\n' "$$(test -x /usr/local/amazon/var/git-defender/hooks/pre-commit && echo 'present, will be chained' || echo 'MISSING — pre-commit fails closed (skipped only on a public clone)')"
	@printf 'scanner config      : %s\n' "$$(git cat-file -e HEAD:.publish-secrets-scan.yml 2>/dev/null || git ls-files --error-unmatch -- .publish-secrets-scan.yml >/dev/null 2>&1 || test -e .publish-secrets-scan.yml && echo 'present (maintainer clone: both checks enforced)' || echo 'absent (public clone: hook skips git-defender if missing, and the staged scan)')"

# ── iOS UAT monitor ──────────────────────────────────────────────────────────
# Tails the booted simulator log stream and auto-writes issue reports +
# tasks to issues/ and .kiro/specs/uat-bugs/tasks.md when errors are detected.
# Requires a booted iOS simulator. Stop with Ctrl-C.
.PHONY: ios-monitor
ios-monitor:
	python3 scripts/ios-monitor.py
