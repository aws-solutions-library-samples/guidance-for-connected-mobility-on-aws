"""Guard for FWE Patch 6 — treat a WINDOW_FUNCTION node as non-static.

Spec: .kiro/specs/2026-12-02-fwe-campaign-expressiveness/ (T10.3).
Issue: issues/2026-12-05-fwe-window-condition-never-fires/.

FWE v1.3.5 file-static function buildExpressionNodeMapAndVector() sets
isStaticCondition = false only for SIGNAL nodes. A WINDOW_FUNCTION node carries its
signal ID directly in the node — it has no SIGNAL child — so a condition like
`last_window_avg(signal(66), 5000) > 20` keeps isStaticCondition = true.

CollectionInspectionEngine evaluates a static condition once per matrix handover,
after clear(). At that point the window has no data, so the result is false, and the
re-evaluation path at line 637 is guarded by `!isStaticCondition`: the condition
never fires again.

Fix: add WINDOW_FUNCTION to the same `if` branch that handles SIGNAL (3 lines, one
file: src/InspectionMatrixExtractor.cpp).

These tests assert the patch stays a minimal, reviewable diff and that
Dockerfile.fwe actually applies it and fails the build if it does not land.

The LIVE_TESTS case clones the FWE version Dockerfile.fwe pins (ARG FWE_VERSION),
checks it is the pinned commit (ARG FWE_COMMIT), and runs `git apply --check`:

    LIVE_TESTS=1 python3 -m pytest services/simulation/tests/test_fwe_patch_0006.py -v
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
_SIM = _REPO / "services" / "simulation"
_PATCH = _SIM / "fwe_patches" / "0006-window-function-condition-not-static.patch"
_DOCKERFILE = _SIM / "Dockerfile.fwe"
_FWE_REPO = "https://github.com/aws/aws-iot-fleetwise-edge.git"
_TARGET_FILE = "src/InspectionMatrixExtractor.cpp"

# Exact lines the patch must add and remove. These pin the fix's property:
# the two-line `if` with `||` (not `&&`; not `!=`), the new comment, the old `if`
# and the old comment. Mutants M1 (`||`→`&&`), M2 (token only in a comment) and
# M7 (`==`→`!=`) each fail at least one of these assertions.
_EXACT_ADDS = [
    "if ( ( expressionNode->nodeType == ExpressionNodeType::SIGNAL ) ||",
    "( expressionNode->nodeType == ExpressionNodeType::WINDOW_FUNCTION ) )",
    "// If at least one of the nodes is a signal value or a window function over a signal, condition is not static",
]
_EXACT_REMOVALS = [
    "if ( expressionNode->nodeType == ExpressionNodeType::SIGNAL )",
    "// If at least one of the nodes is a signal value, condition is not static",
]


def _dockerfile_arg(name: str) -> str:
    """The LIVE case must test the version the image builds, so read it from Dockerfile.fwe."""
    vals = re.findall(rf"^ARG {name}=(\S+)$", _DOCKERFILE.read_text(), re.M)
    assert len(vals) == 1, f"expected one ARG {name}= in Dockerfile.fwe, found {vals}"
    return vals[0]


_FWE_VERSION = _dockerfile_arg("FWE_VERSION")
_FWE_COMMIT = _dockerfile_arg("FWE_COMMIT")


@pytest.fixture(scope="module")
def patch_text() -> str:
    if not _PATCH.exists():
        pytest.fail(f"patch not found: {_PATCH.relative_to(_REPO)}")
    return _PATCH.read_text()


@pytest.fixture(scope="module")
def dockerfile_text() -> str:
    return _DOCKERFILE.read_text()


def _hunk_adds(text: str) -> list[str]:
    return [l[1:].strip() for l in text.splitlines()
            if l.startswith("+") and not l.startswith("+++")]


def _hunk_removals(text: str) -> list[str]:
    return [l[1:].strip() for l in text.splitlines()
            if l.startswith("-") and not l.startswith("---")]


# ─── the diff itself ──────────────────────────────────────────────────────────

class TestPatchShape:
    def test_touches_exactly_one_file(self, patch_text):
        files = sorted(set(re.findall(r"^\+\+\+ b/(.+)$", patch_text, re.M)))
        assert files == [_TARGET_FILE], files

    def test_added_lines_match_exactly(self, patch_text):
        """Pin the two-line `if` with `||` (not `&&`), the WINDOW_FUNCTION operand with `==`
        (not `!=`), and the new comment. Kills M1, M2, M7."""
        adds = _hunk_adds(patch_text)
        for expected in _EXACT_ADDS:
            assert expected in adds, f"expected added line not found: {expected!r}"

    def test_removed_lines_match_exactly(self, patch_text):
        """Pin the old single-clause `if` and the old comment that is replaced."""
        removals = _hunk_removals(patch_text)
        for expected in _EXACT_REMOVALS:
            assert expected in removals, f"expected removed line not found: {expected!r}"

    def test_adds_the_window_function_clause(self, patch_text):
        adds = _hunk_adds(patch_text)
        assert any("WINDOW_FUNCTION" in a for a in adds), (
            "patch must add the WINDOW_FUNCTION branch")

    def test_signal_check_preserved_in_adds(self, patch_text):
        """The SIGNAL branch must stay — the patch expands the condition, not replaces it."""
        adds = _hunk_adds(patch_text)
        assert any("ExpressionNodeType::SIGNAL" in a for a in adds), (
            "patch must keep ExpressionNodeType::SIGNAL in the new condition")

    def test_static_condition_flag_still_set_to_false(self, patch_text):
        """The assignment `isStaticCondition = false` is a context line (unchanged),
        not an added line, so we verify it was not removed."""
        removals = _hunk_removals(patch_text)
        assert not any("isStaticCondition = false" in r for r in removals), (
            "patch must not remove isStaticCondition = false")

    def test_no_behaviour_outside_the_condition_check(self, patch_text):
        """The patch must not reach outside the if-block it expands: no new includes,
        no new functions, no changes to alwaysEvaluateCondition."""
        adds = [a for a in _hunk_adds(patch_text) if a]
        for forbidden in ("#include", "alwaysEvaluateCondition", "CUSTOM_FUNCTION",
                          "IS_NULL_FUNCTION", "new ", "delete "):
            assert not any(forbidden in a for a in adds), (
                f"unexpected addition touching {forbidden!r}; patch must stay minimal")


# ─── the Dockerfile applies it and verifies it landed ─────────────────────────

def _run_line_index(text: str, needle: str) -> int:
    """Position of the first RUN/COPY instruction containing needle."""
    instr, cur = [], []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.endswith("\\"):
            cur.append(line[:-1].strip())
            continue
        cur.append(line)
        instr.append(" ".join(cur))
        cur = []
    for i, x in enumerate(instr):
        if (x.startswith("RUN ") or x.startswith("COPY ")) and needle in x:
            return i
    raise AssertionError(f"no RUN/COPY instruction contains {needle!r}")


def _patch_6_section(text: str) -> str:
    """Dockerfile text from patch 6's file name to the next patch's header or the build step, whichever is first.
    Stage 4 (spec 2026-12-02-fwe-edge-interfaces) applies its own patch 7 between patch 6 and the build, with its own
    count check; that check belongs to patch 7's section."""
    tail = text.split("0006-window-function-condition-not-static.patch", 1)[1]
    return tail.split("build-fwe-native.sh", 1)[0].split("\n# Patch 7:", 1)[0]


