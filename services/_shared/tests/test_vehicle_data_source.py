"""Tests for ``_shared.vehicle_data_source.classify_vehicle_data_source``.

WHY THESE TESTS EXIST
---------------------
Three mutations are verified here (per spec Fix Group 15 task 15.1 Constraints):

(a) drop ``cloud-oem1`` from the cloud set → a vehicle with ``dataSource:
    'cloud-oem1'`` must NOT become clearable (test seeds ``cloud-oem1``, not
    ``cloud-telemetry``, so the guard is non-vacuous).

(b) make the exception path return ``'vehicle-telemetry'`` → the throttle-open
    scenario is covered in ``test_sovd_send.py``, where the exception is injected
    at the Lambda-handler level; the shared helper itself has no exception path.

(c) make an absent ``dataSource`` default to ``'vehicle-telemetry'`` → the
    fail-closed test ``test_absent_no_oem_source_returns_none`` must fail.

DRIFT GUARD
-----------
``test_cloud_sets_agree_with_main_api`` and ``test_vehicle_sets_agree_with_main_api``
ensure this module's closed sets stay in sync with the inlined copy in
``modules/cms_ui/source/handlers/main_api/index.py`` (``_is_cloud_telemetry`` and
``_VALID_DATA_SOURCES``).  Duplicating the predicate was chosen over importing from
a 6,500-line Lambda handler; this guard enforces the duplicate stays honest.

WHY THIS DOES NOT ``pytest.skip`` ON IMPORT FAILURE
----------------------------------------------------
Same reasoning as ``test_ecu_prefix_drift.py``: a skip silently removes the guard in
exactly the environment that most needs it (CI, fresh clone).  Import failure is
itself a finding and is asserted, not skipped.
"""
from __future__ import annotations

import importlib
import os
import re
import sys

# ---------------------------------------------------------------------------
# sys.path: bring in the _shared package from the services root
# ---------------------------------------------------------------------------
_HERE = os.path.dirname(os.path.abspath(__file__))
_SERVICES_ROOT = os.path.abspath(os.path.join(_HERE, "..", ".."))
_REPO_ROOT = os.path.abspath(os.path.join(_SERVICES_ROOT, ".."))
_MAIN_API_DIR = os.path.join(_REPO_ROOT, "modules", "cms_ui", "source", "handlers", "main_api")

