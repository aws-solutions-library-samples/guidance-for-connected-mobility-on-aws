"""Pin the premise behind having no live sidecar-upload test.

Lives OUTSIDE test_sovd_e2e.py deliberately: that module carries a file-level
`pytestmark` skipping everything unless INTEGRATION=1 and STAGE=staging, which would
have skipped this too — and a guard that never runs is not a guard.

This replaces a previous `xfail(strict=True)` on the live test. Review Cycle 5 (W3)
noted that pytest RUNS an xfail body, so every execution made two
`update_function_configuration` calls plus waiters against the live staging Lambda,
drained the vehicle's CAN budget, and left command rows behind — for a test that
cannot pass. This gets the identical XPASS-red signal offline, in milliseconds, with
no AWS calls and no side effects.

Context for why the override is not being built: decisions.md § FG12.
"""
from __future__ import annotations


def test_force_s3_override_is_still_unimplemented():
    """Pin the premise behind not having a live sidecar-upload test.

    Runs offline, in milliseconds, with no AWS calls. If this fails, someone
    implemented the override and `test_sovd_e2e_handler_stores_s3_key_not_presigned_url`
    should be joined by a real sidecar-side upload test.
    """
    import pathlib
    root = pathlib.Path(__file__).resolve().parents[3]
    cloud = (root / "services/commands/commands_lambda.py").read_text()
    sidecar = (root / "services/simulation/realtime_telemetry_simulator.py").read_text()

    assert "SOVD_FORCE_S3_UPLOAD" not in cloud, (
        "commands_lambda.py now reads SOVD_FORCE_S3_UPLOAD. The force-S3 override "
        "appears to be implemented cloud-side — write the live sidecar-upload test "
        "and delete this assertion."
    )
    assert "force_large_response" not in sidecar, (
        "realtime_telemetry_simulator.py now honours force_large_response. The "
        "override appears implemented sidecar-side — write the live upload test and "
        "delete this assertion."
    )
    # Positive control: both files must actually have been read, or the two absence
    # assertions above are vacuously true and this test guards nothing.
    assert "SOVD_RESPONSES_BUCKET" in sidecar, (
        "sanity: the sidecar source should mention SOVD_RESPONSES_BUCKET. If not, "
        "this test is reading the wrong file and its absence checks prove nothing."
    )
