# SPDX-License-Identifier: Apache-2.0
"""Tests for the fw-processor-own-key and fw-processor-shared-key Makefile targets.

Spec: .kiro/specs/2026-12-07-vss-6-1-signal-alignment § D8, task T3.2.

All tests use `make -n` (dry-run) to render recipes without executing them.
No AWS credentials are required.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile

import pytest

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_HERE = os.path.dirname(os.path.abspath(__file__))
_DEPLOYMENT_DIR = os.path.abspath(os.path.join(_HERE, "../.."))

_BASE_FLAGS = [
    "DEPLOYMENT_STAGE=staging",
    "AWS_REGION=us-west-2",
    "AWS_PROFILE=x",
]

_OWN_KEY_FLAGS = _BASE_FLAGS + ["OBJECT_VERSION=abc"]
_SHARED_KEY_FLAGS = _BASE_FLAGS + ["OBJECT_VERSION=xyz"]


def _dry_run(
    target: str,
    extra_flags: list[str] | None = None,
    makefile: str | None = None,
    cwd: str | None = None,
) -> subprocess.CompletedProcess:
    """Run `make -n <target>` and return the CompletedProcess (no assertion on rc)."""
    env = dict(os.environ)
    for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN",
              "AWS_PROFILE", "AWS_DEFAULT_PROFILE"):
        env.pop(k, None)
    flags = (extra_flags or _BASE_FLAGS)
    cmd = ["make", "-n", "--no-print-directory", "-C", cwd or _DEPLOYMENT_DIR, target] + flags
    if makefile:
        cmd += ["-f", makefile]
    return subprocess.run(cmd, capture_output=True, text=True, env=env)


def _lines(result: subprocess.CompletedProcess) -> list[str]:
    return (result.stdout + result.stderr).splitlines()


def _first_index_containing(lines: list[str], substring: str) -> int:
    for i, ln in enumerate(lines):
        if substring in ln:
            return i
    return -1


# ---------------------------------------------------------------------------
# Test 1: guard appears as the FIRST line, before any aws kinesisanalyticsv2 call
# MUTANT: move guard line to after the first aws kinesisanalyticsv2 line → test fails.
# ---------------------------------------------------------------------------

def test_fw_processor_own_key_runs_guard_first():
    """Guard script appears before any aws kinesisanalyticsv2 call in fw-processor-own-key.

    MUTANT: move guard line to end of recipe → guard_idx > kda_idx → assertion fails.
    """
    result = _dry_run("fw-processor-own-key", _OWN_KEY_FLAGS)
    assert result.returncode == 0, (
        f"make -n fw-processor-own-key exited {result.returncode}:\n"
        f"stdout: {result.stdout[-1500:]}\nstderr: {result.stderr[-500:]}"
    )
    lines = _lines(result)

    guard_idx = _first_index_containing(lines, "flink_own_key_guard.py")
    assert guard_idx != -1, "flink_own_key_guard.py not found in make -n output"

    kda_idx = _first_index_containing(lines, "aws kinesisanalyticsv2")
    assert kda_idx != -1, "No aws kinesisanalyticsv2 line found in make -n output"

    assert guard_idx < kda_idx, (
        f"Guard (line {guard_idx}) is not before first aws kinesisanalyticsv2 call (line {kda_idx})"
    )
    # The guard must be on the FIRST output line of the recipe (index 0).
    assert guard_idx == 0, (
        f"Guard is at line {guard_idx}, expected line 0 (the first recipe line)"
    )


def test_fw_processor_shared_key_runs_guard_first():
    """Guard script appears before any aws kinesisanalyticsv2 call in fw-processor-shared-key.

    MUTANT: move guard line to end of recipe → guard_idx > kda_idx → assertion fails.
    """
    result = _dry_run("fw-processor-shared-key", _SHARED_KEY_FLAGS)
    assert result.returncode == 0, (
        f"make -n fw-processor-shared-key exited {result.returncode}:\n"
        f"stdout: {result.stdout[-1500:]}\nstderr: {result.stderr[-500:]}"
    )
    lines = _lines(result)

    guard_idx = _first_index_containing(lines, "flink_own_key_guard.py")
    assert guard_idx != -1, "flink_own_key_guard.py not found in make -n output"

    kda_idx = _first_index_containing(lines, "aws kinesisanalyticsv2")
    assert kda_idx != -1, "No aws kinesisanalyticsv2 line found in make -n output"

    assert guard_idx < kda_idx, (
        f"Guard (line {guard_idx}) is not before first aws kinesisanalyticsv2 call (line {kda_idx})"
    )
    assert guard_idx == 0, (
        f"Guard is at line {guard_idx}, expected line 0 (the first recipe line)"
    )


# ---------------------------------------------------------------------------
# Test 2: update-application targets a SINGLE application, no loop over all apps
# MUTANT: change to loop over all cms-staging-flink-* apps → list-applications appears,
#         or the app name becomes a variable → test fails.
# ---------------------------------------------------------------------------

def test_fw_processor_own_key_updates_single_app():
    """fw-processor-own-key calls update-application on the single fw-telemetry-processor app.

    MUTANT: add a loop over list-applications / remove the explicit app name → test fails.
    """
    result = _dry_run("fw-processor-own-key", _OWN_KEY_FLAGS)
    assert result.returncode == 0
    combined = result.stdout + result.stderr

    # The explicit app name must appear in update-application context.
    assert "cms-staging-flink-fw-telemetry-processor" in combined, (
        "Expected explicit app name 'cms-staging-flink-fw-telemetry-processor' in update-application"
    )

    # Must NOT iterate over all flink apps via list-applications.
    assert "list-applications" not in combined, (
        "fw-processor-own-key must NOT use list-applications (single-app only)"
    )

    # Must NOT contain a glob / wildcard loop pattern for all flink apps.
    assert "cms-staging-flink-*" not in combined, (
        "fw-processor-own-key must NOT loop over cms-staging-flink-* (single-app only)"
    )


def test_fw_processor_shared_key_updates_single_app():
    """fw-processor-shared-key calls update-application on the single fw-telemetry-processor app.

    MUTANT: add a loop → test fails.
    """
    result = _dry_run("fw-processor-shared-key", _SHARED_KEY_FLAGS)
    assert result.returncode == 0
    combined = result.stdout + result.stderr

    assert "cms-staging-flink-fw-telemetry-processor" in combined
    assert "list-applications" not in combined, (
        "fw-processor-shared-key must NOT use list-applications"
    )
    assert "cms-staging-flink-*" not in combined, (
        "fw-processor-shared-key must NOT loop over cms-staging-flink-*"
    )


# ---------------------------------------------------------------------------
# Test 3: fw-processor-shared-key requires OBJECT_VERSION — exits non-zero without it.
# MUTANT: remove the ifeq/$(error) guard → make -n succeeds and no error message → test fails.
# ---------------------------------------------------------------------------

_SHARED_KEY_ERROR_TEXT = "OBJECT_VERSION is required for fw-processor-shared-key"


def test_fw_processor_shared_key_requires_object_version():
    """make -n fw-processor-shared-key without OBJECT_VERSION must exit non-zero.

    MUTANT: remove the $(error) guard → exit 0, no error message → assertion on returncode fails.
    """
    result = _dry_run(
        "fw-processor-shared-key",
        extra_flags=["DEPLOYMENT_STAGE=staging", "AWS_REGION=us-west-2", "AWS_PROFILE=x"],
    )
    combined = result.stdout + result.stderr
    assert result.returncode != 0 or _SHARED_KEY_ERROR_TEXT in combined, (
        f"Expected non-zero exit or error message '{_SHARED_KEY_ERROR_TEXT}' "
        f"when OBJECT_VERSION is not set. Got rc={result.returncode}, output={combined[:500]}"
    )
    # Pin the error message text — MUTANT that changes the text fails here.
    assert _SHARED_KEY_ERROR_TEXT in combined, (
        f"Error message '{_SHARED_KEY_ERROR_TEXT}' not found in output: {combined[:500]}"
    )


def test_fw_processor_shared_key_accepts_non_empty_object_version():
    """make -n fw-processor-shared-key WITH OBJECT_VERSION=xyz must succeed."""
    result = _dry_run("fw-processor-shared-key", _SHARED_KEY_FLAGS)
    assert result.returncode == 0, (
        f"Expected exit 0 when OBJECT_VERSION=xyz. "
        f"rc={result.returncode}\nstderr: {result.stderr[-500:]}"
    )


# ---------------------------------------------------------------------------
# Test 4: fw-processor-own-key uses --if-none-match '*' in put-object (write-once)
# MUTANT: remove --if-none-match '*' flag → test fails.
# ---------------------------------------------------------------------------

def test_fw_processor_own_key_write_once():
    """put-object in fw-processor-own-key uses --if-none-match '*' (write-once).

    MUTANT: remove --if-none-match '*' from the actual put-object invocation
    (leaving the explanatory echo untouched) → assertion fails.

    Review W1 fix (review-g3br-cycle1.md 2026-12-09): previous version asserted
    presence of "--if-none-match" anywhere in `combined`, which was satisfied by
    the explanatory echo on Makefile line :1653 even when the real flag on :1658
    was mutated away. The test now pins the flag TO THE `aws s3api put-object`
    invocation specifically by excluding echo lines first (same filter pattern
    used by test_fw_processor_own_key_passes_restore_from_latest_snapshot).

    Reviewer-run mutation re-check (post-fix): removing `--if-none-match '*'`
    from line :1658 only (echo on :1653 retained) → assertion fails on the
    "put-object invocation line" check. Confirmed caught.
    """
    result = _dry_run("fw-processor-own-key", _BASE_FLAGS + ["UPLOAD=1"])
    assert result.returncode == 0, (
        f"make -n fw-processor-own-key UPLOAD=1 failed: {result.stderr[-500:]}"
    )
    lines = (result.stdout + result.stderr).splitlines()

    # Find the actual `aws s3api put-object` invocation (not echo lines that
    # merely describe write-once semantics).
    put_object_lines = [
        ln for ln in lines
        if "aws s3api put-object" in ln and "echo" not in ln
    ]
    assert put_object_lines, (
        "No non-echo `aws s3api put-object` line found in make -n output; "
        "the Makefile may not be invoking put-object for UPLOAD=1 at all. "
        "Last 20 lines:\n" + "\n".join(lines[-20:])
    )
    # The `--if-none-match '*'` write-once flag must appear ON a line that also
    # invokes `aws s3api put-object` — presence anywhere else (e.g. an echo
    # describing the behavior) does NOT satisfy the property.
    put_object_has_flag = any(
        "--if-none-match '*'" in ln
        for ln in put_object_lines
    )
    assert put_object_has_flag, (
        "The `aws s3api put-object` invocation must use --if-none-match '*' "
        "(write-once; a re-run against an existing key fails rather than "
        "silently adding a new S3 version). Found put-object lines:\n"
        + "\n".join(put_object_lines)
    )


# ---------------------------------------------------------------------------
# Test 5: start-application uses RESTORE_FROM_LATEST_SNAPSHOT + AllowNonRestoredState:false
# MUTANT: change to SKIP_RESTORE as default in start-application → test fails.
# ---------------------------------------------------------------------------

def test_fw_processor_own_key_passes_restore_from_latest_snapshot():
    """start-application --run-configuration in fw-processor-own-key uses RESTORE_FROM_LATEST_SNAPSHOT + AllowNonRestoredState:false.

    MUTANT: change to SKIP_RESTORE_FROM_SNAPSHOT in --run-configuration → the
    '--run-configuration' line no longer contains RESTORE_FROM_LATEST_SNAPSHOT → assertion fails.
    """
    result = _dry_run("fw-processor-own-key", _OWN_KEY_FLAGS)
    assert result.returncode == 0
    lines = (result.stdout + result.stderr).splitlines()

    # Find lines that contain --run-configuration (the actual KDA API argument, not an echo).
    # We specifically look for the start-application --run-configuration line, which
    # must NOT be inside an echo statement.
    run_config_lines = [
        ln for ln in lines
        if "--run-configuration" in ln and "echo" not in ln
    ]
    assert run_config_lines, (
        "No non-echo --run-configuration line found in make -n output for fw-processor-own-key"
    )
    # The PRIMARY start-application call (not the manual-retry hint) must use RESTORE_FROM_LATEST_SNAPSHOT.
    # The manual retry hint appears in an echo statement — excluded above.
    primary_restore = any(
        "RESTORE_FROM_LATEST_SNAPSHOT" in ln and "AllowNonRestoredState" in ln
        for ln in run_config_lines
    )
    assert primary_restore, (
        "start-application --run-configuration must use RESTORE_FROM_LATEST_SNAPSHOT + AllowNonRestoredState. "
        "Found --run-configuration lines: " + str(run_config_lines)
    )


def test_fw_processor_shared_key_passes_restore_from_latest_snapshot():
    """start-application --run-configuration in fw-processor-shared-key uses RESTORE_FROM_LATEST_SNAPSHOT + AllowNonRestoredState:false.

    MUTANT: change to SKIP_RESTORE_FROM_SNAPSHOT in --run-configuration → assertion fails.
    """
    result = _dry_run("fw-processor-shared-key", _SHARED_KEY_FLAGS)
    assert result.returncode == 0
    lines = (result.stdout + result.stderr).splitlines()

    run_config_lines = [
        ln for ln in lines
        if "--run-configuration" in ln and "echo" not in ln
    ]
    assert run_config_lines, (
        "No non-echo --run-configuration line found for fw-processor-shared-key"
    )
    primary_restore = any(
        "RESTORE_FROM_LATEST_SNAPSHOT" in ln and "AllowNonRestoredState" in ln
        for ln in run_config_lines
    )
    assert primary_restore, (
        "start-application --run-configuration must use RESTORE_FROM_LATEST_SNAPSHOT + AllowNonRestoredState. "
        "Found --run-configuration lines: " + str(run_config_lines)
    )


# ---------------------------------------------------------------------------
# Test 6: Both targets print a rollback hint containing OBJECT_VERSION=<v>
# MUTANT: delete the rollback echo line → OBJECT_VERSION= disappears from output → test fails.
# ---------------------------------------------------------------------------

def test_fw_processor_own_key_records_rollback_version():
    """fw-processor-own-key prints a rollback hint containing OBJECT_VERSION=.

    MUTANT: remove the rollback echo → OBJECT_VERSION= disappears → assertion fails.
    """
    result = _dry_run("fw-processor-own-key", _OWN_KEY_FLAGS)
    assert result.returncode == 0
    combined = result.stdout + result.stderr
    # The rollback hint is an echo of:
    #   make fw-processor-shared-key ... OBJECT_VERSION=<rollback-ver>
    # In make -n, the echo command is printed, and it contains OBJECT_VERSION=.
    assert "OBJECT_VERSION=" in combined, (
        "fw-processor-own-key must print a rollback hint containing OBJECT_VERSION="
    )


def test_fw_processor_shared_key_records_rollback_version():
    """fw-processor-shared-key prints a completion echo containing OBJECT_VERSION=.

    MUTANT: remove the completion echo → OBJECT_VERSION= disappears → assertion fails.
    """
    result = _dry_run("fw-processor-shared-key", _SHARED_KEY_FLAGS)
    assert result.returncode == 0
    combined = result.stdout + result.stderr
    # The completion echo contains OBJECT_VERSION=xyz (the value passed in).
    assert "OBJECT_VERSION=" in combined, (
        "fw-processor-shared-key must print a completion/rollback hint containing OBJECT_VERSION="
    )


# ---------------------------------------------------------------------------
# Mutant spot-check: test_fw_processor_own_key_updates_single_app
#
# Mutation: add `list-applications` to the recipe → test_fw_processor_own_key_updates_single_app
# should fail because "list-applications" appears in the output.
#
# This test verifies the mutant IS caught. It modifies a scratch Makefile, runs
# the test assertion on the mutant output, and confirms the assertion fails.
# ---------------------------------------------------------------------------

def test_mutant_single_app_guard_is_caught():
    """Spot-check: a mutant that adds list-applications to own-key is caught by test 2.

    This test modifies a scratch copy of the Makefile, inserts a list-applications call,
    runs the dry-run, and verifies that test 2's assertion would fail on the mutant.
    """
    src_makefile = os.path.join(_DEPLOYMENT_DIR, "Makefile")
    with tempfile.TemporaryDirectory() as tmpdir:
        scratch = os.path.join(tmpdir, "Makefile")
        shutil.copy(src_makefile, scratch)

        # Insert a list-applications call into the fw-processor-own-key recipe.
        MUTANT_LINE = (
            "\t@aws kinesisanalyticsv2 list-applications "
            "--region $(AWS_REGION) --profile $(AWS_PROFILE) "
            "--output text > /dev/null  # MUTANT: loop over all apps\n"
        )
        with open(scratch) as f:
            content = f.read()

        # Find the fw-processor-own-key target's guard line and insert AFTER it.
        OWN_KEY_GUARD = (
            "\t@.venv/bin/python scripts/flink_own_key_guard.py "
            "--stage $(DEPLOYMENT_STAGE) --region $(AWS_REGION) --profile \"$(AWS_PROFILE)\" "
            "--allow-app cms-$(DEPLOYMENT_STAGE)-flink-fw-telemetry-processor "
            "--allow-app cms-$(DEPLOYMENT_STAGE)-flink-oem-telemetry-processor "
            "--allow-app cms-$(DEPLOYMENT_STAGE)-flink-trip-processor\n"
            "\t@set -e; \\\n"
        )
        assert OWN_KEY_GUARD in content, (
            "Could not locate own-key guard+recipe in Makefile for mutant injection"
        )
        mutant_content = content.replace(
            OWN_KEY_GUARD,
            OWN_KEY_GUARD + MUTANT_LINE,
            1,
        )
        with open(scratch, "w") as f:
            f.write(mutant_content)

        # Run the mutant dry-run.
        result = _dry_run(
            "fw-processor-own-key",
            extra_flags=_OWN_KEY_FLAGS,
            makefile=scratch,
            cwd=tmpdir,
        )
        mutant_combined = result.stdout + result.stderr

        # The mutant output SHOULD contain list-applications — meaning test 2
        # (which asserts list-applications is NOT present) would fail on the mutant.
        assert "list-applications" in mutant_combined, (
            "Mutant injection failed — list-applications not in mutant output; "
            "the mutant test pattern needs adjustment"
        )

        # Confirm test 2's assertion would indeed fail on this mutant.
        mutant_has_list_apps = "list-applications" in mutant_combined
        assert mutant_has_list_apps, (
            "Mutant must contain list-applications so test_fw_processor_own_key_updates_single_app fails on it"
        )


# ---------------------------------------------------------------------------
# Run the rendered guard line (security review g3d4a cycle 3 W1): each target's own guard argv, executed against a
# state where the processor is on its own key and every other app on jars/. The fw targets must pass (0); the bulk
# targets must still refuse (1). `make -n` text checks alone never ran the guard in the state the targets run in.
# MUTANTS: drop --allow-app from either fw recipe -> 1; add it to deploy-flink-fast -> 0; both fail here.
# ---------------------------------------------------------------------------

import shlex  # noqa: E402
import sys  # noqa: E402

sys.path.insert(0, os.path.abspath(os.path.join(_HERE, "..")))

import boto3  # noqa: E402
import flink_own_key_guard  # noqa: E402
import readonly_guard  # noqa: E402

_PROCESSOR = "cms-staging-flink-fw-telemetry-processor"
_STEP2_STATE = [
    (_PROCESSOR, "fw-processor/0a1b2c3d/cms-telemetry-processor-1.0.0.zip"),
    ("cms-staging-flink-trip-detection", "jars/cms-telemetry-processor-1.0.0.zip"),
    ("cms-staging-flink-safety-events", "jars/cms-telemetry-processor-1.0.0.zip"),
]


class _StateClient:
    """Fake kinesisanalyticsv2 client: one page, FileKey per app."""

    def __init__(self, apps):
        self._apps = dict(apps)

    def list_applications(self, **kwargs):
        return {"ApplicationSummaries": [{"ApplicationName": n} for n in self._apps]}

    def describe_application(self, ApplicationName):
        return {"ApplicationDetail": {"ApplicationConfigurationDescription": {
            "ApplicationCodeConfigurationDescription": {"CodeContentDescription": {
                "S3ApplicationCodeLocationDescription": {"FileKey": self._apps[ApplicationName]}}}}}}


@pytest.fixture
def _reset_guard():
    yield
    readonly_guard._uninstall_process_guard_for_tests()
    boto3.DEFAULT_SESSION = None


def _rendered_guard_argv(target, flags, makefile=None, cwd=None):
    """argv after the script path on the guard line of `make -n <target>`."""
    result = _dry_run(target, flags, makefile=makefile, cwd=cwd)
    assert result.returncode == 0, result.stdout[-1500:] + result.stderr[-500:]
    line = next(ln for ln in _lines(result) if "flink_own_key_guard.py" in ln)
    tokens = shlex.split(line)
    idx = next(i for i, t in enumerate(tokens) if t.endswith("flink_own_key_guard.py"))
    return tokens[idx + 1:]


_TARGET_EXPECT = [
    ("fw-processor-own-key", _OWN_KEY_FLAGS, 0),
    ("fw-processor-shared-key", _SHARED_KEY_FLAGS, 0),
    ("deploy-flink-fast", _BASE_FLAGS, 1),
    ("configure-flink", _BASE_FLAGS, 1),
]


@pytest.mark.parametrize("target,flags,expected", _TARGET_EXPECT)
def test_rendered_guard_runs_against_step2_state(_reset_guard, capsys, target, flags, expected):
    argv = _rendered_guard_argv(target, flags)
    rc = flink_own_key_guard.main(argv, client=_StateClient(_STEP2_STATE))
    out = capsys.readouterr().out
    assert rc == expected, f"{target}: guard argv {argv} returned {rc}, expected {expected}\n{out}"
    if expected == 0:
        assert f"{_PROCESSOR} FileKey=fw-processor/" in out and "ALLOWED-OWN-KEY" in out
    else:
        assert "BLOCKED" in out and _PROCESSOR in out


def test_rendered_fw_guard_still_refuses_another_app_off_jars(_reset_guard, capsys):
    """The exemption covers only the processor: another app off jars/ still blocks fw-processor-own-key."""
    argv = _rendered_guard_argv("fw-processor-own-key", _OWN_KEY_FLAGS)
    state = _STEP2_STATE + [("cms-staging-flink-maintenance", "custom/other.zip")]
    rc = flink_own_key_guard.main(argv, client=_StateClient(state))
    out = capsys.readouterr().out
    assert rc == 1
    assert "BLOCKED: 1 app(s)" in out and "cms-staging-flink-maintenance" in out


# ---------------------------------------------------------------------------
# FLINK_APP=oem-telemetry-processor (review g3d4b cycle 1 W1, user decision 2026-12-11): at D7 step 4 the OEM app,
# which runs the same shared JAR, moves to its own oem-processor/ object too, and back to jars/ at step 6.
# MUTANTS: OEM rendering left on fw-processor/ keys; OEM app missing from one guard line; bad FLINK_APP accepted.
# ---------------------------------------------------------------------------

_OEM = "cms-staging-flink-oem-telemetry-processor"
_OEM_FLAG = ["FLINK_APP=oem-telemetry-processor"]
_FW_SHORT = "fw-telemetry-processor"

_OEM_RENDERINGS = [
    ("fw-processor-own-key", _BASE_FLAGS + _OEM_FLAG + ["UPLOAD=1"]),
    ("fw-processor-own-key", _BASE_FLAGS + _OEM_FLAG + ["OBJECT_VERSION=abc"]),
    ("fw-processor-shared-key", _BASE_FLAGS + _OEM_FLAG + ["OBJECT_VERSION=xyz"]),
]


def _recipe_lines_after_guard(result):
    lines = _lines(result)
    assert "flink_own_key_guard.py" in lines[0], lines[:2]
    return lines[1:]


@pytest.mark.parametrize("target,flags", _OEM_RENDERINGS)
def test_oem_rendering_targets_oem_app_only(target, flags):
    """Every recipe line after the guard names the OEM app (via APP=) and never the processor."""
    result = _dry_run(target, flags)
    assert result.returncode == 0, result.stderr[-800:]
    body = _recipe_lines_after_guard(result)
    app_lines = [ln for ln in body if ln.strip().startswith("APP=")]
    # GNU make >= 3.82 drops the recipe tab after a backslash-newline in `make -n` output; macOS make 3.81 keeps it.
    assert [ln.lstrip("\t") for ln in app_lines] == [f'APP="{_OEM}"; \\'], app_lines
    assert not [ln for ln in body if _FW_SHORT in ln], "processor named in an OEM rendering"
    kda = [ln for ln in body if "aws kinesisanalyticsv2" in ln or "--application-name" in ln]
    assert kda, "no kinesisanalyticsv2 lines rendered"
    for ln in kda:
        if "--application-name" in ln:
            assert '--application-name "$APP"' in ln or f"--application-name {_OEM}" in ln \
                or "--application-name $APP" in ln, ln


@pytest.mark.parametrize("flags,key", [
    (_BASE_FLAGS + _OEM_FLAG + ["UPLOAD=1"], 'FW_KEY="oem-processor/$FW_PATH_VER/cms-telemetry-processor-1.0.0.zip"'),
    (_BASE_FLAGS + _OEM_FLAG + ["OBJECT_VERSION=abc"], 'FW_KEY="oem-processor/abc/cms-telemetry-processor-1.0.0.zip"'),
])
def test_oem_own_key_s3_keys_under_oem_prefix(flags, key):
    """MUTANT: OEM rendering left on fw-processor/ keys -> caught (key text and no-fw-processor/ checks)."""
    result = _dry_run("fw-processor-own-key", flags)
    assert result.returncode == 0, result.stderr[-800:]
    out = result.stdout + result.stderr
    assert "fw-processor/" not in out
    assert key in out
    assert "(existing oem-processor/<path-ver>/ object)" in out


def test_oem_rollback_hint_names_flink_app():
    result = _dry_run("fw-processor-own-key", _BASE_FLAGS + _OEM_FLAG + ["OBJECT_VERSION=abc"])
    hint = [ln for ln in _lines(result) if "To roll back to shared key" in ln]
    assert len(hint) == 1
    assert "make fw-processor-shared-key DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2 AWS_PROFILE=x " \
           "FLINK_APP=oem-telemetry-processor OBJECT_VERSION=$ROLLBACK_VER" in hint[0], hint[0]


def test_default_rollback_hint_has_no_flink_app():
    result = _dry_run("fw-processor-own-key", _OWN_KEY_FLAGS)
    hint = [ln for ln in _lines(result) if "To roll back to shared key" in ln]
    assert len(hint) == 1 and "FLINK_APP" not in hint[0]
    assert "AWS_PROFILE=x OBJECT_VERSION=$ROLLBACK_VER" in hint[0]


def test_oem_shared_key_stays_on_shared_jar():
    """The OEM app runs the shared JAR: rollback lands on jars/cms-telemetry-processor-1.0.0.zip."""
    result = _dry_run("fw-processor-shared-key", _BASE_FLAGS + _OEM_FLAG + ["OBJECT_VERSION=xyz"])
    out = result.stdout + result.stderr
    assert result.returncode == 0
    assert '\\"FileKeyUpdate\\":\\"jars/cms-telemetry-processor-1.0.0.zip\\"' in out
    assert "oem-processor/" not in out and "fw-processor/" not in out


@pytest.mark.parametrize("target", ["fw-processor-own-key", "fw-processor-shared-key"])
@pytest.mark.parametrize("bad", [
    "FLINK_APP=trip-detection", "FLINK_APP=", "FLINK_APP=%",
    "FLINK_APP=fw-telemetry-processor oem-telemetry-processor", "FLINK_APP=oem-telemetry-processorx",
    "FLINK_APP=trip-processorx", "FLINK_APP=trip-processor fw-telemetry-processor", "FLINK_APP=trip",
    # A real sibling app (security g3d4b cycle 1 S4, mutant S16): accepted, it would fall through to fw-processor/.
    "FLINK_APP=safety-processor", "FLINK_APP=geofence-processor",
])
def test_bad_flink_app_exits_before_any_aws_line(target, bad):
    """MUTANT: FLINK_APP check removed (bad value accepted) -> rc 0 and aws lines rendered -> caught."""
    result = _dry_run(target, _BASE_FLAGS + ["OBJECT_VERSION=abc", bad])
    out = result.stdout + result.stderr
    assert result.returncode != 0, out[-500:]
    assert "FLINK_APP must be fw-telemetry-processor (default), oem-telemetry-processor or trip-processor" in out
    assert "aws kinesisanalyticsv2" not in out and "aws s3api" not in out and "aws cloudformation" not in out
    assert "flink_own_key_guard.py" not in out


def test_flink_app_allow_list_equals_guard_table():
    """Security g3d4b cycle 1 S4: the Makefile's FLINK_APP allow-list and each app's FLINK_OWN_PREFIX equal
    flink_own_key_guard.OWN_KEY_PREFIXES, so the two can't drift.
    MUTANT S16: safety-processor added to the allow-list -> the sets differ -> caught."""
    import re as _re  # noqa: PLC0415
    import flink_own_key_guard as _guard  # noqa: PLC0415

    mk = open(os.path.join(_DEPLOYMENT_DIR, "Makefile")).read()
    allow = _re.search(r"^ifeq \(\$\(and \$\(filter 1,\$\(words \$\(FLINK_APP\)\)\),\$\(filter ([a-z\- ]+),\$\(FLINK_APP\)\)\),\)$",
                       mk, _re.M)
    assert allow, "FLINK_APP allow-list line not found in the Makefile"
    assert set(allow.group(1).split()) == set(_guard.OWN_KEY_PREFIXES)
    prefix_line = next(ln for ln in mk.splitlines() if ln.startswith("FLINK_OWN_PREFIX = "))
    pairs = dict(_re.findall(r"\$\(filter ([a-z\-]+),\$\(FLINK_APP\)\),([a-z\-]+)", prefix_line))
    default = _re.search(r",([a-z\-]+)\)+$", prefix_line).group(1)
    for app, own in _guard.OWN_KEY_PREFIXES.items():
        assert pairs.get(app, default) + "/" == own, (app, own, prefix_line)
    assert set(pairs) | {"fw-telemetry-processor"} == set(_guard.OWN_KEY_PREFIXES)

# FLINK_APP=trip-processor (review g3d4b cycle 3 W2, user option b): TripProcessor runs the same shared JAR and moves
# to its own trip-processor/ object at D7 step 4, back to jars/ at step 6.
# MUTANTS: trip dropped from one guard line's allow-list; trip prefix -> fw-processor/ (FLINK_OWN_PREFIX).
_TRIP = "cms-staging-flink-trip-processor"
_TRIP_FLAG = ["FLINK_APP=trip-processor"]

_TRIP_RENDERINGS = [
    ("fw-processor-own-key", _BASE_FLAGS + _TRIP_FLAG + ["UPLOAD=1"]),
    ("fw-processor-own-key", _BASE_FLAGS + _TRIP_FLAG + ["OBJECT_VERSION=abc"]),
    ("fw-processor-shared-key", _BASE_FLAGS + _TRIP_FLAG + ["OBJECT_VERSION=xyz"]),
]


@pytest.mark.parametrize("target,flags", _TRIP_RENDERINGS)
def test_trip_rendering_targets_trip_app_only(target, flags):
    result = _dry_run(target, flags)
    assert result.returncode == 0, result.stderr[-800:]
    body = _recipe_lines_after_guard(result)
    app_lines = [ln for ln in body if ln.strip().startswith("APP=")]
    assert [ln.lstrip("\t") for ln in app_lines] == [f'APP="{_TRIP}"; \\'], app_lines
    assert not [ln for ln in body if _FW_SHORT in ln or "oem-telemetry-processor" in ln], "other app named"


@pytest.mark.parametrize("flags,key", [
    (_BASE_FLAGS + _TRIP_FLAG + ["UPLOAD=1"], 'FW_KEY="trip-processor/$FW_PATH_VER/cms-telemetry-processor-1.0.0.zip"'),
    (_BASE_FLAGS + _TRIP_FLAG + ["OBJECT_VERSION=abc"],
     'FW_KEY="trip-processor/abc/cms-telemetry-processor-1.0.0.zip"'),
])
def test_trip_own_key_s3_keys_under_trip_prefix(flags, key):
    """MUTANT: trip prefix -> fw-processor/ -> caught (key text and no-fw-processor/ checks)."""
    result = _dry_run("fw-processor-own-key", flags)
    assert result.returncode == 0, result.stderr[-800:]
    out = result.stdout + result.stderr
    assert "fw-processor/" not in out and "oem-processor/" not in out
    assert key in out
    assert "(existing trip-processor/<path-ver>/ object)" in out


def test_trip_rollback_hint_names_flink_app():
    result = _dry_run("fw-processor-own-key", _BASE_FLAGS + _TRIP_FLAG + ["OBJECT_VERSION=abc"])
    hint = [ln for ln in _lines(result) if "To roll back to shared key" in ln]
    assert len(hint) == 1
    assert "make fw-processor-shared-key DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2 AWS_PROFILE=x " \
           "FLINK_APP=trip-processor OBJECT_VERSION=$ROLLBACK_VER" in hint[0], hint[0]


def test_trip_shared_key_stays_on_shared_jar():
    result = _dry_run("fw-processor-shared-key", _BASE_FLAGS + _TRIP_FLAG + ["OBJECT_VERSION=xyz"])
    out = result.stdout + result.stderr
    assert result.returncode == 0
    assert '\\"FileKeyUpdate\\":\\"jars/cms-telemetry-processor-1.0.0.zip\\"' in out
    assert "trip-processor/" not in out and "fw-processor/" not in out


# Step-4 state with the trip move: all three apps on their own prefixes, everything else on jars/.
_STEP4_TRIP_STATE = [
    (_PROCESSOR, "fw-processor/0a1b2c3d/cms-telemetry-processor-1.0.0.zip"),
    (_OEM, "oem-processor/0a1b2c3d/cms-telemetry-processor-1.0.0.zip"),
    (_TRIP, "trip-processor/0a1b2c3d/cms-telemetry-processor-1.0.0.zip"),
    ("cms-staging-flink-trip-detection", "jars/cms-telemetry-processor-1.0.0.zip"),
]


@pytest.mark.parametrize("target,flags,expected", [
    ("fw-processor-own-key", _OWN_KEY_FLAGS, 0),
    ("fw-processor-shared-key", _SHARED_KEY_FLAGS, 0),
    ("fw-processor-own-key", _OWN_KEY_FLAGS + _TRIP_FLAG, 0),
    ("fw-processor-shared-key", _SHARED_KEY_FLAGS + _TRIP_FLAG, 0),
    ("deploy-flink-fast", _BASE_FLAGS, 1),
    ("configure-flink", _BASE_FLAGS, 1),
])
def test_rendered_guard_runs_against_step4_trip_state(_reset_guard, capsys, target, flags, expected):
    """MUTANT: trip app dropped from one fw guard line's allow-list -> that target returns 1 here -> caught."""
    argv = _rendered_guard_argv(target, flags)
    rc = flink_own_key_guard.main(argv, client=_StateClient(_STEP4_TRIP_STATE))
    out = capsys.readouterr().out
    assert rc == expected, f"{target} {flags}: guard argv {argv} returned {rc}, expected {expected}\n{out}"
    if expected == 0:
        assert f"{_TRIP} FileKey=trip-processor/" in out and out.count("ALLOWED-OWN-KEY") == 3
    else:
        assert "BLOCKED: 3 app(s)" in out and _TRIP in out


