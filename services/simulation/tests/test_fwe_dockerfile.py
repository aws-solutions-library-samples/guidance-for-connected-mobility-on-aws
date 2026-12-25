"""Guards for services/simulation/Dockerfile.fwe: the FWE version pin and the per-patch checks.

Spec: .kiro/specs/2026-12-01-fwe-agent-v1-3-5/ (D1, D2).

Patches 1-3 are `sed` edits. A `sed` whose pattern no longer matches exits 0 and ships an
unpatched binary, and a `grep -q` check can pass against unpatched source. So every patch has a
RUN step that COUNTS what it changed (`grep -c ... = "N"`) and exits 1 otherwise, placed after the
edit and before the dependency layer. The cloned tag must also still name the commit the patches
were checked against. Patch 4's own checks are in test_fwe_patch_0004.py.

Spec 2026-12-02-fwe-agent-feature-flags (D1-D4) adds: the exact build-flag sets, the store
library's tag-and-commit pin, patch 5's placement and counts (test_fwe_patch_0005.py covers the
patch itself), and the two settings the final stage carries.

Spec 2026-12-02-fwe-edge-interfaces (D5, D7, D8) adds: SOME/IP (build flag, dependency pins, the
generator-zip checksums inserted into install-deps-native.sh), patch 7's placement and counts
(test_fwe_patch_0007.py covers the patch), the launcher and SOME/IP files in the final stage, and
the minimum fetch interval.

    python3 -m pytest services/simulation/tests/test_fwe_dockerfile.py -v
"""
from __future__ import annotations

import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

_DOCKERFILE = Path(__file__).resolve().parents[1] / "Dockerfile.fwe"

_NINE_ECUS = ", ".join(f'"Vehicle.ECU{n}.DTC_INFO"' for n in range(1, 10))


def _instructions(text: str) -> list[str]:
    """Logical Dockerfile instructions with continuation lines joined; comments dropped."""
    out: list[str] = []
    cur: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.endswith("\\"):
            cur.append(line[:-1].strip())
            continue
        cur.append(line)
        out.append(" ".join(cur))
        cur = []
    if cur:
        out.append(" ".join(cur))
    return out


@pytest.fixture(scope="module")
def builder() -> list[str]:
    """Instructions of the builder stage only (up to the second FROM)."""
    ins = _instructions(_DOCKERFILE.read_text())
    froms = [i for i, x in enumerate(ins) if x.upper().startswith("FROM ")]
    assert len(froms) == 2, f"expected a builder and a final stage, got {len(froms)} FROM lines"
    return ins[froms[0]:froms[1]]


def _index(builder: list[str], *needles: str) -> int:
    hits = [i for i, x in enumerate(builder)
            if x.startswith("RUN ") and all(n in x for n in needles)]
    assert len(hits) == 1, f"expected one RUN containing {needles}, found {len(hits)}"
    return hits[0]


def _is_count_check(instr: str) -> bool:
    return (instr.startswith("RUN ") and "grep -c" in instr
            and re.search(r'=\s*"\d+"', instr) is not None and "exit 1" in instr)


def _arg(builder: list[str], name: str) -> str:
    vals = [x.split("=", 1)[1] for x in builder if x.startswith(f"ARG {name}=")]
    assert len(vals) == 1, f"expected one ARG {name}=..., found {len(vals)}"
    return vals[0]


# ─── D1: version pinned by tag and by commit ──────────────────────────────────

class TestVersionPin:
    def test_version_is_v1_3_5(self, builder):
        assert _arg(builder, "FWE_VERSION") == "v1.3.5"

    def test_commit_is_a_full_sha(self, builder):
        assert re.fullmatch(r"[0-9a-f]{40}", _arg(builder, "FWE_COMMIT"))

    def test_clone_uses_the_version_arg(self, builder):
        _index(builder, "git clone", "--branch ${FWE_VERSION}")

    def test_head_is_checked_against_the_commit_and_fails_the_build(self, builder):
        i = _index(builder, "git rev-parse HEAD", "${FWE_COMMIT}")
        assert "exit 1" in builder[i]
        assert re.search(r'test "\$\(git rev-parse HEAD\)" = "\$\{FWE_COMMIT\}"', builder[i])

    def test_commit_check_runs_after_clone_and_before_any_patch(self, builder):
        clone = _index(builder, "git clone")
        check = _index(builder, "git rev-parse HEAD")
        first_sed = min(i for i, x in enumerate(builder) if x.startswith("RUN sed -i"))
        assert clone < check < first_sed


