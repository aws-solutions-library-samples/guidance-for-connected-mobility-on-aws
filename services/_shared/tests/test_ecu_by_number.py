"""Drift guard for `_shared.ecu_by_number.ECU_NAME_TO_NUM_STR`.

WHY THIS TEST EXISTS
--------------------
`services/_shared/ecu_by_number.py` carries a second copy of the ECU
name↔number relationship, whose first copy is `simulation_lambda._ECU_BY_NUMBER`
(simulation_lambda.py:1064).  The commands response handler needs the mapping to
turn a SOVD response's ECU **name** (`"ECU_ENGINE"`) into the `faultState.ecus`
key, which is a stringified ECU **number** (`"2"`), and it cannot import
`simulation_lambda` — that module is not in the commands Lambda bundle and its
directory is named `lambda`, a Python keyword.

That module's MAINTENANCE RULE says any addition to `_ECU_BY_NUMBER` must be
reflected in `ECU_NAME_TO_NUM_STR`, and suggested "add a companion test ... that
asserts ECU_NAME_TO_NUM_STR.keys() == {v['name'] for v in _ECU_BY_NUMBER.values()}".
Until this file existed, that rule had no executable form, and a rule with no
executable form is not a control.

WHAT DRIFT COSTS
----------------
An ECU present in `_ECU_BY_NUMBER` but missing from `ECU_NAME_TO_NUM_STR` makes
`_revoke_cleared_dtcs` resolve `None` for that ECU, so a clear on it revokes
nothing — `faultState` survives and `PresenceLoop.reconcile_fault_state()`
re-asserts the fault on the next idle tick.  That is precisely the defect class
spec `2026-09-29-dtc-clear-and-injection-truth-model` was written to close, so
letting it back in through an unguarded second copy would be self-defeating.

WHY THIS DOES NOT `pytest.skip` ON IMPORT FAILURE
-------------------------------------------------
DX20 (`deployment/scripts/tests/test_ecu_vocabulary_map.py`) skips when
`simulation_lambda` is not importable.  That is reasonable there — it also
compares against `realtime_telemetry_simulator`, which needs `python-can`.  Here
a skip would make the guard silently absent in exactly the environment that most
needs it (CI, a fresh clone).  DX20 demonstrates the module IS importable in this
repo with env stubs, so failure to import is itself a finding and is asserted,
not skipped.
"""
from __future__ import annotations

import importlib
import os
import sys

# --------------------------------------------------------------------------
# sys.path + env setup — mirrors deployment/scripts/tests/test_ecu_vocabulary_map.py's
# _load_lambda_ecu_by_number(), which is the established pattern for importing
# simulation_lambda from a test.
# --------------------------------------------------------------------------
_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_HERE, "..", "..", ".."))
_SIM_LAMBDA_DIR = os.path.join(_REPO_ROOT, "services", "simulation", "lambda")
_OEM1_ROOT = os.path.join(_REPO_ROOT, "services", "connectors", "oem1")
_SERVICES_ROOT = os.path.join(_REPO_ROOT, "services")

for _p in (_REPO_ROOT, _SERVICES_ROOT, _SIM_LAMBDA_DIR, _OEM1_ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)


def _load_lambda_ecu_by_number():
    """Import simulation_lambda._ECU_BY_NUMBER with the env stubs it needs."""
    for key, value in (
        ("ECS_CLUSTER", "test-cluster"),
        ("WORKER_TASK_DEF",
         "arn:aws:ecs:us-west-2:111111111111:task-definition/cms-test-worker:1"),
        ("WORKER_SUBNETS", "subnet-aaa,subnet-bbb"),
        ("WORKER_SECURITY_GROUP", "sg-zzz"),
        ("SIMULATIONS_TABLE", "cms-test-simulations"),
        ("DEPLOYMENT_STAGE", "test"),
        ("AWS_REGION", "us-west-2"),
        ("AWS_DEFAULT_REGION", "us-west-2"),
        ("FWE_TASK_DEF", "cms-test-fwe-agent"),
        ("FWE_SIM_TASK_DEF", "cms-test-fwe-simulator"),
    ):
        os.environ.setdefault(key, value)

    sl = importlib.import_module("simulation_lambda")
    return sl._ECU_BY_NUMBER  # type: ignore[attr-defined]