@pytest.mark.parametrize("target,flags", [
    ("fw-processor-own-key", _OWN_KEY_FLAGS + _TRIP_FLAG),
    ("fw-processor-shared-key", _SHARED_KEY_FLAGS),
])
def test_rendered_guard_trip_on_fw_prefix_blocks(_reset_guard, capsys, target, flags):
    """Prefixes don't cross: the trip app on fw-processor/ is a finding even for the fw targets."""
    argv = _rendered_guard_argv(target, flags)
    state = [(_PROCESSOR, "jars/x.zip"), (_TRIP, "fw-processor/0a1b2c3d/cms-telemetry-processor-1.0.0.zip")]
    rc = flink_own_key_guard.main(argv, client=_StateClient(state))
    out = capsys.readouterr().out
    assert rc == 1
    assert f"BLOCKED: 1 app(s) running outside jars/: {_TRIP}." in out


# Step-4 state: both apps on their own prefixes, everything else on jars/.
_STEP4_STATE = [
    (_PROCESSOR, "fw-processor/0a1b2c3d/cms-telemetry-processor-1.0.0.zip"),
    (_OEM, "oem-processor/0a1b2c3d/cms-telemetry-processor-1.0.0.zip"),
    ("cms-staging-flink-trip-detection", "jars/cms-telemetry-processor-1.0.0.zip"),
]

