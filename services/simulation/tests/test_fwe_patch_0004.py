"""Guard for FWE Patch 4 — close the ISO-TP socket on the UDS error paths.

Spec: .kiro/specs/2026-09-28-fwe-host-isotp-leak/ (D5).
Issue: issues/2026-08-04-can-rcvlist-orphaned-filter-leak/.

FWE v1.3.2 through v1.3.5 `ExampleUDSInterface::executeRequest()` returns false after a failed
sendPDU()/receivePDU() without calling disconnect(), and
`ISOTPOverCANSenderReceiver::connect()` returns without closing the socket when
setsockopt fails. `~ISOTPOverCANSenderReceiver()` is `= default`, so nothing else
closes the descriptor: every unanswered UDS request leaks one bound ISO-TP socket,
each pinning ~256 KB of unreclaimable kernel memory.

These tests assert the patch stays a minimal, reviewable diff and that
Dockerfile.fwe actually applies it and fails the build if it does not land.

The LIVE_TESTS case clones the FWE version Dockerfile.fwe pins (ARG FWE_VERSION), checks it is
the pinned commit (ARG FWE_COMMIT), and runs `git apply --check`, which is the only way to know
the diff still applies to the pinned upstream:

    LIVE_TESTS=1 python3 -m pytest services/simulation/tests/test_fwe_patch_0004.py -v
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
_SIM = _REPO / "services" / "simulation"
_PATCH = _SIM / "fwe_patches" / "0004-close-isotp-socket-on-uds-error-paths.patch"
_DOCKERFILE = _SIM / "Dockerfile.fwe"

_FWE_REPO = "https://github.com/aws/aws-iot-fleetwise-edge.git"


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
    def test_touches_exactly_the_two_expected_files(self, patch_text):
        files = sorted(set(re.findall(r"^\+\+\+ b/(.+)$", patch_text, re.M)))
        assert files == [
            "src/ExampleUDSInterface.cpp",
            "src/ISOTPOverCANSenderReceiver.cpp",
        ], files

    def test_adds_only_socket_closing_lines(self, patch_text):
        adds = [a for a in _hunk_adds(patch_text) if a]
        assert adds, "patch adds nothing"
        for line in adds:
            assert ("disconnect()" in line or "close( mSocket )" in line), (
                f"unexpected added line, patch must stay minimal: {line!r}")

    def test_removes_nothing(self, patch_text):
        assert _hunk_removals(patch_text) == [], (
            "this fix is purely additive; a removal means it is doing something else")

    def test_closes_both_uds_error_returns(self, patch_text):
        """sendPDU failure and receivePDU failure are separate early returns.

        Counts ADDED lines only. The success path's existing disconnect() appears
        as diff context, so counting every occurrence would pass with one of the
        two error paths still leaking.
        """
        uds = patch_text.split("+++ b/src/ExampleUDSInterface.cpp", 1)[-1]
        uds = uds.split("diff --git", 1)[0]
        added = [l for l in _hunk_adds(uds)
                 if "phyInfo.isotpSenderReceiver->disconnect();" in l]
        assert len(added) == 2, (
            "both the 'Unable to send PDU' and 'Failed to receive PDU' returns leak; "
            f"patch adds {len(added)} close(s)")

    def test_closes_the_setsockopt_failure_path(self, patch_text):
        iso = patch_text.split("+++ b/src/ISOTPOverCANSenderReceiver.cpp", 1)[-1]
        added = [l for l in _hunk_adds(iso) if "close( mSocket );" in l]
        assert len(added) == 1, f"expected one added close, got {len(added)}"
        assert "Failed to set ISO-TP socket option flags" in iso, (
            "the added close must sit on the setsockopt failure return")

    def test_does_not_touch_the_successful_paths(self, patch_text):
        """A close on the success path would break the request that follows it."""
        for ctx in ("Successfully initialized ECU", "connected to IF"):
            for line in patch_text.splitlines():
                if line.startswith("+") and ctx in line:
                    pytest.fail(f"patch adds a line near a success path: {line!r}")

    def test_no_destructor_change(self, patch_text):
        """OBDOverCANECU holds this class by value; a closing destructor risks a
        double close on an implicit copy. Deliberately out of scope here."""
        assert "~ISOTPOverCANSenderReceiver" not in "\n".join(_hunk_adds(patch_text))


# ─── the Dockerfile applies it and verifies it landed ─────────────────────────

def _run_line_index(text: str, needle: str) -> int:
    """Position of the first RUN/COPY instruction containing needle (continuation lines joined).

    Index-on-substring is not enough here: this Dockerfile's comments name
    `install-deps-native.sh`, `git apply` and `--with-uds-dtc-example` in prose,
    so a plain `.index()` can match documentation rather than a build step — and
    an ordering assertion built on that is satisfied by a comment. Whole instructions
    rather than physical lines, because a RUN can name its script on a continuation line
    (the install-deps RUN starts with the store-library pin check).
    """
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


def _patch_4_section(text: str) -> str:
    """Dockerfile text from patch 4's file name to the next patch (5) or the build step.

    Patch 5 (spec 2026-12-02-fwe-agent-feature-flags) sits between patch 4 and the build, with
    its own count check; that one is tested in test_fwe_dockerfile.py."""
    tail = text.split("0004-close-isotp-socket-on-uds-error-paths.patch", 1)[1]
    return tail.split("build-fwe-native.sh", 1)[0].split("0005-no-iot-jobs-on-demand-upload.patch", 1)[0]


class TestDockerfileWiring:
    def test_patch_is_applied_by_name(self, dockerfile_text):
        assert "0004-close-isotp-socket-on-uds-error-paths.patch" in dockerfile_text
        # Must be an actual build step. The comment block also says "git apply",
        # so a substring check alone passes with the RUN line deleted.
        _run_line_index(dockerfile_text, "git apply")

    def test_build_fails_when_the_patch_does_not_land(self, dockerfile_text):
        """Same fail-fast convention as Patch 3. A silently-unapplied patch ships a
        binary that still leaks while the build reports success."""
        pre_build = _patch_4_section(dockerfile_text)
        assert "exit 1" in pre_build, "no fail-fast check between apply and build"
        assert "grep" in pre_build

    def test_fail_fast_counts_occurrences_rather_than_mere_presence(self, dockerfile_text):
        """`grep -q disconnect` passes against unpatched source — disconnect() is
        already called on the success path. Both checks must count, and neither may
        be downgraded to a presence check."""
        pre_build = _patch_4_section(dockerfile_text)
        checks = [l for l in pre_build.splitlines() if l.lstrip().startswith("RUN ")
                  and "grep" in l]
        assert len(checks) == 2, (
            f"expected one count check per patched file, found {len(checks)}")
        for c in checks:
            assert "grep -c" in c, f"presence check instead of a count: {c.strip()}"
            assert "grep -q" not in c, f"presence check instead of a count: {c.strip()}"

    def test_applied_before_the_build_step(self, dockerfile_text):
        apply_at = _run_line_index(dockerfile_text, "git apply")
        build_at = _run_line_index(dockerfile_text, "build-fwe-native.sh")
        assert apply_at < build_at

    def test_applied_after_dependency_install_to_keep_that_layer_cached(self, dockerfile_text):
        deps_at = _run_line_index(dockerfile_text, "install-deps-native.sh")
        apply_at = _run_line_index(dockerfile_text, "git apply")
        assert deps_at < apply_at, (
            "patching before the dependency layer invalidates it on every patch edit")

    def test_patch_directory_is_copied_into_the_build_context(self, dockerfile_text):
        assert re.search(r"^COPY\s+fwe_patches/", dockerfile_text, re.M), (
            "the patch file must be COPYed in, or git apply cannot see it")


# ─── live: does it still apply to the pinned upstream? ────────────────────────

@pytest.mark.skipif(os.environ.get("LIVE_TESTS") != "1",
                    reason="clones aws-iot-fleetwise-edge; set LIVE_TESTS=1")
class TestAppliesToUpstream:
    @pytest.fixture(scope="class")
    def checkout(self, tmp_path_factory) -> Path:
        if shutil.which("git") is None:
            pytest.skip("git unavailable")
        dest = tmp_path_factory.mktemp("fwe") / "src"
        subprocess.run(["git", "clone", "--depth", "1", "--branch", _FWE_VERSION,
                        _FWE_REPO, str(dest)], check=True, capture_output=True)
        return dest

    def test_checkout_is_the_pinned_commit(self, checkout):
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=checkout, check=True,
                              capture_output=True, text=True).stdout.strip()
        assert head == _FWE_COMMIT, f"{_FWE_VERSION} is {head}, Dockerfile.fwe pins {_FWE_COMMIT}"

    def test_git_apply_check_passes(self, checkout):
        proc = subprocess.run(["git", "apply", "--check", "-v", str(_PATCH)],
                              cwd=checkout, capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr

    def test_the_leak_is_actually_present_upstream(self, checkout):
        """Positive control: without this, a passing --check could mean the bug is
        already fixed and the patch is a no-op."""
        uds = (checkout / "src" / "ExampleUDSInterface.cpp").read_text()
        block = uds.split("Unable to send PDU", 1)[1][:400]
        assert "disconnect()" not in block.split("return false;", 1)[0]
        iso = (checkout / "src" / "ISOTPOverCANSenderReceiver.cpp").read_text()
        block = iso.split("Failed to set ISO-TP socket option flags", 1)[1][:200]
        assert "close(" not in block.split("return false;", 1)[0]

    def test_applies_and_then_the_leak_is_gone(self, checkout):
        work = Path(tempfile.mkdtemp()) / "src"
        shutil.copytree(checkout, work, symlinks=True)
        subprocess.run(["git", "apply", str(_PATCH)], cwd=work, check=True,
                       capture_output=True)
        uds = (work / "src" / "ExampleUDSInterface.cpp").read_text()
        for marker in ("Unable to send PDU", "Failed to receive PDU for Physical Address"):
            block = uds.split(marker, 1)[1].split("return false;", 1)[0]
            assert "disconnect()" in block, f"no close on the {marker!r} return"
        iso = (work / "src" / "ISOTPOverCANSenderReceiver.cpp").read_text()
        block = iso.split("Failed to set ISO-TP socket option flags", 1)[1].split("return false;", 1)[0]
        assert "close( mSocket );" in block
        shutil.rmtree(work.parent, ignore_errors=True)