for _p in (_SERVICES_ROOT, _REPO_ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from _shared.vehicle_data_source import (  # noqa: E402 — after sys.path setup
    CLOUD_DATA_SOURCES,
    VEHICLE_DATA_SOURCES,
    classify_vehicle_data_source,
)


# ---------------------------------------------------------------------------
# Unit tests for classify_vehicle_data_source
# ---------------------------------------------------------------------------

def test_cloud_telemetry_returns_cloud() -> None:
    """``dataSource: 'cloud-telemetry'`` → ``'cloud'``."""
    assert classify_vehicle_data_source({"vehicleId": "V1", "dataSource": "cloud-telemetry"}) == "cloud"


def test_cloud_oem1_returns_cloud() -> None:
    """``dataSource: 'cloud-oem1'`` → ``'cloud'``.

    MUTATION (a): if ``cloud-oem1`` is dropped from ``CLOUD_DATA_SOURCES``, the
    helper returns ``None`` (unrecognised), the gate refuses with
    "could not determine" instead of "OEM feed", and the assertion in
    ``test_clear_dtcs_rejected_for_cloud_oem1_vehicle`` (test_sovd_send.py) fails
    because the error no longer names the OEM feed.

    Seeds ``cloud-oem1`` (NOT ``cloud-telemetry``) so that the test proves
    ``cloud-oem1`` is in the set, not just that the set is non-empty.
    """
    assert classify_vehicle_data_source({"vehicleId": "V1", "dataSource": "cloud-oem1"}) == "cloud"


def test_vehicle_telemetry_returns_vehicle() -> None:
    """``dataSource: 'vehicle-telemetry'`` → ``'vehicle'``."""
    assert classify_vehicle_data_source({"vehicleId": "V1", "dataSource": "vehicle-telemetry"}) == "vehicle"


def test_onboard_fwe_returns_vehicle() -> None:
    """``dataSource: 'onboard-fwe'`` → ``'vehicle'``."""
    assert classify_vehicle_data_source({"vehicleId": "V1", "dataSource": "onboard-fwe"}) == "vehicle"


def test_absent_with_oem1_returns_cloud() -> None:
    """Absent ``dataSource`` + ``oem_source == 'oem1'`` → ``'cloud'`` (dual-read).

    Legacy OEM1 vehicles enrolled before the ``dataSource`` field was added carry
    only an ``oem_source`` attribute.  The dual-read fallback classifies them as
    cloud so they cannot receive an attested clear.

    Seeds ``oem_source: 'oem1'`` (NOT ``dataSource: 'cloud-telemetry'``) so the
    dual-read path is exercised, not the primary path.
    """
    item = {"vehicleId": "V1", "oem_source": "oem1"}
    assert classify_vehicle_data_source(item) == "cloud"


def test_absent_no_oem_source_returns_none() -> None:
    """Absent ``dataSource`` with no ``oem_source`` hint → ``None`` (fail closed).

    MUTATION (c): if the function is changed to return ``'vehicle'`` for absent
    ``dataSource``, ``test_clear_dtcs_refused_when_data_source_absent``
    (test_sovd_send.py) will fail because the Lambda handler would return 200
    instead of the expected 400.
    """
    assert classify_vehicle_data_source({"vehicleId": "V1"}) is None


def test_unrecognised_data_source_returns_none() -> None:
    """An unrecognised ``dataSource`` value → ``None`` (fail closed)."""
    assert classify_vehicle_data_source({"vehicleId": "V1", "dataSource": "legacy-unknown"}) is None


def test_empty_item_returns_none() -> None:
    """Empty vehicle item → ``None`` (fail closed, no attributes to read)."""
    assert classify_vehicle_data_source({}) is None


def test_cloud_set_is_not_vacuous() -> None:
    """Positive control: ``CLOUD_DATA_SOURCES`` is non-empty (guards against an empty set)."""
    assert len(CLOUD_DATA_SOURCES) >= 2, (
        f"CLOUD_DATA_SOURCES must contain at least 'cloud-telemetry' and 'cloud-oem1'; "
        f"got {CLOUD_DATA_SOURCES!r}"
    )


def test_vehicle_set_is_not_vacuous() -> None:
    """Positive control: ``VEHICLE_DATA_SOURCES`` is non-empty."""
    assert len(VEHICLE_DATA_SOURCES) >= 2, (
        f"VEHICLE_DATA_SOURCES must contain at least 'vehicle-telemetry' and 'onboard-fwe'; "
        f"got {VEHICLE_DATA_SOURCES!r}"
    )


# ---------------------------------------------------------------------------
# Drift guard — ensure this module's sets agree with main_api/index.py
# ---------------------------------------------------------------------------

_MAIN_API_FILE = os.path.join(_MAIN_API_DIR, "index.py")


def _extract_main_api_is_cloud_telemetry_set() -> frozenset[str]:
    """Parse the cloud set from ``_is_cloud_telemetry`` in main_api/index.py.

    The function has the predictable shape:
        def _is_cloud_telemetry(data_source: str) -> bool:
            return data_source in {'cloud-telemetry', 'cloud-oem1'}

    We extract the literal set via regex rather than importing the 6,500-line
    file (which would pull in all its side-effecting module-level code).
    """
    assert os.path.exists(_MAIN_API_FILE), (
        f"main_api/index.py not found at {_MAIN_API_FILE}. "
        "This drift guard compares the cloud set against this file; "
        "without it the comparison is vacuous, so this is a failure."
    )
    text = open(_MAIN_API_FILE).read()
    # Match:  return data_source in {'...', '...'}
    m = re.search(r"def _is_cloud_telemetry[^}]+\{([^}]+)\}", text, re.DOTALL)
    assert m, (
        f"Could not find _is_cloud_telemetry's literal set in {_MAIN_API_FILE}. "
        "The function signature must have changed — update this parser."
    )
    block = m.group(1)
    values = re.findall(r"'([^']+)'", block)
    return frozenset(values)


def _extract_main_api_valid_data_sources() -> frozenset[str]:
    """Parse ``_VALID_DATA_SOURCES`` from main_api/index.py.

    The constant has the shape:
        _VALID_DATA_SOURCES = frozenset({
            'vehicle-telemetry', 'cloud-telemetry',
            'onboard-fwe', 'cloud-oem1',
        })
    """
    assert os.path.exists(_MAIN_API_FILE), (
        f"main_api/index.py not found at {_MAIN_API_FILE}. "
        "This drift guard cannot run without it."
    )
    text = open(_MAIN_API_FILE).read()
    # Match:  _VALID_DATA_SOURCES = frozenset({  ...  })
    m = re.search(r"_VALID_DATA_SOURCES\s*=\s*frozenset\(\{([^}]+)\}\)", text, re.DOTALL)
    assert m, (
        f"Could not find _VALID_DATA_SOURCES in {_MAIN_API_FILE}. "
        "The variable must have been renamed or its shape changed — update this parser."
    )
    block = m.group(1)
    values = re.findall(r"'([^']+)'", block)
    return frozenset(values)


def test_cloud_sets_agree_with_main_api() -> None:
    """``CLOUD_DATA_SOURCES`` must equal ``_is_cloud_telemetry``'s set in main_api/index.py.

    Both copies must classify the same values as cloud. A disagreement means a
    vehicle that looks cloud to one caller looks vehicle to another — the attested
    clear gate is bypassed or wrongly applied depending on which caller runs.
    """
    main_api_cloud = _extract_main_api_is_cloud_telemetry_set()
    assert main_api_cloud, (
        "_is_cloud_telemetry set in main_api is empty — parser failure, "
        "or the function has changed shape. This comparison would be vacuous."
    )
    assert CLOUD_DATA_SOURCES == main_api_cloud, (
        f"CLOUD_DATA_SOURCES in vehicle_data_source.py disagrees with "
        f"_is_cloud_telemetry in main_api/index.py.\n"
        f"  vehicle_data_source.py: {sorted(CLOUD_DATA_SOURCES)}\n"
        f"  main_api/index.py:      {sorted(main_api_cloud)}\n"
        "Update the lagging copy."
    )


def test_vehicle_sets_agree_with_main_api_valid_sources() -> None:
    """The union of ``CLOUD_DATA_SOURCES`` and ``VEHICLE_DATA_SOURCES`` must equal
    ``_VALID_DATA_SOURCES`` in main_api/index.py.

    ``_VALID_DATA_SOURCES`` is the closed enum both files share. If a value is valid
    there but absent from both local sets, the shared helper returns ``None`` for a
    legitimately enrolled vehicle and the clear gate refuses it.
    """
    main_api_all = _extract_main_api_valid_data_sources()
    assert main_api_all, (
        "_VALID_DATA_SOURCES in main_api is empty — parser failure. "
        "This comparison would be vacuous."
    )
    local_all = CLOUD_DATA_SOURCES | VEHICLE_DATA_SOURCES
    assert local_all == main_api_all, (
        f"Union of CLOUD_DATA_SOURCES and VEHICLE_DATA_SOURCES in vehicle_data_source.py "
        f"disagrees with _VALID_DATA_SOURCES in main_api/index.py.\n"
        f"  local union:         {sorted(local_all)}\n"
        f"  main_api/_VALID:     {sorted(main_api_all)}\n"
        "Update the lagging copy."
    )