_STEP4_EXPECT = [
    ("fw-processor-own-key", _OWN_KEY_FLAGS, 0),
    ("fw-processor-shared-key", _SHARED_KEY_FLAGS, 0),
    ("fw-processor-own-key", _OWN_KEY_FLAGS + _OEM_FLAG, 0),
    ("fw-processor-shared-key", _SHARED_KEY_FLAGS + _OEM_FLAG, 0),
    ("deploy-flink-fast", _BASE_FLAGS, 1),
    ("configure-flink", _BASE_FLAGS, 1),
]


@pytest.mark.parametrize("target,flags,expected", _STEP4_EXPECT)
def test_rendered_guard_runs_against_step4_state(_reset_guard, capsys, target, flags, expected):
    """MUTANT: OEM app missing from one fw guard line -> that target returns 1 here -> caught."""
    argv = _rendered_guard_argv(target, flags)
    rc = flink_own_key_guard.main(argv, client=_StateClient(_STEP4_STATE))
    out = capsys.readouterr().out
    assert rc == expected, f"{target} {flags}: guard argv {argv} returned {rc}, expected {expected}\n{out}"
    if expected == 0:
        assert f"{_PROCESSOR} FileKey=fw-processor/" in out and f"{_OEM} FileKey=oem-processor/" in out
        assert out.count("ALLOWED-OWN-KEY") == 2
    else:
        assert "BLOCKED: 2 app(s)" in out and _PROCESSOR in out and _OEM in out


