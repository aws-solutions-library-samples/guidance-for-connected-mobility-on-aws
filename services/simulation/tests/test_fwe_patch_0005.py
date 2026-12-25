"""Guard for FWE Patch 5: store and forward without IoT Jobs.

Spec: .kiro/specs/2026-12-02-fwe-agent-feature-flags/ (D3, findings F4-F6).

With FWE_FEATURE_STORE_AND_FORWARD and persistency on, upstream IoTFleetWiseEngine::connect()
creates eight receivers on IoT Jobs topics and constructs IoTJobsDataRequestHandler. CMS keeps the
edge off IoT Jobs (PRD § Scope rule), so the patch deletes exactly those two blocks and nothing
else: StreamManager and StreamForwarder stay, and uploads on the car's own upload conditions keep
working.

The static tests pin the diff's shape: one file, two hunks, every deleted line belongs to the two
blocks, every added line is a comment. The LIVE_TESTS case clones the pinned commit, applies
patch 1's sed and patch 4 first (the Dockerfile's order), then patch 5, and counts:

    LIVE_TESTS=1 python3 -m pytest services/simulation/tests/test_fwe_patch_0005.py -v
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
_PATCH = _SIM / "fwe_patches" / "0005-no-iot-jobs-on-demand-upload.patch"
_PATCH4 = _SIM / "fwe_patches" / "0004-close-isotp-socket-on-uds-error-paths.patch"
_DOCKERFILE = _SIM / "Dockerfile.fwe"
_FWE_REPO = "https://github.com/aws/aws-iot-fleetwise-edge.git"
_ENGINE = "src/IoTFleetWiseEngine.cpp"


def _dockerfile_arg(name: str) -> str:
    vals = re.findall(rf"^ARG {name}=(\S+)$", _DOCKERFILE.read_text(), re.M)
    assert len(vals) == 1, f"expected one ARG {name}= in Dockerfile.fwe, found {vals}"
    return vals[0]


_FWE_VERSION = _dockerfile_arg("FWE_VERSION")
_FWE_COMMIT = _dockerfile_arg("FWE_COMMIT")

# Every line the patch may delete, as a regex over the stripped line. Anything else deleted
# (for example the StreamForwarder construction) fails the shape test.
_DELETABLE = [
    r"#ifdef FWE_FEATURE_STORE_AND_FORWARD",
    r"#endif",
    r"if \( mStoreAndForwardEnabled \)",
    r"\{",
    r"\}",
    r"",
    r"// Receivers to receive Store and Forward Data Upload Requests",
    r"mReceiver[A-Za-z]+ =",
    r"mReceiverIotJob = mConnectivityModule->createReceiver\( mTopicConfig->jobNotificationTopic \);",
    r"mConnectivityModule->createReceiver\( mTopicConfig->[A-Za-z]*[Jj]ob[A-Za-z]* \);",
    r"/\*+Store and Forward IoT Jobs bootstrap (begin|end)\*+/",
    r"mIoTJobsDataRequestHandler =",
    r"std::make_unique<IoTJobsDataRequestHandler>\( \*mMqttSender,",
    r"\*mReceiver[A-Za-z]+,",
    r"\*mStreamManager,",
    r"\*mStreamForwarder,",
    r"clientId \);",
    r"mConnectivityModule->subscribeToConnectionEstablished\(",
    r"// coverity\[autosar_cpp14_a18_9_1_violation\] std::bind is easier to maintain than extra lambda",
    r"std::bind\( &IoTJobsDataRequestHandler::onConnectionEstablished, mIoTJobsDataRequestHandler\.get\(\) \) \);",
]


@pytest.fixture(scope="module")
def diff_lines() -> list[str]:
    text = _PATCH.read_text()
    assert "\ndiff --git " in text, "no diff in the patch file"
    return text.split("\ndiff --git ", 1)[1].splitlines()


class TestPatchShape:
    def test_touches_only_the_engine(self, diff_lines):
        files = {l[6:] for l in diff_lines if l.startswith("+++ b/")}
        assert files == {_ENGINE}

    def test_two_hunks(self, diff_lines):
        assert len([l for l in diff_lines if l.startswith("@@ ")]) == 2

    def test_every_added_line_is_a_comment(self, diff_lines):
        added = [l[1:].strip() for l in diff_lines if l.startswith("+") and not l.startswith("+++")]
        assert added and all(a.startswith("//") for a in added), added

    def test_every_deleted_line_belongs_to_the_jobs_blocks(self, diff_lines):
        deleted = [l[1:].strip() for l in diff_lines if l.startswith("-") and not l.startswith("---")]
        stray = [d for d in deleted if not any(re.fullmatch(p, d) for p in _DELETABLE)]
        assert stray == []

    def test_deletes_all_eight_receivers_and_the_handler(self, diff_lines):
        deleted = "\n".join(l[1:] for l in diff_lines if l.startswith("-") and not l.startswith("---"))
        assert len(re.findall(r"mTopicConfig->[a-zA-Z]*[Jj]ob", deleted)) == 8
        assert deleted.count("std::make_unique<IoTJobsDataRequestHandler>(") == 1
        assert deleted.count("subscribeToConnectionEstablished(") == 1

    def test_keeps_store_and_forward_itself(self, diff_lines):
        deleted = "\n".join(l[1:] for l in diff_lines if l.startswith("-") and not l.startswith("---"))
        for kept in ("Store::StreamManager>(", "Store::StreamForwarder>(", "mStreamForwarder->start()"):
            assert kept not in deleted, f"patch 5 must not delete {kept}"


@pytest.mark.skipif(os.environ.get("LIVE_TESTS") != "1",
                    reason="clones aws-iot-fleetwise-edge; set LIVE_TESTS=1")
class TestAppliesToUpstream:
    @pytest.fixture(scope="class")
    def patched(self, tmp_path_factory) -> Path:
        if shutil.which("git") is None:
            pytest.skip("git unavailable")
        dest = tmp_path_factory.mktemp("fwe5") / "src"
        subprocess.run(["git", "clone", "--depth", "1", "--branch", _FWE_VERSION, _FWE_REPO, str(dest)],
                       check=True, capture_output=True)
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=dest, check=True,
                              capture_output=True, text=True).stdout.strip()
        assert head == _FWE_COMMIT
        engine = dest / _ENGINE
        before = engine.read_text()
        assert len(re.findall(r"mTopicConfig->[a-zA-Z]*[Jj]ob", before)) == 8, "positive control"
        assert before.count("IoTJobsDataRequestHandler>(") == 1, "positive control"
        # Patch 1 as the Dockerfile does it (sed '/<anchor> =$/{N;d;}'), in Python so it runs
        # the same with GNU and BSD sed.
        lines, out, skip = before.splitlines(keepends=True), [], False
        for line in lines:
            if skip:
                skip = False
                continue
            if line.rstrip("\n").endswith(("receiverAcceptedCommandResponse =",
                                           "receiverRejectedCommandResponse =")):
                skip = True
                continue
            out.append(line)
        engine.write_text("".join(out))
        for p in (_PATCH4, _PATCH):
            proc = subprocess.run(["git", "apply", "-v", str(p)], cwd=dest, capture_output=True, text=True)
            assert proc.returncode == 0, f"{p.name}: {proc.stderr}"
        return dest

    def test_counts_match_the_dockerfile_check(self, patched):
        s = (patched / _ENGINE).read_text()
        assert len(re.findall(r"mTopicConfig->[a-zA-Z]*[Jj]ob", s)) == 0
        assert s.count("IoTJobsDataRequestHandler>(") == 0
        assert s.count("make_unique<Aws::IoTFleetWise::Store::StreamManager>(") == 1
        assert s.count("make_unique<Aws::IoTFleetWise::Store::StreamForwarder>(") == 1

    def test_nothing_else_references_the_jobs_receivers_or_handler(self, patched):
        """F6: if a later upstream used the receivers elsewhere, deleting their creation would
        leave a null dereference. Only the header's member declarations may remain."""
        s = (patched / _ENGINE).read_text()
        assert not re.search(r"mReceiver(IotJob|JobDocument|PendingJobs|UpdateIotJobStatus|CanceledIoTJobs)", s)
        assert "mIoTJobsDataRequestHandler" not in s