# ─── D2: every sed patch is followed by a counting check ──────────────────────

_PATCHES = {
    # name: (needle unique to the patch's sed RUN, needle unique to its post-check RUN)
    "patch 1 (command-response receivers)": (
        "receiverAcceptedCommandResponse =$/{N;d;}", "commandResponseAcceptedTopic' src/IoTFleetWiseEngine.cpp)\" = \"0\""),
    "patch 2 (mSignalNames)": (
        "RemoteDiagnosticDataSource.h", "grep -c 'mSignalNames{ " + _NINE_ECUS),
    "patch 3 (mIsExtendedId)": (
        "s/optionsECU\\.mP2TimeoutMs", "optionsECU.mIsExtendedId = ( optionsECU.mSourceCANId > 0x7FFU );' src/ExampleUDSInterface.cpp)\" = \"1\""),
}


@pytest.mark.parametrize("patch", sorted(_PATCHES))
def test_patch_has_a_count_check_after_it_and_before_dependencies(builder, patch):
    sed_needle, check_needle = _PATCHES[patch]
    sed_at = _index(builder, "sed -i", sed_needle)
    check_at = _index(builder, check_needle)
    deps_at = _index(builder, "./tools/install-deps-native.sh")
    assert _is_count_check(builder[check_at]), f"{patch}: not a counting check: {builder[check_at][:160]}"
    assert sed_at < check_at < deps_at, f"{patch}: check must sit after its sed and before install-deps"


def test_patch_1_anchors_are_counted_before_the_sed(builder):
    """Patch 1 deletes a line pair; if upstream reflows the assignment the sed silently matches
    nothing. The pre-check pins exactly one of each anchor."""
    pre = _index(builder, "receiverAcceptedCommandResponse =$' src/IoTFleetWiseEngine.cpp)\" = \"1\"")
    sed_at = _index(builder, "sed -i", "receiverAcceptedCommandResponse =$/{N;d;}")
    assert _is_count_check(builder[pre]) and pre < sed_at
    for anchor in ("receiverRejectedCommandResponse =$",
                   "createReceiver( mTopicConfig->commandResponseAcceptedTopic );",
                   "createReceiver( mTopicConfig->commandResponseRejectedTopic );"):
        assert anchor in builder[pre], f"pre-check does not count {anchor!r}"


def test_patch_1_post_check_covers_both_receivers(builder):
    i = _index(builder, "commandResponseAcceptedTopic' src/IoTFleetWiseEngine.cpp)\" = \"0\"")
    assert "commandResponseRejectedTopic' src/IoTFleetWiseEngine.cpp)\" = \"0\"" in builder[i]


def test_patch_2_check_names_all_nine_ecus_and_one_list(builder):
    i = _index(builder, "grep -c 'mSignalNames{ " + _NINE_ECUS)
    assert '= "1"' in builder[i]
    assert "grep -c 'mSignalNames{' include/aws/iotfleetwise/RemoteDiagnosticDataSource.h)\" = \"1\"" in builder[i]


def test_patch_3_check_counts_the_symbol_too(builder):
    i = _index(builder, "grep -c 'optionsECU.mIsExtendedId = ( optionsECU.mSourceCANId > 0x7FFU );'")
    assert "grep -c 'mIsExtendedId' src/ExampleUDSInterface.cpp)\" = \"1\"" in builder[i]


# The one `grep -q` allowed: it checks build OUTPUT (the CMake cache and the linked binary), not source, so
# there is no unpatched state for it to pass against (prompt 481's MicroPython build check).
_BUILD_OUTPUT_CHECK = (
    "RUN grep -q -i -E '^FWE_FEATURE_MICROPYTHON:BOOL=(on|1|true)$' build/CMakeCache.txt "
    "&& grep -a -q 'MicroPython support is disabled' build/aws-iot-fleetwise-edge "
    "|| (echo 'ERROR: FWE was built without MicroPython support' && exit 1)")


def test_no_presence_checks_in_the_builder_stage(builder):
    """`grep -q` passes against unpatched source for patches 3 and 4; no check of source may use it."""
    offenders = [x[:120] for x in builder if x.startswith("RUN ") and "grep -q" in x and x != _BUILD_OUTPUT_CHECK]
    assert offenders == []