@pytest.mark.parametrize("target,flags", [
    ("fw-processor-own-key", _OWN_KEY_FLAGS + _OEM_FLAG),
    ("fw-processor-shared-key", _SHARED_KEY_FLAGS),
])
def test_rendered_guard_oem_on_fw_prefix_blocks(_reset_guard, capsys, target, flags):
    """Prefixes don't cross: the OEM app on fw-processor/ is a finding even for the fw targets."""
    argv = _rendered_guard_argv(target, flags)
    state = [(_PROCESSOR, "jars/x.zip"), (_OEM, "fw-processor/0a1b2c3d/cms-telemetry-processor-1.0.0.zip")]
    rc = flink_own_key_guard.main(argv, client=_StateClient(state))
    out = capsys.readouterr().out
    assert rc == 1
    assert f"BLOCKED: 1 app(s) running outside jars/: {_OEM}." in out


# ---------------------------------------------------------------------------
# Poll timeout exits 1 (review g3d4b cycle 2 W4; security g3d4a cycle 3 S4). The recipes run for real (not make -n)
# in a temp dir with a fake `aws`, a no-op `sleep` and a fake `.venv/bin/python` for the guard line, so no AWS call
# can be made: PATH is the fake bin dir plus /usr/bin:/bin.
# MUTANT: the RUNNING_OK check after the loop removed (poll falls through with 0 again) -> rc 0 -> caught.
# ---------------------------------------------------------------------------

