"""Guard for FWE Patch 7: SOME/IP without Device Shadow.

Spec: .kiro/specs/2026-12-02-fwe-edge-interfaces/ (D8, findings S1-S2).

With FWE_FEATURE_SOMEIP, upstream IoTFleetWiseEngine::connect() constructs DeviceShadowOverSomeip
and subscribes to deviceShadowTopicPrefix + "#" whenever staticConfig has a deviceShadowOverSomeip
member. CMS keeps the edge off AWS IoT Device Shadow (PRD § Scope rule), so the patch deletes
exactly that block: the SOME/IP data source and command dispatcher stay.

The static tests pin the diff's shape: one file, one hunk, every deleted line belongs to the block,
every added line is a comment. The LIVE_TESTS case clones the pinned commit, applies patch 1's sed,
patch 4, patch 5 and 2a's patch 6 first (the Dockerfile's order), then patch 7, and counts:

    LIVE_TESTS=1 python3 -m pytest services/simulation/tests/test_fwe_patch_0007.py -v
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
_PATCH = _SIM / "fwe_patches" / "0007-no-device-shadow-over-someip.patch"
_PATCH4 = _SIM / "fwe_patches" / "0004-close-isotp-socket-on-uds-error-paths.patch"
_PATCH5 = _SIM / "fwe_patches" / "0005-no-iot-jobs-on-demand-upload.patch"
_PATCH6 = _SIM / "fwe_patches" / "0006-window-function-condition-not-static.patch"   # 2a's, applied before ours
_DOCKERFILE = _SIM / "Dockerfile.fwe"
_FWE_REPO = "https://github.com/aws/aws-iot-fleetwise-edge.git"
_ENGINE = "src/IoTFleetWiseEngine.cpp"


def _dockerfile_arg(name: str) -> str:
    vals = re.findall(rf"^ARG {name}=(\S+)$", _DOCKERFILE.read_text(), re.M)
    assert len(vals) == 1, f"expected one ARG {name}= in Dockerfile.fwe, found {vals}"
    return vals[0]


_FWE_VERSION = _dockerfile_arg("FWE_VERSION")
_FWE_COMMIT = _dockerfile_arg("FWE_COMMIT")

# Every line the patch may delete, as a regex over the stripped line.
_DELETABLE = [
    r"#ifdef FWE_FEATURE_SOMEIP",
    r"#endif",
    r"\{",
    r"\}",
    r"else",
    r'if \( !config\["staticConfig"\]\.isMember\( "deviceShadowOverSomeip" \) \)',
    r'FWE_LOG_TRACE\( "DeviceShadowOverSomeip is disabled as no deviceShadowOverSomeip member in staticConfig" \);',
    r"std::shared_ptr<IReceiver> receiverDeviceShadow =",
    r'mConnectivityModule->createReceiver\( mTopicConfig->deviceShadowPrefix \+ "#" \);',
    r"mDeviceShadowOverSomeip = std::make_shared<DeviceShadowOverSomeip>\( \*mMqttSender \);",
    r"// coverity\[autosar_cpp14_a18_9_1_violation\] std::bind is easier to maintain than extra lambda",
    r"receiverDeviceShadow->subscribeToDataReceived\( std::bind\(",
    r"&DeviceShadowOverSomeip::onDataReceived, mDeviceShadowOverSomeip\.get\(\), std::placeholders::_1 \) \);",
    r"mDeviceShadowOverSomeipInstanceName =",
    r'config\["staticConfig"\]\["deviceShadowOverSomeip"\]\["someipInstance"\]\.asStringOptional\(\)\.get_value_or\(',
    r'"commonapi\.DeviceShadowOverSomeipInterface" \);',
    r"if \( !CommonAPI::Runtime::get\(\)->registerService\(",
    r'"local",',
    r"mDeviceShadowOverSomeipInstanceName,",
    r"mDeviceShadowOverSomeip,",
    r'config\["staticConfig"\]\["deviceShadowOverSomeip"\]\["someipApplicationName"\]\.asStringRequired\(\) \) \)',
    r'FWE_LOG_ERROR\( "Failed to register DeviceShadowOverSomeip service" \);',
    r"return false;",
]


@pytest.fixture(scope="module")
def diff_lines() -> list[str]:
    text = _PATCH.read_text()
    assert "\ndiff --git " in text, "no diff in the patch file"
    return text.split("\ndiff --git ", 1)[1].splitlines()


def _deleted(diff_lines) -> list[str]:
    return [l[1:] for l in diff_lines if l.startswith("-") and not l.startswith("---")]


class TestPatchShape:
    def test_touches_only_the_engine(self, diff_lines):
        files = {l[6:] for l in diff_lines if l.startswith("+++ b/")}
        assert files == {_ENGINE}

    def test_one_hunk(self, diff_lines):
        assert len([l for l in diff_lines if l.startswith("@@ ")]) == 1

    def test_every_added_line_is_a_comment(self, diff_lines):
        added = [l[1:].strip() for l in diff_lines if l.startswith("+") and not l.startswith("+++")]
        assert added and all(a.startswith("//") for a in added), added

    def test_every_deleted_line_belongs_to_the_shadow_block(self, diff_lines):
        stray = [d.strip() for d in _deleted(diff_lines)
                 if not any(re.fullmatch(p, d.strip()) for p in _DELETABLE)]
        assert stray == []

    def test_deletes_the_proxy_and_the_shadow_receiver(self, diff_lines):
        deleted = "\n".join(_deleted(diff_lines))
        assert deleted.count("std::make_shared<DeviceShadowOverSomeip>(") == 1
        assert deleted.count('deviceShadowPrefix + "#"') == 1

    def test_keeps_someip_collection_and_commands(self, diff_lines):
        deleted = "\n".join(_deleted(diff_lines))
        for kept in ("SomeipDataSource", "SomeipCommandDispatcher", "SOMEIP_COLLECTION_INTERFACE_TYPE"):
            assert kept not in deleted, f"patch 7 must not delete {kept}"


@pytest.mark.skipif(os.environ.get("LIVE_TESTS") != "1",
                    reason="clones aws-iot-fleetwise-edge; set LIVE_TESTS=1")
class TestAppliesToUpstream:
    @pytest.fixture(scope="class")
    def patched(self, tmp_path_factory) -> Path:
        if shutil.which("git") is None:
            pytest.skip("git unavailable")
        dest = tmp_path_factory.mktemp("fwe6") / "src"
        subprocess.run(["git", "clone", "--depth", "1", "--branch", _FWE_VERSION, _FWE_REPO, str(dest)],
                       check=True, capture_output=True)
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=dest, check=True,
                              capture_output=True, text=True).stdout.strip()
        assert head == _FWE_COMMIT
        engine = dest / _ENGINE
        before = engine.read_text()
        assert before.count("make_shared<DeviceShadowOverSomeip>(") == 1, "positive control"
        assert before.count('deviceShadowPrefix + "#"') == 1, "positive control"
        lines, out, skip = before.splitlines(keepends=True), [], False
        for line in lines:  # patch 1, as the Dockerfile's sed does it
            if skip:
                skip = False
                continue
            if line.rstrip("\n").endswith(("receiverAcceptedCommandResponse =",
                                           "receiverRejectedCommandResponse =")):
                skip = True
                continue
            out.append(line)
        engine.write_text("".join(out))
        for p in (_PATCH4, _PATCH5, _PATCH6, _PATCH):
            proc = subprocess.run(["git", "apply", "-v", str(p)], cwd=dest, capture_output=True, text=True)
            assert proc.returncode == 0, f"{p.name}: {proc.stderr}"
        return dest

    def test_counts_match_the_dockerfile_check(self, patched):
        s = (patched / _ENGINE).read_text()
        assert s.count("make_shared<DeviceShadowOverSomeip>(") == 0
        assert s.count('deviceShadowPrefix + "#"') == 0
        assert s.count("make_unique<SomeipDataSource>(") == 1
        assert s.count("make_shared<SomeipCommandDispatcher>(") == 1

    def test_shutdown_path_still_null_checks_the_proxy(self, patched):
        s = (patched / _ENGINE).read_text()
        assert "if ( mDeviceShadowOverSomeip )" in s