def test_the_build_output_check_follows_the_build(builder):
    assert _index(builder, "./tools/build-fwe-native.sh") + 1 == builder.index(_BUILD_OUTPUT_CHECK)


# ─── Every check, by structure: one `||`, nothing after `exit 1`, exact clauses ──
#
# Substring checks miss the mutants that matter: `&&` turned into `||` (a check that passes
# when one clause fails), `|| true` appended (a check that never fails), a count changed from
# "1" to "0". So each check instruction must FULLMATCH this shape, and its (pattern, file, N)
# clauses must equal the table below, in order.

_CLAUSE = r'test "\$\(grep -c \'(?P<pat>[^\']*)\' (?P<file>\S+)\)" = "(?P<n>\d+)"'
_CHECK_RE = re.compile(
    rf'RUN (?P<clauses>{_CLAUSE.replace("?P<pat>", "?:").replace("?P<file>", "?:").replace("?P<n>", "?:")}'
    rf'(?: && {_CLAUSE.replace("?P<pat>", "?:").replace("?P<file>", "?:").replace("?P<n>", "?:")})*)'
    r' \|\| \(echo (?:\'[^\']*\'|"[^"]*") && exit 1\)')
_COMMIT_RE = re.compile(
    r'RUN test "\$\(git rev-parse HEAD\)" = "\$\{FWE_COMMIT\}" \|\| \(echo "[^"]*" && exit 1\)')

_ENGINE = "src/IoTFleetWiseEngine.cpp"
_RDS = "include/aws/iotfleetwise/RemoteDiagnosticDataSource.h"
_UDS = "src/ExampleUDSInterface.cpp"
_ISOTP = "src/ISOTPOverCANSenderReceiver.cpp"
_DEPS = "tools/install-deps-native.sh"
_CORE_ZIP_SHA = "ffe593c94f98078edcddcfd322f2cda34c0433f978c912c8e5db803a4a118702"
_SOMEIP_ZIP_SHA = "587123eaf7d4b95fab83fd6667076a71195f04364e066d53124ba7ebec69f859"

# In Dockerfile order. Patch 4's two checks are here too (their own tests are in
# test_fwe_patch_0004.py, which only asserts "grep -c" and "exit 1" are present).
_EXPECTED_CHECKS = [
    [("receiverAcceptedCommandResponse =$", _ENGINE, 1),
     ("receiverRejectedCommandResponse =$", _ENGINE, 1),
     ("createReceiver( mTopicConfig->commandResponseAcceptedTopic );", _ENGINE, 1),
     ("createReceiver( mTopicConfig->commandResponseRejectedTopic );", _ENGINE, 1)],
    [("commandResponseAcceptedTopic", _ENGINE, 0),
     ("commandResponseRejectedTopic", _ENGINE, 0)],
    [("mSignalNames{ " + _NINE_ECUS + " };", _RDS, 1),
     ("mSignalNames{", _RDS, 1)],
    [("optionsECU.mIsExtendedId = ( optionsECU.mSourceCANId > 0x7FFU );", _UDS, 1),
     ("mIsExtendedId", _UDS, 1)],
    [('^export VERSION_DEVICE_STORELIBRARY_CPP="1.0.0"$', "tools/install-deps-versions.sh", 1)],
    [('^export VERSION_MICROPYTHON="v1.23.0"$', "tools/install-deps-versions.sh", 1)],
    [("^        wget -q https://github.com/COVESA/capicxx-core-tools/releases/download/${VERSION_COMMON_API_GENERATOR}/commonapi_core_generator.zip$", _DEPS, 1),
     ("^        wget -q https://github.com/COVESA/capicxx-someip-tools/releases/download/${VERSION_COMMON_API_GENERATOR}/commonapi_someip_generator.zip$", _DEPS, 1)],
    [('commonapi_core_generator.zip \\&\\& echo "' + _CORE_ZIP_SHA + '  commonapi_core_generator.zip" | sha256sum -c - || exit 1$', _DEPS, 1),
     ('commonapi_someip_generator.zip \\&\\& echo "' + _SOMEIP_ZIP_SHA + '  commonapi_someip_generator.zip" | sha256sum -c - || exit 1$', _DEPS, 1)],
    [("phyInfo.isotpSenderReceiver->disconnect();", _UDS, 3)],
    [("close( mSocket );", _ISOTP, 2)],
    [("mTopicConfig->[a-zA-Z]*[Jj]ob", _ENGINE, 0),
     ("IoTJobsDataRequestHandler>(", _ENGINE, 0),
     ("make_unique<Aws::IoTFleetWise::Store::StreamManager>(", _ENGINE, 1),
     ("make_unique<Aws::IoTFleetWise::Store::StreamForwarder>(", _ENGINE, 1)],
    [("ExpressionNodeType::WINDOW_FUNCTION", "src/InspectionMatrixExtractor.cpp", 1)],
    [("make_shared<DeviceShadowOverSomeip>(", _ENGINE, 0),
     ('deviceShadowPrefix + "#"', _ENGINE, 0),
     ("make_unique<SomeipDataSource>(", _ENGINE, 1),
     ("make_shared<SomeipCommandDispatcher>(", _ENGINE, 1)],
    [('target_include_directories(fwe SYSTEM PUBLIC "$<BUILD_INTERFACE:${MICROPYTHON_INCLUDE_DIRS}>")',
      "CMakeLists.txt", 1),
     ('"${MICROPYTHON_INCLUDE_DIRS}"', "CMakeLists.txt", 0),
     ('^    "$<BUILD_INTERFACE:${MICROPYTHON_INCLUDE_DIRS}>")$', "cmake/micropython.cmake", 1),
     ("^    ${MICROPYTHON_INCLUDE_DIRS})$", "cmake/micropython.cmake", 0),
     ("^    install(TARGETS micropython_embed$", "CMakeLists.txt", 1)],
]