class TestDockerfileWiring:
    def test_patch_is_applied_by_name(self, dockerfile_text):
        assert "0006-window-function-condition-not-static.patch" in dockerfile_text
        # Must be a RUN git apply, not only the COPY. M4 drops the apply and passes
        # test_fwe_dockerfile.py::TestPatch6; this assertion catches it here too.
        _run_line_index(dockerfile_text, "/tmp/0006-window-function-condition-not-static.patch")

    def test_build_fails_when_the_patch_does_not_land(self, dockerfile_text):
        pre_build = _patch_6_section(dockerfile_text)
        assert "exit 1" in pre_build, "no fail-fast check between apply and build"
        assert "grep" in pre_build

    def test_fail_fast_counts_occurrences_rather_than_presence(self, dockerfile_text):
        """`grep -q` with a symbol that might appear elsewhere would pass unpatched.
        The check must count, not merely detect."""
        pre_build = _patch_6_section(dockerfile_text)
        checks = [l for l in pre_build.splitlines() if l.lstrip().startswith("RUN ")
                  and "grep" in l]
        assert len(checks) == 1, f"expected one count check, found {len(checks)}"
        assert "grep -c" in checks[0], f"presence check instead of a count: {checks[0].strip()}"
        assert "grep -q" not in checks[0], f"presence check instead of a count: {checks[0].strip()}"

    def test_count_check_expects_exactly_one_occurrence(self, dockerfile_text):
        pre_build = _patch_6_section(dockerfile_text)
        m = re.search(
            r'grep -c \'ExpressionNodeType::WINDOW_FUNCTION\' '
            r'src/InspectionMatrixExtractor\.cpp\)" = "(\d+)"', pre_build)
        assert m, "count check for WINDOW_FUNCTION not found"
        assert m.group(1) == "1", f"expected count 1, got {m.group(1)}"

    def test_applied_after_patch_5(self, dockerfile_text):
        p5_at = _run_line_index(dockerfile_text,
                                "0005-no-iot-jobs-on-demand-upload.patch")
        p6_at = _run_line_index(dockerfile_text,
                                "0006-window-function-condition-not-static.patch")
        assert p5_at < p6_at, "patch 6 must come after patch 5"

    def test_applied_before_the_build_step(self, dockerfile_text):
        p6_at = _run_line_index(dockerfile_text,
                                "0006-window-function-condition-not-static.patch")
        build_at = _run_line_index(dockerfile_text, "build-fwe-native.sh")
        assert p6_at < build_at

    def test_patch_directory_is_copied_into_the_build_context(self, dockerfile_text):
        assert re.search(r"^COPY\s+fwe_patches/0006-window-function-condition-not-static\.patch",
                         dockerfile_text, re.M), (
            "0006 patch file must be COPYed in specifically, or git apply cannot see it")