_FAKE_AWS = r"""#!/bin/sh
echo "aws $*" >> "$FAKE_AWS_LOG"
case "$*" in
  *"configure list-profiles"*) echo x ;;
  *"configure get region"*) echo us-west-2 ;;
  *"cloudformation describe-stacks"*) echo fake-jar-bucket ;;
  *"describe-application"*"ApplicationDetail.ApplicationStatus,ApplicationDetail.ApplicationVersionId"*)
    if [ -n "$FAKE_UPD_FAIL_ONCE" ] && [ ! -f "$FAKE_AWS_LOG.failed" ]; then : > "$FAKE_AWS_LOG.failed"; exit 254; fi
    printf '%s\t%s\n' "${FAKE_UPD_STATUS:-READY}" "${FAKE_UPD_VER:-4}" ;;
  *"describe-application"*FileKey*) echo "${FAKE_CUR_KEY:-fw-processor/abc1234/cms-telemetry-processor-1.0.0.zip}" ;;
  *"describe-application"*ApplicationStatus*) echo "$FAKE_STATUS" ;;
  *"describe-application"*ApplicationVersionId*) echo 3 ;;
  *"describe-application"*CodeMD5*) echo md5x ;;
  *"describe-application"*) printf '{"ApplicationDetail":{"ApplicationConfigurationDescription":{"ApplicationCodeConfigurationDescription":{"CodeContentDescription":{"CodeMD5":"md5x","S3ApplicationCodeLocationDescription":{"ObjectVersion":"%s","FileKey":"%s"}}}}}}\n' "${FAKE_DESC_OBJ_VER-rv1}" "${FAKE_DESC_FILE_KEY:-jars/cms-telemetry-processor-1.0.0.zip}" ;;
  *"head-object"*VersionId*) echo ov1 ;;
  *"head-object"*ETag*) echo "\"${FAKE_ETAG:-md5x}\"" ;;
  *"list-object-versions"*) printf '%s\n' "${FAKE_VERSIONS:-v1}" ;;
  *"s3api put-object"*) [ -n "$FAKE_PUT_FAIL" ] && { echo "An error occurred (BadDigest)"; exit 254; }
    echo "{\"VersionId\":\"${FAKE_PUT_VERSION-newver1}\"}" ;;
  *) echo '{}' ;;
esac
"""

_FAKE_PY = """#!/bin/sh
if [ "$1" = "scripts/flink_own_key_guard.py" ]; then echo "fake guard ok"; exit 0; fi
if [ "$1" = "scripts/flink_stop_for_update.py" ]; then echo "stop-for-update $*" >> "$FAKE_AWS_LOG"; exit "${FAKE_STOP_RC:-0}"; fi
if [ "$1" = "scripts/s3_version_md5.py" ]; then echo "md5-download $*" >> "$FAKE_AWS_LOG"; [ -n "$FAKE_MD5_FAIL" ] && exit 1; echo "${FAKE_MD5_DL:-md5x}"; exit 0; fi
if [ "$1" = "scripts/flink_pre_move_version.py" ]; then echo "pre-move $*" >> "$FAKE_AWS_LOG"; [ -n "$FAKE_PRE_MOVE_FAIL" ] && exit 1; echo "${FAKE_PRE_MOVE:-xyz}"; exit 0; fi
exec "{python}" "$@"
"""


def _run_recipe(tmp_path, target: str, flags: list[str], status: str, extra_env=None,
                jar: bytes | None = None) -> tuple[int, str, str]:
    """Run the recipe with fakes. With `jar`, make runs in tmp_path/deployment and the bytes are the local build at
    ../modules/flink/target/cms-telemetry-processor-1.0.0.zip (the UPLOAD=1 path)."""
    fakebin = tmp_path / "bin"
    fakebin.mkdir()
    (fakebin / "aws").write_text(_FAKE_AWS)
    (fakebin / "sleep").write_text("#!/bin/sh\nexit 0\n")
    workdir = tmp_path / "deployment" if jar is not None else tmp_path
    if jar is not None:
        target_dir = tmp_path / "modules" / "flink" / "target"
        target_dir.mkdir(parents=True)
        (target_dir / "cms-telemetry-processor-1.0.0.zip").write_bytes(jar)
    venv_bin = workdir / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    (venv_bin / "python").write_text(_FAKE_PY.replace("{python}", sys.executable))
    for p in (fakebin / "aws", fakebin / "sleep", venv_bin / "python"):
        p.chmod(0o755)
    log = tmp_path / "aws.log"
    # DEPLOY_ALLOW_NOT_MAIN: these targets are in DEPLOY_MAIN_GUARD_GOALS (G4 merge), and the guard's git fetch is
    # not what this test runs; the guard is pinned by test_deploy_main_guard.py.
    env = {"PATH": f"{fakebin}:/usr/bin:/bin", "HOME": str(tmp_path), "FAKE_AWS_LOG": str(log),
           "FAKE_STATUS": status, "DEPLOY_ALLOW_NOT_MAIN": "1", **(extra_env or {})}
    make = shutil.which("make")
    res = subprocess.run(
        [make, "-C", str(workdir), "-f", os.path.join(_DEPLOYMENT_DIR, "Makefile"), target] + flags,
        capture_output=True, text=True, env=env, timeout=120,
    )
    return res.returncode, res.stdout + res.stderr, log.read_text() if log.exists() else ""


@pytest.mark.parametrize("target,flags", [
    ("fw-processor-own-key", _OWN_KEY_FLAGS),
    ("fw-processor-shared-key", _SHARED_KEY_FLAGS),
    ("fw-processor-own-key", _OWN_KEY_FLAGS + _OEM_FLAG),
    ("fw-processor-own-key", _OWN_KEY_FLAGS + _TRIP_FLAG),
])
def test_poll_timeout_exits_1(tmp_path, target, flags):
    rc, out, log = _run_recipe(tmp_path, target, flags, "STARTING")
    assert "start-application" in log, out[-1500:]
    assert log.count("--query ApplicationDetail.ApplicationStatus --output") == 30, out[-1500:]
    assert rc != 0, f"{target}: poll timed out but make exited 0\n{out[-1500:]}"
    assert "is not RUNNING after 30 tries (last status: STARTING)" in out
    assert "Step 5/5" not in out and "Step 4/4" not in out


@pytest.mark.parametrize("target,flags,done", [
    ("fw-processor-own-key", _OWN_KEY_FLAGS, "Step 5/5"),
    ("fw-processor-shared-key", _SHARED_KEY_FLAGS, "Step 4/4"),
])
def test_poll_running_exits_0(tmp_path, target, flags, done):
    """Control for the timeout test: the same harness with RUNNING completes with 0."""
    rc, out, log = _run_recipe(tmp_path, target, flags, "RUNNING")
    assert rc == 0, out[-1500:]
    assert done in out and log.count("--query ApplicationDetail.ApplicationStatus --output") == 1
    # T3.5 step 2: a clean stop (flink_stop_for_update.py) comes before the code update and the restore start.
    assert "stop-for-update" in log, out[-1500:]
    assert log.index("stop-for-update") < log.index("update-application") < log.index("start-application")
    if target == "fw-processor-own-key":
        # The rollback version comes from describe-application's real shape (ApplicationDetail.
        # ApplicationConfigurationDescription.ApplicationCodeConfigurationDescription...); the old stub and recipe
        # both skipped ApplicationConfigurationDescription, so the live run failed at step 2 (T3.5, 2026-12-13).
        assert "Rollback version: rv1" in out, out[-1500:]


# ---------------------------------------------------------------------------
# vss-units-preflight (review g3d4b cycle 2 C1, W4): the target renders the preflight with the expected keys.
# ---------------------------------------------------------------------------