def _check_instructions(builder: list[str]) -> list[str]:
    return [x for x in builder if x.startswith("RUN ") and ("grep -c" in x or "git rev-parse" in x)]


def test_commit_check_fullmatches(builder):
    commit = [x for x in _check_instructions(builder) if "git rev-parse" in x]
    assert len(commit) == 1
    assert _COMMIT_RE.fullmatch(commit[0]), f"commit check has the wrong shape: {commit[0]}"


def test_every_count_check_fullmatches_and_counts_exactly_the_expected_clauses(builder):
    checks = [x for x in _check_instructions(builder) if "git rev-parse" not in x]
    assert len(checks) == len(_EXPECTED_CHECKS), (
        f"expected {len(_EXPECTED_CHECKS)} count checks, found {len(checks)}")
    for instr, expected in zip(checks, _EXPECTED_CHECKS):
        m = _CHECK_RE.fullmatch(instr)
        assert m, f"count check has the wrong shape (one '||', exit 1 last): {instr[:200]}"
        clauses = [(c.group("pat"), c.group("file"), int(c.group("n")))
                   for c in re.finditer(_CLAUSE, m.group("clauses"))]
        assert clauses == expected, f"clauses differ:\n got {clauses}\n want {expected}"


# ─── Spec 2026-12-02-fwe-agent-feature-flags: build flags, store library, patch 5, config ──

# The scope rule (PRD § Scope rule): nothing may make the edge depend on IoT Jobs, Device
# Shadow, Greengrass or the credentials provider. So the feature set is pinned exactly: a new
# flag is a deliberate edit here, not a side effect.
_BUILD_FLAGS = {
    "--with-remote-commands-support",
    "--with-lks-support",
    "--with-uds-dtc-example",
    "--with-custom-function-examples",
    "--with-store-and-forward-support",
    "--with-someip-support",
    "--with-micropython-support",
}
_INSTALL_FLAGS = {"--with-store-and-forward-support", "--with-someip-support", "--with-micropython-support"}
_STORELIB_COMMIT = "71f1068eec3d782392d1642a617b35ac909d02de"

# The pin check and the install share one RUN (one cache layer), and ls-remote must return
# exactly the tag line: `git clone -b 1.0.0` would prefer a branch of that name.
_INSTALL_RE = re.compile(
    r'RUN \(test "\$\(git ls-remote https://github\.com/aws/device-storelibrary-cpp\.git \$\{STORELIB_VERSION\}\)" = '
    r'"\$\(printf \'%s\\trefs/tags/%s\' "\$\{STORELIB_COMMIT\}" "\$\{STORELIB_VERSION\}"\)" '
    r'\|\| \(echo "[^"]*" && exit 1\)\) && sh /tmp/check_someip_pins\.sh '
    r'&& \./tools/install-deps-native\.sh --with-store-and-forward-support --with-someip-support '
    r'--with-micropython-support')
