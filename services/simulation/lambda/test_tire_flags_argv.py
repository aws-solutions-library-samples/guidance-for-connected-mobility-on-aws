"""W4: tire scenario flags reach the fwe-simulator task argv (spec 2026-12-08-critical-events-engine).

The three flags ``tire_fast_leak``, ``tire_gradual_leak``, ``tire_overheat`` are listed in
``_ARGV_ONLY_START_FLAGS``, which routes a fresh single-car run away from the new agent sidecar
and onto the old two-task launch (a separate fwe-simulator ECS task whose command vector is the
``args`` list built by _start).  After W4 the argv builder maps them like the five ``force_*``
flags: ``flag.replace('_', '-')`` → ``--tire-fast-leak`` / ``--tire-gradual-leak`` /
``--tire-overheat``.  These flags do NOT travel via the sidecar path and do NOT use a trip
intent; they ride the argv of the separate simulator task.  That is what ``_ARGV_ONLY_START_FLAGS``
is designed for: flags a trip intent cannot carry.

Mutation M-W4: drop one mapping (e.g. remove ``"tire_fast_leak"`` from the builder loop) →
``test_tire_fast_leak_in_argv`` fails because ``--tire-fast-leak`` is absent from the simulator
command.

Run from services/simulation/lambda:
    ../../../deployment/.venv/bin/python -m pytest -q test_tire_flags_argv.py
"""
from __future__ import annotations

import pytest
import test_start_home_location as hl

sl = hl.sl
RUN = hl.RUN
VEHICLE_ID = hl.VEHICLE_ID


def _wire(monkeypatch):
    ecs, vehicles, locs, writes = hl._wire(monkeypatch, vehicle=hl._vehicle())
    monkeypatch.setattr(sl, "_resolve_assigned_driver", lambda vehicle_id: None)
    monkeypatch.setattr(sl, "_suspend_uds_campaigns_for_sim", lambda sid: None)
    return ecs, writes


def _sim_argv(ecs) -> list[str]:
    """Command of the fwe-simulator container from the last run_task call that has one."""
    for call in reversed(ecs.run_task.call_args_list):
        for override in call.kwargs["overrides"]["containerOverrides"]:
            if override.get("name") == "fwe-simulator":
                return list(override["command"])
    raise AssertionError(f"No fwe-simulator task in run_task calls: {ecs.run_task.call_args_list}")


@pytest.mark.parametrize("flag,cli_arg", [
    ("tire_fast_leak",    "--tire-fast-leak"),
    ("tire_gradual_leak", "--tire-gradual-leak"),
    ("tire_overheat",     "--tire-overheat"),
])
def test_tire_flag_builds_argv_with_cli_flag(monkeypatch, flag, cli_arg):
    """A /start with one of the three tire scenario flags includes the matching CLI flag
    in the fwe-simulator task command (W4).

    Mutation M-W4: remove ``flag`` from the builder loop in _start →
    ``cli_arg`` is absent from the simulator argv → this test fails.
    """
    ecs, _ = _wire(monkeypatch)
    resp = sl._start(dict(RUN, **{flag: True}))
    assert resp["statusCode"] == 200, resp
    argv = _sim_argv(ecs)
    assert cli_arg in argv, (
        f"W4: /start with {flag}=True must build argv containing {cli_arg!r}; "
        f"got argv={argv}"
    )