def test_shared_map_is_not_vacuous() -> None:
    """Positive control: the shared map is populated.

    Without this, every comparison below would pass against an emptied
    ECU_NAME_TO_NUM_STR paired with an unimportable source map.
    """
    from _shared.ecu_by_number import ECU_NAME_TO_NUM_STR

    assert len(ECU_NAME_TO_NUM_STR) == 9, (
        f"ECU_NAME_TO_NUM_STR must carry all 9 diagnostic ECUs; got "
        f"{len(ECU_NAME_TO_NUM_STR)}: {sorted(ECU_NAME_TO_NUM_STR)}"
    )
    assert all(v.isdigit() for v in ECU_NAME_TO_NUM_STR.values()), (
        "every value must be a stringified ECU number, matching the "
        "faultState.ecus key shape written by simulation_lambda._set_faults; got "
        f"{ECU_NAME_TO_NUM_STR!r}"
    )


def test_source_map_is_importable() -> None:
    """Asserted rather than skipped — see this module's docstring."""
    lambda_map = _load_lambda_ecu_by_number()
    assert lambda_map, (
        "simulation_lambda._ECU_BY_NUMBER could not be imported or is empty. "
        "This guard compares the shared copy against it; without the source map "
        "the comparison below is vacuous, so this is a failure, not a skip."
    )


def test_shared_map_names_agree_with_ecu_by_number() -> None:
    """The two copies carry the same ECU names — no additions, no omissions."""
    from _shared.ecu_by_number import ECU_NAME_TO_NUM_STR

    lambda_map = _load_lambda_ecu_by_number()
    source_names = {entry["name"] for entry in lambda_map.values()}
    shared_names = set(ECU_NAME_TO_NUM_STR)

    missing_from_shared = source_names - shared_names
    extra_in_shared = shared_names - source_names

    assert not missing_from_shared, (
        "ECU present in simulation_lambda._ECU_BY_NUMBER but MISSING from "
        f"_shared.ecu_by_number.ECU_NAME_TO_NUM_STR: {sorted(missing_from_shared)}. "
        "A clear on that ECU would resolve None and silently revoke nothing — the "
        "defect class spec 2026-09-29-dtc-clear-and-injection-truth-model closes."
    )
    assert not extra_in_shared, (
        "ECU in _shared.ecu_by_number.ECU_NAME_TO_NUM_STR that does not exist in "
        f"simulation_lambda._ECU_BY_NUMBER: {sorted(extra_in_shared)}. "
        "The shared map would resolve a faultState key no vehicle ever writes."
    )


def test_shared_map_numbers_agree_with_ecu_by_number() -> None:
    """Agreeing on names is not enough — the numbers must match too.

    A names-only check passes when ECU_ENGINE is mapped to "9" instead of "2",
    which would revoke the wrong ECU's faults: worse than revoking none.
    """
    from _shared.ecu_by_number import ECU_NAME_TO_NUM_STR

    lambda_map = _load_lambda_ecu_by_number()
    expected = {entry["name"]: str(num) for num, entry in lambda_map.items()}

    mismatches = {
        name: (ECU_NAME_TO_NUM_STR[name], expected[name])
        for name in expected
        if name in ECU_NAME_TO_NUM_STR
        and ECU_NAME_TO_NUM_STR[name] != expected[name]
    }

    assert not mismatches, (
        "ECU name→number disagreement between _shared.ecu_by_number and "
        f"simulation_lambda._ECU_BY_NUMBER (name: shared vs source): {mismatches}. "
        "A wrong number revokes a different ECU's faults than the one the "
        "operator cleared."
    )