_SNF_JSON = '{"forwardMaxTokens":10,"forwardTokenRefillsPerSecond":10}'
_SNF_CHECK_RE = re.compile(
    r"RUN test \"\$\(jq -c \.staticConfig\.storeAndForward /usr/share/aws-iot-fleetwise/static-config\.json\)\" = "
    + re.escape(f"'{_SNF_JSON}'")
    + r" \|\| \(echo '[^']*' && exit 1\)")


@pytest.fixture(scope="module")
def final() -> list[str]:
    """Instructions of the final stage (from the second FROM)."""
    ins = _instructions(_DOCKERFILE.read_text())
    froms = [i for i, x in enumerate(ins) if x.upper().startswith("FROM ")]
    return ins[froms[1]:]


def _flags(instr: str) -> set[str]:
    return set(re.findall(r"--with-[a-z0-9-]+", instr))


class TestBuildFlags:
    def test_build_flags_are_exactly_the_seven(self, builder):
        i = _index(builder, "./tools/build-fwe-native.sh")
        assert _flags(builder[i]) == _BUILD_FLAGS

    def test_install_deps_flags_are_exactly_store_and_forward_someip_and_micropython(self, builder):
        i = _index(builder, "./tools/install-deps-native.sh")
        assert _flags(builder[i]) == _INSTALL_FLAGS

    @pytest.mark.parametrize("flag", ["--with-greengrassv2-support", "--with-ros2-support",
                                      "--with-cpython-support",
                                      "--with-vision-system-data", "--with-iwave-gps-support"])
    def test_flags_the_scope_rule_excludes_appear_nowhere(self, builder, flag):
        assert not [x for x in builder if x.startswith("RUN ") and flag in x]


class TestStoreLibraryPin:
    def test_commit_arg_is_the_checked_commit(self, builder):
        assert _arg(builder, "STORELIB_COMMIT") == _STORELIB_COMMIT
        assert _arg(builder, "STORELIB_VERSION") == "1.0.0"

    def test_pin_check_and_install_are_one_run_of_exactly_this_shape(self, builder):
        hits = [x for x in builder if x.startswith("RUN ") and "git ls-remote" in x]
        assert len(hits) == 1
        assert hits[0] == builder[_index(builder, "./tools/install-deps-native.sh")]
        assert _INSTALL_RE.fullmatch(hits[0]), f"store-library check has the wrong shape: {hits[0]}"

    def test_versions_check_runs_before_install_deps(self, builder):
        versions = _index(builder, "VERSION_DEVICE_STORELIBRARY_CPP")
        deps = _index(builder, "./tools/install-deps-native.sh")
        assert versions < deps


class TestPatch5:
    def test_applied_with_git_apply_after_deps_and_patch_4(self, builder):
        deps = _index(builder, "./tools/install-deps-native.sh")
        p4 = _index(builder, "git apply", "0004-close-isotp-socket-on-uds-error-paths.patch")
        p5 = _index(builder, "git apply", "0005-no-iot-jobs-on-demand-upload.patch")
        assert deps < p4 < p5

    def test_count_check_sits_between_the_apply_and_the_build(self, builder):
        p5 = _index(builder, "git apply", "0005-no-iot-jobs-on-demand-upload.patch")
        check = _index(builder, "IoTJobsDataRequestHandler>(")
        build = _index(builder, "./tools/build-fwe-native.sh")
        assert _is_count_check(builder[check]) and p5 < check < build

    def test_patch_file_is_copied_in(self, builder):
        assert [x for x in builder
                if x == "COPY fwe_patches/0005-no-iot-jobs-on-demand-upload.patch /tmp/"]


class TestPatch6:
    def test_applied_with_git_apply_after_patch_5(self, builder):
        p5 = _index(builder, "git apply", "0005-no-iot-jobs-on-demand-upload.patch")
        p6 = _index(builder, "git apply", "0006-window-function-condition-not-static.patch")
        assert p5 < p6

    def test_count_check_sits_between_the_apply_and_the_build(self, builder):
        p6 = _index(builder, "git apply", "0006-window-function-condition-not-static.patch")
        check = _index(builder, "ExpressionNodeType::WINDOW_FUNCTION")
        build = _index(builder, "./tools/build-fwe-native.sh")
        assert _is_count_check(builder[check]) and p6 < check < build

    def test_patch_file_is_copied_in(self, builder):
        assert [x for x in builder
                if x == "COPY fwe_patches/0006-window-function-condition-not-static.patch /tmp/"]