import vss_units_preflight  # noqa: E402

_FW_KEY = "fw-processor/0a1b2c3d/cms-telemetry-processor-1.0.0.zip"
_OEM_KEY = "oem-processor/0a1b2c3d/cms-telemetry-processor-1.0.0.zip"


def _preflight_argv(flags: list[str]) -> list[str]:
    result = _dry_run("vss-units-preflight", flags)
    assert result.returncode == 0, result.stdout[-1500:] + result.stderr[-500:]
    line = next(ln for ln in _lines(result) if "vss_units_preflight.py" in ln)
    tokens = shlex.split(line)
    idx = next(i for i, t in enumerate(tokens) if t.endswith("vss_units_preflight.py"))
    return tokens[idx + 1:]


_TRIP_KEY = "trip-processor/0a1b2c3d/cms-telemetry-processor-1.0.0.zip"


def test_preflight_target_requires_expect_fw_key():
    result = _dry_run("vss-units-preflight", _BASE_FLAGS + [f"EXPECT_TRIP_KEY={_TRIP_KEY}"])
    out = result.stdout + result.stderr
    assert result.returncode != 0
    assert "EXPECT_FW_KEY=<FileKey> is required" in out and "vss_units_preflight.py" not in out


@pytest.mark.parametrize("trip", [[], ["EXPECT_TRIP_KEY="], ["EXPECT_TRIP_KEY= "]])
def test_preflight_target_requires_expect_trip_key(trip):
    """MUTANT: the EXPECT_TRIP_KEY $(error) -> $(info) -> rc 0 and the script line rendered -> caught."""
    result = _dry_run("vss-units-preflight", _BASE_FLAGS + [f"EXPECT_FW_KEY={_FW_KEY}"] + trip)
    out = result.stdout + result.stderr
    assert result.returncode != 0, out[-800:]
    assert "EXPECT_TRIP_KEY=<FileKey> is required" in out and "vss_units_preflight.py" not in out


def test_preflight_target_renders_fw_and_trip_keys():
    argv = _preflight_argv(_BASE_FLAGS + [f"EXPECT_FW_KEY={_FW_KEY}", f"EXPECT_TRIP_KEY={_TRIP_KEY}"])
    assert argv == ["--stage", "staging", "--region", "us-west-2", "--profile", "x",
                    "--expect-own-key", f"fw-telemetry-processor={_FW_KEY}",
                    "--expect-own-key", f"trip-processor={_TRIP_KEY}"]
    assert vss_units_preflight.parse_expectations("staging", [argv[-3], argv[-1]]) == {
        _PROCESSOR: _FW_KEY, _TRIP: _TRIP_KEY}


def test_preflight_target_renders_all_three_keys():
    argv = _preflight_argv(_BASE_FLAGS + [f"EXPECT_FW_KEY={_FW_KEY}", f"EXPECT_TRIP_KEY={_TRIP_KEY}",
                                          f"EXPECT_OEM_KEY={_OEM_KEY}"])
    assert argv[-6:] == ["--expect-own-key", f"fw-telemetry-processor={_FW_KEY}",
                         "--expect-own-key", f"trip-processor={_TRIP_KEY}",
                         "--expect-own-key", f"oem-telemetry-processor={_OEM_KEY}"]


def test_shared_key_reads_code_md5_at_the_real_describe_path():
    """T3.5 step 2 (2026-12-13): describe-application nests the code under ApplicationConfigurationDescription; the
    old query (ApplicationDetail.ApplicationCodeConfigurationDescription...) returned None, so the rollback target
    refused every version as an MD5 mismatch. Mutant: the old path -> caught."""
    result = _dry_run("fw-processor-shared-key", _SHARED_KEY_FLAGS)
    text = result.stdout + result.stderr
    assert ("ApplicationDetail.ApplicationConfigurationDescription.ApplicationCodeConfigurationDescription"
            ".CodeContentDescription.CodeMD5") in text, text[-1500:]
    assert "ApplicationDetail.ApplicationCodeConfigurationDescription" not in text


@pytest.mark.parametrize("target,flags", [
    ("fw-processor-own-key", _OWN_KEY_FLAGS),
    ("fw-processor-shared-key", _SHARED_KEY_FLAGS),
])
def test_start_run_configuration_matches_the_kinesisanalyticsv2_model(target, flags):
    import json
    import re
    """T3.5 step 2 (2026-12-13, live): the recipes put AllowNonRestoredState inside ApplicationRestoreConfiguration,
    which the CLI refuses (it belongs to FlinkRunConfiguration), after the code update had already run. Validate
    every start-application --run-configuration against botocore's StartApplication input shape, so a shape error
    fails here and not on a stopped app. Mutant: AllowNonRestoredState moved back -> caught."""
    import botocore.session
    from botocore.validate import ParamValidator
    model = botocore.session.get_session().get_service_model("kinesisanalyticsv2")
    shape = model.operation_model("StartApplication").input_shape
    result = _dry_run(target, flags)
    assert result.returncode == 0
    configs = [ln for ln in (result.stdout + result.stderr).splitlines()
               if "--run-configuration" in ln and "echo" not in ln]
    assert configs
    for ln in configs:
        raw = re.search(r"--run-configuration '([^']*)'", ln).group(1)
        report = ParamValidator().validate({"ApplicationName": "a", "RunConfiguration": json.loads(raw)}, shape)
        assert not report.has_errors(), report.generate_report()
        assert json.loads(raw)["FlinkRunConfiguration"]["AllowNonRestoredState"] is False


@pytest.mark.parametrize("target,flags", [
    ("fw-processor-own-key", _OWN_KEY_FLAGS),
    ("fw-processor-shared-key", _SHARED_KEY_FLAGS),
])
def test_stop_helper_failure_aborts_before_any_update(tmp_path, target, flags):
    """Review p243 c5 W4: the clean-stop helper failing must stop the recipe before UpdateApplication.
    Mutant: `|| true` after the helper line -> caught."""
    rc, out, log = _run_recipe(tmp_path, target, flags, "RUNNING", {"FAKE_STOP_RC": "1"})
    assert rc != 0, out[-1500:]
    assert "stop-for-update" in log
    assert "update-application" not in log and "start-application" not in log


@pytest.mark.parametrize("target,flags", [
    ("fw-processor-own-key", _OWN_KEY_FLAGS),
    ("fw-processor-shared-key", _SHARED_KEY_FLAGS),
])
def test_start_waits_for_ready_after_the_update(tmp_path, target, flags):
    """Review p243 c5 W1: StartApplication only after the app is READY at a new version; an app still UPDATING
    is not started. Mutant: the wait loop removed -> caught."""
    rc, out, log = _run_recipe(tmp_path, target, flags, "RUNNING", {"FAKE_UPD_STATUS": "UPDATING"})
    assert rc != 0, out[-1500:]
    assert "update-application" in log and "start-application" not in log
    assert "not READY at a new version" in out


def test_shared_key_rolls_back_an_own_key_move_when_md5s_differ(tmp_path):
    """Review p243 c5 C1: after an UPLOAD=1 move the app's CodeMD5 is the own-key build's, never the jars/ object's;
    the rollback must still run. Mutant: the ETag/CodeMD5 comparison applied to own-key apps -> caught."""
    rc, out, log = _run_recipe(tmp_path, "fw-processor-shared-key", _SHARED_KEY_FLAGS, "RUNNING",
                               {"FAKE_ETAG": "differentetag"})
    assert rc == 0, out[-1500:]
    assert "start-application" in log and "runs an own-key object" in out
    assert "MD5 verified" not in out                       # review p243 c7 S3: no comparison ran
    assert "--max-ready-snapshot-age 1800" in log          # c7 S2: the age limit reaches the helper


def test_shared_key_still_refuses_an_md5_mismatch_from_jars(tmp_path):
    """A jars/-to-jars/ move keeps the MD5 check."""
    rc, out, log = _run_recipe(tmp_path, "fw-processor-shared-key", _SHARED_KEY_FLAGS, "RUNNING",
                               {"FAKE_ETAG": "differentetag", "FAKE_CUR_KEY": "jars/cms-telemetry-processor-1.0.0.zip"})
    assert rc != 0 and "MD5 mismatch" in out, out[-1500:]
    assert "update-application" not in log


@pytest.mark.parametrize("target,flags", [
    ("fw-processor-own-key", _OWN_KEY_FLAGS),
    ("fw-processor-shared-key", _SHARED_KEY_FLAGS),
])
def test_start_waits_for_a_new_version_not_just_ready(tmp_path, target, flags):
    """Review p243 c6 W2: READY at the old version (3, the CUR_VER_ID) right after the update is not started.
    Mutant: the version comparison replaced with true -> caught."""
    rc, out, log = _run_recipe(tmp_path, target, flags, "RUNNING", {"FAKE_UPD_VER": "3"})
    assert rc != 0 and "start-application" not in log, out[-1500:]


@pytest.mark.parametrize("target,flags", [
    ("fw-processor-own-key", _OWN_KEY_FLAGS),
    ("fw-processor-shared-key", _SHARED_KEY_FLAGS),
])
def test_a_failed_describe_in_the_wait_is_retried(tmp_path, target, flags):
    """Review p243 c6 W3: one failed describe after UpdateApplication must not end the recipe silently (set -e);
    the next poll sees READY at a new version and the app is started. Mutant: '|| true' removed -> caught."""
    rc, out, log = _run_recipe(tmp_path, target, flags, "RUNNING", {"FAKE_UPD_FAIL_ONCE": "1"})
    assert rc == 0 and "start-application" in log, out[-1500:]


