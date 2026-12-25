# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""``CmsPlatform.extension`` and ``CmsPlatform.core_value`` against the platform-context file
(spec 2026-12-17-platform-core-modules, D7 "Presence is decided at synth", interfaces.md).

The context file is ``<context_dir>/platform-context.<stage>.<region>.json``:
``{"stage", "region", "readAt", "contractVersion", "keys": {name: value | null}}``; ``null`` means
``ParameterNotFound``. A ``StringList`` key is a JSON list of strings. A name missing from ``keys`` (not ``null``) is
refused, as is a name the contract doesn't declare and a ``readAt`` more than 5 minutes in the future. Refusals raise ``PlatformContextError``. A refusal may happen in ``from_stage`` or in the
read, so refusal tests wrap both.
"""
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SHARED = REPO / "shared"
sys.path.insert(0, str(SHARED / "python"))

STAGE = "test"
REGION = "us-west-2"
READY = "modules/sdv/segments/ready"
ASSIGNMENTS = "modules/sdv/segments/assignments-table"
SEGMENTS = "modules/sdv/segments/segments-table"
AUDIT = "modules/sdv/segments/audit-table"
TABLE_KEYS = (ASSIGNMENTS, SEGMENTS, AUDIT)
CORE_KEYS = {"mqtt/topic-schemes": ["cms"], "signal-extension-branch": "CMS"}
FUTURE_TOLERANCE = timedelta(minutes=5)


def require_shared() -> None:
    if not (SHARED / "python").is_dir():
        pytest.fail("shared/ submodule not initialised: run make init")


def load_cp():
    require_shared()
    try:
        import cms_platform as module
    except ImportError as exc:
        pytest.fail(f"shared/python/cms_platform does not import: {exc}")
    return module


def _stack():
    from aws_cdk import App, Environment, Stack

    return Stack(App(), "ExtensionTest", env=Environment(account="123456789012", region=REGION))


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _keys(**overrides) -> dict:
    """Every declared key absent, synth-time core keys present, then ``overrides`` (name -> value or None)."""
    keys = {READY: None, ASSIGNMENTS: None, SEGMENTS: None, AUDIT: None, **CORE_KEYS}
    keys.update(overrides)
    return keys


def _installed() -> dict:
    return {
        ASSIGNMENTS: "cms-test-sdv-assignments",
        SEGMENTS: "cms-test-sdv-segments",
        AUDIT: "cms-test-sdv-audit",
        READY: "cms-test-sdv-assignments",
    }


def _write(cp, context_dir: Path, keys: dict, *, stage=STAGE, region=REGION, read_at=None,
           file_stage=STAGE, file_region=REGION) -> Path:
    """Write a context file at the path for (file_stage, file_region) whose body says (stage, region)."""
    path = Path(cp.context_file_path(context_dir, file_stage, file_region))
    path.parent.mkdir(parents=True, exist_ok=True)
    body = {
        "stage": stage,
        "region": region,
        "readAt": _iso(read_at or datetime.now(timezone.utc)),
        "contractVersion": "1.0.0",
        "keys": keys,
    }
    path.write_text(json.dumps(body))
    return path


def _platform(cp, context_dir):
    return cp.CmsPlatform.from_stage(_stack(), STAGE, region=REGION, context_dir=context_dir)


def test_context_file_path(tmp_path):
    cp = load_cp()
    assert Path(cp.context_file_path(tmp_path, STAGE, REGION)) == tmp_path / f"platform-context.{STAGE}.{REGION}.json"


def test_context_max_age_is_one_hour():
    cp = load_cp()
    assert cp.CONTEXT_MAX_AGE_SECONDS == 3600


@pytest.mark.parametrize("name", [READY, ASSIGNMENTS])
def test_absent_key_is_none(tmp_path, name):
    cp = load_cp()
    _write(cp, tmp_path, _keys())
    assert _platform(cp, tmp_path).extension(name) is None


def test_present_key_is_its_value(tmp_path):
    cp = load_cp()
    _write(cp, tmp_path, _keys(**{ASSIGNMENTS: "cms-test-sdv-assignments"}))
    assert _platform(cp, tmp_path).extension(ASSIGNMENTS) == "cms-test-sdv-assignments"


def test_ready_without_any_table_key_is_not_installed(tmp_path):
    cp = load_cp()
    _write(cp, tmp_path, _keys(**{READY: "cms-test-sdv-assignments"}))
    assert _platform(cp, tmp_path).extension(READY) is None


@pytest.mark.parametrize("missing", TABLE_KEYS)
def test_ready_with_one_table_key_missing_is_not_installed(tmp_path, missing):
    cp = load_cp()
    _write(cp, tmp_path, _keys(**{**_installed(), missing: None}))
    assert _platform(cp, tmp_path).extension(READY) is None


def test_ready_naming_another_table_is_not_installed(tmp_path):
    cp = load_cp()
    _write(cp, tmp_path, _keys(**{**_installed(), READY: "cms-test-sdv-assignments-old"}))
    assert _platform(cp, tmp_path).extension(READY) is None


def test_ready_with_all_keys_and_matching_value_is_ready(tmp_path):
    cp = load_cp()
    _write(cp, tmp_path, _keys(**_installed()))
    assert _platform(cp, tmp_path).extension(READY) == "cms-test-sdv-assignments"


def test_present_core_key_is_its_value(tmp_path):
    cp = load_cp()
    _write(cp, tmp_path, _keys())
    assert _platform(cp, tmp_path).core_value("signal-extension-branch") == "CMS"


def test_string_list_core_key_is_a_list_of_strings(tmp_path):
    cp = load_cp()
    _write(cp, tmp_path, _keys(**{"mqtt/topic-schemes": ["cms", "fwe"]}))
    value = _platform(cp, tmp_path).core_value("mqtt/topic-schemes")
    assert value == ["cms", "fwe"], value
    assert isinstance(value, list) and all(isinstance(v, str) for v in value), value


@pytest.mark.parametrize("name", sorted(CORE_KEYS))
def test_core_key_missing_from_the_file_is_refused(tmp_path, name):
    cp = load_cp()
    keys = _keys()
    del keys[name]
    _write(cp, tmp_path, keys)
    with pytest.raises(cp.PlatformContextError):
        _platform(cp, tmp_path).core_value(name)


@pytest.mark.parametrize("name", [READY, ASSIGNMENTS])
def test_extension_key_missing_from_the_file_is_refused(tmp_path, name):
    cp = load_cp()
    keys = _keys(**_installed())
    del keys[name]
    _write(cp, tmp_path, keys)
    with pytest.raises(cp.PlatformContextError):
        _platform(cp, tmp_path).extension(name)


@pytest.mark.parametrize("name", ["modules/sdv/segments/unknown-table", "modules/other/area/name", "auth/user-pool-id"])
def test_undeclared_extension_name_is_refused(tmp_path, name):
    cp = load_cp()
    # Present in the file, so only the contract can refuse it.
    _write(cp, tmp_path, _keys(**_installed(), **{name: "cms-test-x"}))
    with pytest.raises(cp.PlatformContextError):
        _platform(cp, tmp_path).extension(name)


def test_read_at_in_the_future_is_refused(tmp_path):
    cp = load_cp()
    future = datetime.now(timezone.utc) + FUTURE_TOLERANCE + timedelta(minutes=2)
    _write(cp, tmp_path, _keys(**_installed()), read_at=future)
    with pytest.raises(cp.PlatformContextError):
        _platform(cp, tmp_path).extension(READY)


@pytest.mark.parametrize("name", sorted(CORE_KEYS))
def test_absent_synth_time_core_key_is_refused(tmp_path, name):
    cp = load_cp()
    _write(cp, tmp_path, _keys(**{name: None}))
    with pytest.raises(cp.PlatformContextError):
        _platform(cp, tmp_path).core_value(name)


def test_missing_file_is_refused(tmp_path):
    cp = load_cp()
    with pytest.raises(cp.PlatformContextError):
        _platform(cp, tmp_path).extension(READY)


def test_stale_file_is_refused(tmp_path):
    cp = load_cp()
    stale = datetime.now(timezone.utc) - timedelta(seconds=cp.CONTEXT_MAX_AGE_SECONDS + 60)
    _write(cp, tmp_path, _keys(**_installed()), read_at=stale)
    with pytest.raises(cp.PlatformContextError):
        _platform(cp, tmp_path).extension(READY)


def test_file_within_max_age_is_read(tmp_path):
    cp = load_cp()
    recent = datetime.now(timezone.utc) - timedelta(seconds=cp.CONTEXT_MAX_AGE_SECONDS - 120)
    _write(cp, tmp_path, _keys(**_installed()), read_at=recent)
    assert _platform(cp, tmp_path).extension(READY) == "cms-test-sdv-assignments"


def test_file_for_other_stage_is_refused(tmp_path):
    cp = load_cp()
    _write(cp, tmp_path, _keys(**_installed()), stage="prod")
    with pytest.raises(cp.PlatformContextError):
        _platform(cp, tmp_path).extension(READY)


def test_file_for_other_region_is_refused(tmp_path):
    cp = load_cp()
    _write(cp, tmp_path, _keys(**_installed()), region="us-east-1")
    with pytest.raises(cp.PlatformContextError):
        _platform(cp, tmp_path).extension(READY)


def test_only_other_region_file_present_is_refused(tmp_path):
    cp = load_cp()
    _write(cp, tmp_path, _keys(**_installed()), region="us-east-1", file_region="us-east-1")
    with pytest.raises(cp.PlatformContextError):
        _platform(cp, tmp_path).extension(READY)


def test_extension_context_needs_no_file_and_marks_the_stack(tmp_path):
    cp = load_cp()
    from aws_cdk.assertions import Template

    stack = _stack()
    platform = cp.CmsPlatform.from_stage(
        stack, STAGE, region=REGION, extension_context=_keys(**_installed()), context_dir=tmp_path / "absent"
    )
    assert platform.extension(READY) == "cms-test-sdv-assignments"
    assert platform.core_value("signal-extension-branch") == "CMS"
    metadata = Template.from_stack(stack).to_json().get("Metadata", {})
    assert metadata.get("cms:platformContext") == "test", metadata


def test_stack_built_from_file_is_not_marked_test(tmp_path):
    cp = load_cp()
    from aws_cdk.assertions import Template

    _write(cp, tmp_path, _keys(**_installed()))
    stack = _stack()
    platform = cp.CmsPlatform.from_stage(stack, STAGE, region=REGION, context_dir=tmp_path)
    assert platform.extension(READY) == "cms-test-sdv-assignments"
    metadata = Template.from_stack(stack).to_json().get("Metadata", {})
    assert "cms:platformContext" not in metadata, metadata