class TestImageCarriedConfig:
    """Spec D4: the named-signal interface and the forwarding rate come from the image, so the
    new revision differs from the old one in the fwe-agent image only."""

    def test_named_signal_interface_env_is_true(self, final):
        envs = [x for x in final if x.startswith("ENV ") and "ENABLE_NAMED_SIGNAL_INTERFACE" in x]
        assert envs == ["ENV ENABLE_NAMED_SIGNAL_INTERFACE=true"]

    def test_store_and_forward_rate_is_written_and_checked_by_value(self, final):
        edit = [x for x in final if x.startswith("RUN jq ") and ".staticConfig.storeAndForward =" in x]
        assert len(edit) == 1
        assert '{"forwardMaxTokens": 10, "forwardTokenRefillsPerSecond": 10}' in edit[0]
        checks = [x for x in final if x.startswith("RUN test ") and "storeAndForward" in x]
        assert len(checks) == 1
        assert _SNF_CHECK_RE.fullmatch(checks[0]), f"storeAndForward check has the wrong shape: {checks[0]}"

    def test_config_edits_come_after_the_static_config_copy(self, final):
        copy = [i for i, x in enumerate(final) if x.startswith("COPY ") and "static-config.json" in x]
        edit = [i for i, x in enumerate(final) if ".staticConfig.storeAndForward =" in x]
        check = [i for i, x in enumerate(final) if x.startswith("RUN test ") and "storeAndForward" in x]
        assert len(copy) == 1 and copy[0] < edit[0] < check[0]


# ─── Spec 2026-12-02-fwe-edge-interfaces: SOME/IP, patch 7, launcher, fetch interval ──

_FETCH_CHECK_RE = re.compile(
    r"RUN test \"\$\(jq -c \.staticConfig\.internalParameters\.minFetchTriggerIntervalMs "
    r"/usr/share/aws-iot-fleetwise/static-config\.json\)\" = '5000' \|\| \(echo '[^']*' && exit 1\)")


class TestSomeipDependencies:
    def test_pins_script_is_copied_before_the_install(self, builder):
        copy = [i for i, x in enumerate(builder) if x == "COPY fwe_build/check_someip_pins.sh /tmp/"]
        assert len(copy) == 1 and copy[0] < _index(builder, "./tools/install-deps-native.sh")

    def test_pins_script_runs_in_the_install_run_before_install_deps(self, builder):
        install = builder[_index(builder, "./tools/install-deps-native.sh")]
        assert install.index("sh /tmp/check_someip_pins.sh") < install.index("./tools/install-deps-native.sh")

    def test_zip_checksums_are_inserted_and_counted_before_the_install(self, builder):
        pre = _index(builder, "capicxx-core-tools/releases/download/${VERSION_COMMON_API_GENERATOR}/commonapi_core_generator.zip$'")
        sed = _index(builder, "sed -i", "commonapi_core_generator")
        post = _index(builder, "sha256sum -c - || exit 1$'")
        install = _index(builder, "./tools/install-deps-native.sh")
        assert _is_count_check(builder[pre]) and _is_count_check(builder[post])
        assert pre < sed < post < install

    def test_sed_inserts_exactly_the_reviewed_checksums(self, builder):
        sed = builder[_index(builder, "sed -i", "commonapi_core_generator")]
        assert f'echo "{_CORE_ZIP_SHA}  commonapi_core_generator.zip" | sha256sum -c - || exit 1#' in sed
        assert f'echo "{_SOMEIP_ZIP_SHA}  commonapi_someip_generator.zip" | sha256sum -c - || exit 1#' in sed


class TestPatch7:
    def test_applied_with_git_apply_after_patch_6_and_before_the_build(self, builder):
        p5 = _index(builder, "git apply", "0005-no-iot-jobs-on-demand-upload.patch")
        p6 = _index(builder, "git apply", "0006-window-function-condition-not-static.patch")
        p7 = _index(builder, "git apply", "0007-no-device-shadow-over-someip.patch")
        check = _index(builder, "make_shared<DeviceShadowOverSomeip>(")
        build = _index(builder, "./tools/build-fwe-native.sh")
        assert p5 < p6 < p7 < check < build and _is_count_check(builder[check])

    def test_patch_file_is_copied_in(self, builder):
        assert [x for x in builder if x == "COPY fwe_patches/0007-no-device-shadow-over-someip.patch /tmp/"]