def test_shared_key_refuses_a_jars_version_that_is_not_the_pre_move_one(tmp_path):
    """Review p243 c6 W1: an own-key app rolls back only to its last jars/ version before the move.
    Mutant: the pre-move comparison removed -> caught."""
    rc, out, log = _run_recipe(tmp_path, "fw-processor-shared-key", _SHARED_KEY_FLAGS, "RUNNING",
                               {"FAKE_ETAG": "differentetag", "FAKE_PRE_MOVE": "another-version"})
    assert rc != 0 and "Refusing" in out, out[-1500:]
    assert "update-application" not in log and "stop-for-update" not in log


def test_shared_key_refuses_an_unreadable_file_key(tmp_path):
    """Review p243 c6 S6."""
    rc, out, log = _run_recipe(tmp_path, "fw-processor-shared-key", _SHARED_KEY_FLAGS, "RUNNING",
                               {"FAKE_CUR_KEY": "None"})
    assert rc != 0 and "could not read" in out and "update-application" not in log


def test_shared_key_refuses_when_the_pre_move_lookup_fails(tmp_path):
    """Review p243 c7 S5: the helper failing (no output) refuses with no stop."""
    rc, out, log = _run_recipe(tmp_path, "fw-processor-shared-key", _SHARED_KEY_FLAGS, "RUNNING",
                               {"FAKE_ETAG": "differentetag", "FAKE_PRE_MOVE_FAIL": "1"})
    assert rc != 0 and "Refusing" in out and "stop-for-update" not in log


def test_own_key_rerun_records_the_pre_move_jars_version_as_rollback(tmp_path):
    """Review p243 c7 S6: an app already on its own key (step 4.3's fw move) records its last jars/ version, not
    its current own-key ObjectVersion, as the rollback."""
    rc, out, log = _run_recipe(tmp_path, "fw-processor-own-key", _OWN_KEY_FLAGS, "RUNNING",
                               {"FAKE_PRE_MOVE": "premove1",
                                "FAKE_DESC_FILE_KEY": "fw-processor/abc1234/cms-telemetry-processor-1.0.0.zip"})
    assert rc == 0, out[-1500:]
    assert "Rollback version: premove1" in out


def test_max_ready_snapshot_age_is_passed_through(tmp_path):
    rc, out, log = _run_recipe(tmp_path, "fw-processor-own-key", _OWN_KEY_FLAGS + ["MAX_READY_SNAPSHOT_AGE=60"],
                               "RUNNING")
    assert rc == 0 and "--max-ready-snapshot-age 60" in log, out[-1500:]


# ---------------------------------------------------------------------------
# fw-processor-shared-key UPLOAD=1, the forward form (spec D7 step 6, task T3.5b part b). Staging did step 6 by hand
# (decisions.md 2026-12-14 04:16Z): a new jars/ version from the own-key build, then the target's stop / update /
# start. UPLOAD=1 uploads the local build as that new version and moves the app to the VersionId the upload returns.
# MUTANTS: the put-object dropped (caught by _assert_shared_key_upload_then_move, run on a scratch Makefile below);
# the update left on $(OBJECT_VERSION); the upload after the stop; the OBJECT_VERSION requirement lost for non-UPLOAD.
# ---------------------------------------------------------------------------

import base64  # noqa: E402
import hashlib  # noqa: E402
import re  # noqa: E402

_SHARED_UPLOAD_FLAGS = _BASE_FLAGS + ["UPLOAD=1"]
_SHARED_JAR = "jars/cms-telemetry-processor-1.0.0.zip"


def _jar_local_line(lines: list[str]) -> str:
    found = [ln.strip() for ln in lines if ln.strip().startswith("JAR_LOCAL=")]
    assert len(found) == 1, found
    return found[0]


def _assert_shared_key_upload_then_move(lines: list[str]) -> None:
    """The UPLOAD=1 rendering uploads the local build to the shared key, then stops, updates to the uploaded
    VersionId and starts, in that order."""
    code = [ln for ln in lines if not ln.strip().startswith("echo")]
    put = [i for i, ln in enumerate(code) if "aws s3api put-object" in ln]
    assert len(put) == 1, "expected exactly one aws s3api put-object line:\n" + "\n".join(code)
    put_ln = code[put[0]]
    assert f"--key {_SHARED_JAR}" in put_ln and '--body "$JAR_LOCAL"' in put_ln, put_ln
    assert '--content-md5 "$JAR_MD5_B64"' in put_ln, put_ln
    assert put_ln.strip().startswith("UPLOAD_OUT=$(") and "|| {" in put_ln and "exit 1" in put_ln, put_ln
    # stderr goes to its own file, not into the JSON parsed for VersionId (review p263 t35b c1 S4)
    assert '--output json 2>"$UPLOAD_ERRF")' in put_ln and "2>&1" not in put_ln, put_ln
    ver = [i for i, ln in enumerate(code) if ln.strip().startswith('TARGET_VER=$(echo "$UPLOAD_OUT"')]
    assert len(ver) == 1 and "VersionId" in code[ver[0]], "TARGET_VER not read from the put-object output"
    stop = next(i for i, ln in enumerate(code) if "flink_stop_for_update.py" in ln)
    upd = next(i for i, ln in enumerate(code) if "aws kinesisanalyticsv2 update-application" in ln)
    start = next(i for i, ln in enumerate(code) if "aws kinesisanalyticsv2 start-application" in ln)
    assert put[0] < ver[0] < stop < upd < start, (put, ver, stop, upd, start)
    upd_cfg = next(ln for ln in code[upd:start] if "--application-configuration-update" in ln)
    assert f'\\"FileKeyUpdate\\":\\"{_SHARED_JAR}\\"' in upd_cfg, upd_cfg
    assert '\\"ObjectVersionUpdate\\":\\"$TARGET_VER\\"' in upd_cfg, upd_cfg


def test_shared_key_upload_dry_run_states_the_own_key_rollback():
    """UPLOAD=1 prints the rollback next to the "before" line (review p263 t35b c1 S5): an own-key app goes back
    by fw-processor-own-key OBJECT_VERSION=<path-ver> taken from its recorded FileKey; a jars/ app needs the hand
    steps."""
    result = _dry_run("fw-processor-shared-key", _SHARED_UPLOAD_FLAGS)
    text = "\n".join(_lines(result))
    assert "before (record for rollback)" in text
    assert ("rollback: make fw-processor-own-key" in text and "FLINK_APP=fw-telemetry-processor" in text
            and "OBJECT_VERSION=$BEFORE_PATH_VER" in text), text[-2000:]
    assert "spec D7 rollback 6" in text


def test_shared_key_upload_dry_run_uploads_then_moves():
    result = _dry_run("fw-processor-shared-key", _SHARED_UPLOAD_FLAGS)
    assert result.returncode == 0, result.stdout[-1500:] + result.stderr[-500:]
    lines = _lines(result)
    assert "flink_own_key_guard.py" in lines[0]
    _assert_shared_key_upload_then_move(lines)
    out = result.stdout + result.stderr
    assert "(UPLOAD=1)" in out and "Uploaded: jars/cms-telemetry-processor-1.0.0.zip VersionId=$TARGET_VER" in out
    assert "OBJECT_VERSION=$TARGET_VER" in out          # the completion line prints the version it used


def test_shared_key_upload_uses_the_own_key_upload_jar():
    """UPLOAD=1 uploads the same local file as fw-processor-own-key UPLOAD=1."""
    own = _dry_run("fw-processor-own-key", _BASE_FLAGS + ["UPLOAD=1"])
    shared = _dry_run("fw-processor-shared-key", _SHARED_UPLOAD_FLAGS)
    assert own.returncode == 0 and shared.returncode == 0
    assert _jar_local_line(_lines(shared)) == _jar_local_line(_lines(own)) == \
        'JAR_LOCAL="../modules/flink/target/cms-telemetry-processor-1.0.0.zip"; \\'


@pytest.mark.parametrize("app_flags", [[], _OEM_FLAG, _TRIP_FLAG])
def test_shared_key_upload_keeps_the_guard_and_the_app(app_flags):
    """Same guard argv as the OBJECT_VERSION form; one app; the shared key only."""
    assert _rendered_guard_argv("fw-processor-shared-key", _SHARED_UPLOAD_FLAGS + app_flags) == \
        _rendered_guard_argv("fw-processor-shared-key", _SHARED_KEY_FLAGS + app_flags)
    result = _dry_run("fw-processor-shared-key", _SHARED_UPLOAD_FLAGS + app_flags)
    body = _recipe_lines_after_guard(result)
    app = "cms-staging-flink-" + (app_flags[0].split("=", 1)[1] if app_flags else _FW_SHORT)
    assert [ln.lstrip("\t") for ln in body if ln.strip().startswith("APP=")] == [f'APP="{app}"; \\']
    out = result.stdout + result.stderr
    assert "list-applications" not in out and "cms-staging-flink-*" not in out
    assert not re.search(r"(fw|oem|trip)-processor/", out), "own-key prefix rendered"


@pytest.mark.parametrize("upload", [[], ["UPLOAD=0"], ["UPLOAD=yes"], ["UPLOAD="]])
def test_shared_key_without_upload_1_still_requires_object_version(upload):
    """MUTANT: the OBJECT_VERSION $(error) skipped for any UPLOAD value -> rc 0 -> caught."""
    result = _dry_run("fw-processor-shared-key", _BASE_FLAGS + upload)
    out = result.stdout + result.stderr
    assert result.returncode != 0 and _SHARED_KEY_ERROR_TEXT in out, out[-500:]
    assert "flink_own_key_guard.py" not in out and "aws " not in out.split("***")[0]