# ─── live: does it still apply to the pinned upstream? ────────────────────────

@pytest.mark.skipif(os.environ.get("LIVE_TESTS") != "1",
                    reason="clones aws-iot-fleetwise-edge; set LIVE_TESTS=1")
class TestLiveAppliesToUpstream:
    @pytest.fixture(scope="class")
    def checkout(self, tmp_path_factory) -> Path:
        if shutil.which("git") is None:
            pytest.skip("git unavailable")
        dest = tmp_path_factory.mktemp("fwe6") / "src"
        subprocess.run(["git", "clone", "--depth", "1", "--branch", _FWE_VERSION,
                        _FWE_REPO, str(dest)], check=True, capture_output=True)
        return dest

    def test_checkout_is_the_pinned_commit(self, checkout):
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=checkout, check=True,
                              capture_output=True, text=True).stdout.strip()
        assert head == _FWE_COMMIT, (
            f"{_FWE_VERSION} is {head}, Dockerfile.fwe pins {_FWE_COMMIT}")

    def test_git_apply_check_passes(self, checkout):
        proc = subprocess.run(["git", "apply", "--check", "-v", str(_PATCH)],
                              cwd=checkout, capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr

    def test_window_function_absent_upstream(self, checkout):
        """Positive control: the bug is actually present — without this, a passing
        --check might mean the fix already landed upstream and the patch is a no-op."""
        src = (checkout / _TARGET_FILE).read_text()
        assert "ExpressionNodeType::WINDOW_FUNCTION" not in src, (
            "WINDOW_FUNCTION already present in upstream InspectionMatrixExtractor.cpp; "
            "verify whether the bug is fixed upstream and the patch is still needed")

    def test_applies_and_then_window_function_present(self, checkout, tmp_path_factory):
        work = tmp_path_factory.mktemp("fwe6apply") / "src"
        shutil.copytree(checkout, work, symlinks=True)
        subprocess.run(["git", "apply", str(_PATCH)], cwd=work, check=True,
                       capture_output=True)
        src = (work / _TARGET_FILE).read_text()
        count = src.count("ExpressionNodeType::WINDOW_FUNCTION")
        assert count == 1, (
            f"expected 1 WINDOW_FUNCTION reference after patch, got {count}")