class TestPatch8:
    def test_applied_with_git_apply_after_patch_7_and_before_the_build(self, builder):
        p7 = _index(builder, "git apply", "0007-no-device-shadow-over-someip.patch")
        p8 = _index(builder, "git apply", "0008-install-library-with-micropython.patch")
        check = _index(builder, "install(TARGETS micropython_embed")
        build = _index(builder, "./tools/build-fwe-native.sh")
        assert p7 < p8 < check < build and _is_count_check(builder[check])

    def test_check_counts_every_site(self, builder):
        check = builder[_index(builder, "install(TARGETS micropython_embed")]
        assert check.count("grep -c") == 5
        assert check.count('= "1"') == 3 and check.count('= "0"') == 2

    def test_patch_file_is_copied_in(self, builder):
        assert [x for x in builder if x == "COPY fwe_patches/0008-install-library-with-micropython.patch /tmp/"]


class TestLauncherAndSomeipFiles:
    def test_agent_binary_moves_to_libexec_and_launcher_takes_its_name(self, final):
        assert ("COPY --from=builder /build/aws-iot-fleetwise-edge/build/aws-iot-fleetwise-edge "
                "/usr/libexec/aws-iot-fleetwise/") in final
        assert "COPY fwe_someip/cms-fwe-launcher.sh /usr/bin/aws-iot-fleetwise-edge" in final
        assert not [x for x in final if x.startswith("COPY ") and x.endswith("aws-iot-fleetwise-edge /usr/bin/")]

    def test_simulator_module_script_and_configs_are_copied(self, final):
        assert ("COPY --from=builder /build/aws-iot-fleetwise-edge/tools/someipigen/someipigen.so "
                "/usr/lib/cms-someip/") in final
        assert "COPY fwe_someip/cms_someip_sim.py /usr/lib/cms-someip/" in final
        assert "COPY fwe_someip/vsomeip.conf /usr/share/cms-someip/vsomeip.json" in final
        assert "COPY fwe_someip/commonapi.ini /usr/share/cms-someip/" in final

    def test_someip_env_is_exact(self, final):
        envs = [x for x in final if x.startswith("ENV ") and "ENABLE_SOMEIP_INTERFACE" in x]
        assert envs == ["ENV ENABLE_SOMEIP_INTERFACE=true VSOMEIP_CONFIGURATION=/usr/share/cms-someip/vsomeip.json "
                        "COMMONAPI_CONFIG=/usr/share/cms-someip/commonapi.ini PYTHONPATH=/usr/lib/cms-someip"]

    def test_python3_is_installed_for_the_simulator(self, final):
        apt = [x for x in final if x.startswith("RUN apt-get update")]
        assert len(apt) == 1 and re.search(r"apt-get install --no-install-recommends -y [^&]*\bpython3\b", apt[0])

    def test_final_image_checks_the_launcher_binary_and_module(self, final):
        hits = [x for x in final if x.startswith("RUN chmod 0755 /usr/bin/aws-iot-fleetwise-edge")]
        assert len(hits) == 1
        assert "test -x /usr/libexec/aws-iot-fleetwise/aws-iot-fleetwise-edge" in hits[0]
        assert "import someipigen" in hits[0] and hits[0].endswith("&& exit 1)")


class TestFetchInterval:
    def test_written_and_checked_by_value(self, final):
        edit = [x for x in final if x.startswith("RUN jq ") and "minFetchTriggerIntervalMs" in x]
        assert len(edit) == 1 and ".staticConfig.internalParameters.minFetchTriggerIntervalMs = 5000" in edit[0]
        checks = [x for x in final if x.startswith("RUN test ") and "minFetchTriggerIntervalMs" in x]
        assert len(checks) == 1 and _FETCH_CHECK_RE.fullmatch(checks[0]), checks


_SIM_ROOT = Path(__file__).resolve().parents[1]
_SCRIPT_PATH = Path(__file__).resolve().parents[3] / "deployment" / "scripts" / "stage_ecr_resources.sh"

_deploy_dir = str(Path(__file__).resolve().parents[3] / "deployment")
if _deploy_dir not in sys.path:
    sys.path.insert(0, _deploy_dir)
from stacks._sim_image_config import dockerfile_copy_sources  # noqa: E402