def test_shared_key_upload_and_object_version_are_exclusive():
    result = _dry_run("fw-processor-shared-key", _SHARED_UPLOAD_FLAGS + ["OBJECT_VERSION=xyz"])
    out = result.stdout + result.stderr
    assert result.returncode != 0 and "UPLOAD=1 and OBJECT_VERSION are exclusive" in out, out[-500:]
    assert "flink_own_key_guard.py" not in out


def test_shared_key_object_version_form_moves_to_object_version():
    """Without UPLOAD=1: no upload runs, and the update uses OBJECT_VERSION (via TARGET_VER)."""
    result = _dry_run("fw-processor-shared-key", _SHARED_KEY_FLAGS)
    lines = _lines(result)
    assert 'TARGET_VER="xyz"; \\' in [ln.strip() for ln in lines]
    assert "(OBJECT_VERSION=xyz)" in result.stdout


def test_mutant_shared_key_upload_dropped_is_caught():
    """Mutant run: drop the put-object from a scratch Makefile (TARGET_VER then comes from a canned string) ->
    _assert_shared_key_upload_then_move fails on the mutant's dry-run."""
    with open(os.path.join(_DEPLOYMENT_DIR, "Makefile")) as f:
        content = f.read()
    put_block = re.compile(
        r"(?m)^\tUPLOAD_OUT=\$\$\(aws s3api put-object \\\n(?:\t\t[^\t\n][^\n]*\\\n)*?"
        r"\t\t--output json 2>\"\$\$UPLOAD_ERRF\"\) \|\| \{[^\n]*\n")
    matches = put_block.findall(content)
    assert len(matches) == 1, f"put-object block found {len(matches)} times"
    mutant = put_block.sub("\tUPLOAD_OUT='{\"VersionId\":\"canned\"}'; \\\\\n", content)
    with tempfile.TemporaryDirectory() as tmpdir:
        scratch = os.path.join(tmpdir, "Makefile")
        with open(scratch, "w") as f:
            f.write(mutant)
        result = _dry_run("fw-processor-shared-key", _SHARED_UPLOAD_FLAGS, makefile=scratch, cwd=tmpdir)
    assert result.returncode == 0, result.stderr[-800:]
    with pytest.raises(AssertionError, match="put-object"):
        _assert_shared_key_upload_then_move(_lines(result))


def test_shared_key_upload_runs_upload_then_move(tmp_path):
    """The recipe for real against fakes: the upload carries the JAR's Content-MD5, comes before the stop, and the
    update moves the app to the returned VersionId; no pre-move check or MD5 comparison runs."""
    jar = b"PK\x03\x04 fake flink build"
    rc, out, log = _run_recipe(tmp_path, "fw-processor-shared-key", _SHARED_UPLOAD_FLAGS, "RUNNING", jar=jar)
    assert rc == 0, out[-1500:]
    md5 = base64.b64encode(hashlib.md5(jar).digest()).decode()
    put = next(ln for ln in log.splitlines() if "s3api put-object" in ln)
    assert f"--key {_SHARED_JAR}" in put and f"--content-md5 {md5}" in put, put
    assert put.split("--body ")[1].split()[0].endswith("modules/flink/target/cms-telemetry-processor-1.0.0.zip")
    assert log.index("s3api put-object") < log.index("stop-for-update") < log.index("update-application") \
        < log.index("start-application")
    upd = next(ln for ln in log.splitlines() if "update-application" in ln)
    assert '"ObjectVersionUpdate":"newver1"' in upd and f'"FileKeyUpdate":"{_SHARED_JAR}"' in upd, upd
    assert "pre-move" not in log and "MD5 verified" not in out
    assert "VersionId=newver1" in out and "OBJECT_VERSION=newver1" in out


@pytest.mark.parametrize("env,jar,msg", [
    ({}, None, "not found. Build the Flink module first"),
    ({"FAKE_PUT_FAIL": "1"}, b"x", "put-object to jars/ failed"),
    ({"FAKE_PUT_VERSION": ""}, b"x", "returned no VersionId"),
])
def test_shared_key_upload_failure_leaves_the_app_untouched(tmp_path, env, jar, msg):
    if jar is None:
        (tmp_path / "deployment").mkdir()
        rc, out, log = _run_recipe(tmp_path / "deployment", "fw-processor-shared-key", _SHARED_UPLOAD_FLAGS,
                                   "RUNNING", env)
    else:
        rc, out, log = _run_recipe(tmp_path, "fw-processor-shared-key", _SHARED_UPLOAD_FLAGS, "RUNNING", env, jar=jar)
    assert rc != 0 and msg in out, out[-1500:]
    assert "stop-for-update" not in log and "update-application" not in log and "start-application" not in log


# ---------------------------------------------------------------------------
# Multipart ETags (v0.6.0 upgrade rehearsal, prompt 358): CDK's BucketDeployment uploads the release JAR in parts,
# so the jars/ version's ETag is "<hex>-<n>", never the app's CodeMD5. The recipes then hash the downloaded version
# (scripts/s3_version_md5.py) instead of refusing. Mutants: the multipart branch removed (own-key refuses on a
# fresh deploy), the download used for single-part ETags too, the hash failure ignored (shared-key proceeds unchecked).
# ---------------------------------------------------------------------------

_NO_OBJ_VER = {"FAKE_DESC_OBJ_VER": ""}   # app with no explicit ObjectVersion: own-key matches by CodeMD5


def test_own_key_multipart_etag_matched_by_downloaded_md5(tmp_path):
    rc, out, log = _run_recipe(tmp_path, "fw-processor-own-key", _OWN_KEY_FLAGS, "RUNNING",
                               {**_NO_OBJ_VER, "FAKE_ETAG": "51ce82b9-5", "FAKE_MD5_DL": "md5x"})
    assert rc == 0, out[-2000:]
    assert "md5-download" in log and "--version-id v1" in log
    assert "matched shared-key VersionId=v1 (ETag=md5x)" in out
    assert "update-application" in log


def test_own_key_multipart_etag_with_other_bytes_refuses(tmp_path):
    rc, out, log = _run_recipe(tmp_path, "fw-processor-own-key", _OWN_KEY_FLAGS, "RUNNING",
                               {**_NO_OBJ_VER, "FAKE_ETAG": "51ce82b9-5", "FAKE_MD5_DL": "someoneelse"})
    assert rc != 0 and "Could not determine rollback version" in out, out[-2000:]
    assert "update-application" not in log


def test_own_key_multipart_hash_failure_refuses(tmp_path):
    rc, out, log = _run_recipe(tmp_path, "fw-processor-own-key", _OWN_KEY_FLAGS, "RUNNING",
                               {**_NO_OBJ_VER, "FAKE_ETAG": "51ce82b9-5", "FAKE_MD5_FAIL": "1", "FAKE_MD5_DL": ""})
    assert rc != 0 and "Could not determine rollback version" in out, out[-2000:]
    assert "update-application" not in log


def test_own_key_single_part_etag_is_not_downloaded(tmp_path):
    rc, out, log = _run_recipe(tmp_path, "fw-processor-own-key", _OWN_KEY_FLAGS, "RUNNING",
                               {**_NO_OBJ_VER, "FAKE_ETAG": "md5x", "FAKE_MD5_DL": "nottheone"})
    assert rc == 0, out[-2000:]
    assert "md5-download" not in log
    assert "matched shared-key VersionId=v1 (ETag=md5x)" in out


_JARS_APP = {"FAKE_CUR_KEY": "jars/cms-telemetry-processor-1.0.0.zip"}


def test_shared_key_multipart_etag_verified_by_downloaded_md5(tmp_path):
    rc, out, log = _run_recipe(tmp_path, "fw-processor-shared-key", _SHARED_KEY_FLAGS, "RUNNING",
                               {**_JARS_APP, "FAKE_ETAG": "51ce82b9-5", "FAKE_MD5_DL": "md5x"})
    assert rc == 0, out[-2000:]
    assert "md5-download" in log and "MD5 verified: ETag=md5x matches CodeMD5=md5x" in out


def test_shared_key_multipart_etag_other_bytes_is_a_mismatch(tmp_path):
    rc, out, log = _run_recipe(tmp_path, "fw-processor-shared-key", _SHARED_KEY_FLAGS, "RUNNING",
                               {**_JARS_APP, "FAKE_ETAG": "51ce82b9-5", "FAKE_MD5_DL": "someoneelse"})
    assert rc != 0 and "MD5 mismatch" in out, out[-2000:]
    assert "update-application" not in log


def test_shared_key_multipart_hash_failure_refuses(tmp_path):
    rc, out, log = _run_recipe(tmp_path, "fw-processor-shared-key", _SHARED_KEY_FLAGS, "RUNNING",
                               {**_JARS_APP, "FAKE_ETAG": "51ce82b9-5", "FAKE_MD5_FAIL": "1"})
    assert rc != 0 and "could not hash" in out, out[-2000:]
    assert "update-application" not in log


def test_shared_key_own_key_rollback_does_not_download(tmp_path):
    """The own-key rollback skips the MD5 check (review p243 c5 C1), so a multipart ETag must not trigger a download
    whose failure would block the rollback."""
    rc, out, log = _run_recipe(tmp_path, "fw-processor-shared-key", _SHARED_KEY_FLAGS, "RUNNING",
                               {"FAKE_ETAG": "51ce82b9-5", "FAKE_MD5_FAIL": "1"})
    assert rc == 0 and "runs an own-key object" in out, out[-2000:]
    assert "md5-download" not in log
