"""Guard for FWE Patch 8: install the FWE library with MicroPython (CMake only).

Spec: .kiro/specs/2026-12-23-fwe-python-custom-functions/ (decisions "User sign-off: FWE patch 8").

With FWE_FEATURE_MICROPYTHON and FWE_BUILD_EXECUTABLE=Off, FWE v1.3.5's install(EXPORT AwsIotFweTargets)
fails: the fwe target links micropython_embed, which is in no export set, and both carry MicroPython
include paths inside the build tree. The patch wraps those paths in a quoted "$<BUILD_INTERFACE:...>" (one argument, so the three-path list isn't split) and installs
micropython_embed into the export set, in the library branch only. It changes no C or C++ source.

CMS builds the executable, which the patch leaves unchanged; Dockerfile.fwe applies it so its builder
stage stays the same as the Guidance for Software-Defined Vehicles agent image's, whose library build
needs it. The static tests pin the diff to exactly those three changes. The LIVE_TESTS case clones the
pinned commit, applies patches 4-8 in the Dockerfile's order, and checks the Dockerfile's counts:

    LIVE_TESTS=1 python3 -m pytest services/simulation/tests/test_fwe_patch_0008.py -v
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
_PATCHES = _SIM / "fwe_patches"
_PATCH = _PATCHES / "0008-install-library-with-micropython.patch"
_DOCKERFILE = _SIM / "Dockerfile.fwe"
_FWE_REPO = "https://github.com/aws/aws-iot-fleetwise-edge.git"

_WRAPPED_FWE = 'target_include_directories(fwe SYSTEM PUBLIC "$<BUILD_INTERFACE:${MICROPYTHON_INCLUDE_DIRS}>")'
_WRAPPED_EMBED = '    "$<BUILD_INTERFACE:${MICROPYTHON_INCLUDE_DIRS}>")'

# Every changed line, per file: (removed, added), stripped of the leading +/-.
_EXPECTED = {
    "CMakeLists.txt": (
        ['  target_include_directories(fwe SYSTEM PUBLIC "${MICROPYTHON_INCLUDE_DIRS}")'],
        ["  " + _WRAPPED_FWE,
         "  if(FWE_FEATURE_MICROPYTHON)",
         "    install(TARGETS micropython_embed",
         "      EXPORT AwsIotFweTargets",
         "      ARCHIVE DESTINATION ${CMAKE_INSTALL_LIBDIR}",
         "    )",
         "  endif()"],
    ),
    "cmake/micropython.cmake": (
        ["    ${MICROPYTHON_INCLUDE_DIRS})"],
        [_WRAPPED_EMBED],
    ),
}


def _dockerfile_arg(name: str) -> str:
    vals = re.findall(rf"^ARG {name}=(\S+)$", _DOCKERFILE.read_text(), re.M)
    assert len(vals) == 1, f"expected one ARG {name}= in Dockerfile.fwe, found {vals}"
    return vals[0]


def _per_file(text: str) -> dict[str, tuple[list[str], list[str]]]:
    out: dict[str, tuple[list[str], list[str]]] = {}
    cur = None
    for line in text.split("\n---\n", 1)[1].splitlines():
        if line.startswith("+++ b/"):
            cur = line[6:]
            out[cur] = ([], [])
        elif line.startswith(("--- ", "diff --git ", "index ", "@@ ")):
            continue
        elif cur and line.startswith("-"):
            out[cur][0].append(line[1:])
        elif cur and line.startswith("+"):
            out[cur][1].append(line[1:])
    return out


class TestPatchShape:
    def test_changes_exactly_the_three_reviewed_sites(self):
        assert _per_file(_PATCH.read_text()) == _EXPECTED

    def test_no_source_file_is_touched(self):
        files = re.findall(r"^\+\+\+ b/(\S+)$", _PATCH.read_text(), re.M)
        assert files and not [f for f in files if f.endswith((".c", ".cpp", ".h", ".hpp"))], files

    def test_install_is_inside_the_library_branch(self):
        # The hunk's context must be the library branch's install(TARGETS ... EXPORT AwsIotFweTargets).
        text = _PATCH.read_text()
        hunk = text[text.index("@@ -668"):]
        assert hunk.index("    EXPORT AwsIotFweTargets\n") < hunk.index("+  if(FWE_FEATURE_MICROPYTHON)")
        assert hunk.index("+  endif()") < hunk.index("   install(EXPORT AwsIotFweTargets")


@pytest.mark.skipif(os.environ.get("LIVE_TESTS") != "1",
                    reason="clones aws-iot-fleetwise-edge; set LIVE_TESTS=1")
class TestAppliesToUpstream:
    @pytest.fixture(scope="class")
    def patched(self, tmp_path_factory) -> Path:
        if shutil.which("git") is None:
            pytest.skip("git unavailable")
        dest = tmp_path_factory.mktemp("fwe8") / "src"
        subprocess.run(["git", "clone", "--depth", "1", "--branch", _dockerfile_arg("FWE_VERSION"), _FWE_REPO,
                        str(dest)], check=True, capture_output=True)
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=dest, check=True,
                              capture_output=True, text=True).stdout.strip()
        assert head == _dockerfile_arg("FWE_COMMIT")
        cm = (dest / "CMakeLists.txt").read_text()
        assert cm.count('"${MICROPYTHON_INCLUDE_DIRS}"') == 1, "positive control"
        assert cm.count("install(TARGETS micropython_embed") == 0, "positive control"
        for p in sorted(_PATCHES.glob("000[4-8]-*.patch")):
            proc = subprocess.run(["git", "apply", "-v", str(p)], cwd=dest, capture_output=True, text=True)
            assert proc.returncode == 0, f"{p.name}: {proc.stderr}"
        return dest

    def test_counts_match_the_dockerfile_check(self, patched):
        cm = (patched / "CMakeLists.txt").read_text()
        mp = (patched / "cmake" / "micropython.cmake").read_text().splitlines()
        assert cm.count(_WRAPPED_FWE) == 1
        assert cm.count('"${MICROPYTHON_INCLUDE_DIRS}"') == 0
        assert mp.count(_WRAPPED_EMBED) == 1
        assert mp.count("    ${MICROPYTHON_INCLUDE_DIRS})") == 0
        assert cm.splitlines().count("    install(TARGETS micropython_embed") == 1