def _prune_staged_copy(tmp_path: Path) -> Path:
    """Copy services/simulation/ to tmp_path/staged and run the real prune_per_dockerignore
    from stage_ecr_resources.sh; return the pruned staged dir.

    The function is extracted via sed (not re-implemented), so the test always exercises the
    exact same matching logic as the production staging script.
    """
    staged = tmp_path / "staged"
    shutil.copytree(_SIM_ROOT, staged)

    # Extract the function body to a temp file so we can source it without process
    # substitution (which is unreliable in non-interactive bash subprocesses).
    func_sh = tmp_path / "_prune_func.sh"
    extract = subprocess.run(
        ["sed", "-n", "/^prune_per_dockerignore()/,/^}/p", str(_SCRIPT_PATH)],
        capture_output=True, text=True, timeout=30,
    )
    assert extract.returncode == 0 and "prune_per_dockerignore" in extract.stdout, (
        f"Failed to extract prune_per_dockerignore from {_SCRIPT_PATH}: {extract.stderr}"
    )
    func_sh.write_text(extract.stdout)

    result = subprocess.run(
        ["bash", "-c",
         f". {shlex.quote(str(func_sh))}; "
         f"SRC_DIR={shlex.quote(str(staged))} prune_per_dockerignore {shlex.quote(str(staged))}"],
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, f"prune_per_dockerignore failed:\n{result.stderr}"
    return staged


def _files_under(root: Path) -> set[Path]:
    """Relative paths of all regular files under root, excluding __pycache__ dirs and *.pyc."""
    out: set[Path] = set()
    for p in root.rglob("*"):
        if not p.is_file():
            continue
        rel = p.relative_to(root)
        if any(part == "__pycache__" for part in rel.parts):
            continue
        if rel.suffix == ".pyc":
            continue
        out.add(rel)
    return out


def _assert_sources_in_staged(dockerfile: Path, staged: Path) -> None:
    """Assert every COPY/ADD context source from dockerfile exists in the pruned staged tree.

    For directory sources also asserts that the pruned file set equals the source-tree file
    set minus __pycache__ directories and *.pyc files (any other missing files are unexpected
    prune collateral).
    """
    for src in dockerfile_copy_sources(dockerfile.read_text()):
        staged_src = staged / src
        assert staged_src.exists(), (
            f"{dockerfile.name}: COPY/ADD source '{src}' not found in staged context "
            f"after prune_per_dockerignore — pruned by .dockerignore"
        )
        if staged_src.is_dir():
            source_files = _files_under(_SIM_ROOT / src)
            staged_files = _files_under(staged_src)
            assert staged_files == source_files, (
                f"{dockerfile.name}: directory source '{src}' has unexpected prune collateral:\n"
                f"  missing from staged: {source_files - staged_files}\n"
                f"  extra in staged:     {staged_files - source_files}"
            )


class TestBuildContextPrune:
    """Regression: every COPY/ADD source from the build context must survive .dockerignore pruning.

    stage_ecr_resources.sh prune_per_dockerignore deletes files whose basename matches any
    non-negated, non-comment pattern in .dockerignore via find -name (at any depth in the
    staged tree).  Any source file pruned before the Docker build causes 'file not found'.

    The check copies services/simulation/ to a tmp_path, runs the real prune_per_dockerignore
    from the production script (never re-implements its matching), parses COPY/ADD sources
    with the production parser (stacks._sim_image_config.dockerfile_copy_sources), then
    asserts each source exists and each directory source's pruned file set equals its
    source-tree file set minus __pycache__ dirs and *.pyc.

    M1: file and COPY back to vsomeip.json  → *.json prune removes it → fwe test fails.
    M3: fwe_someip/ added to .dockerignore  → entire dir pruned → fwe test fails.
    M4: ADD fwe_someip/vsomeip.json …       → *.json prune removes it → fwe test fails.
    M5: JSON-form COPY of a pruned file     → parsed by production parser → fwe test fails.
    """

    def test_all_copy_sources_survive_staged_prune_fwe(self, tmp_path):
        staged = _prune_staged_copy(tmp_path)
        _assert_sources_in_staged(_SIM_ROOT / "Dockerfile.fwe", staged)

    @pytest.mark.xfail(strict=True, reason=(
        "issues/2026-12-08-staged-sim-context-prunes-nested-json: "
        "can/signal_fqn.json is pruned by *.json via find -name (matches at any depth); "
        "fix .dockerignore or the staging path, then remove this xfail"
    ))
    def test_all_copy_sources_survive_staged_prune_sim(self, tmp_path):
        staged = _prune_staged_copy(tmp_path)
        _assert_sources_in_staged(_SIM_ROOT / "Dockerfile", staged)
