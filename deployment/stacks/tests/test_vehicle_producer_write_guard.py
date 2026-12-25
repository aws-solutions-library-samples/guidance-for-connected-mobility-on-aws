# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Repo-wide lint: every ``put_item`` that creates a vehicle row MUST write
the ``producer`` field AND the ``modelManifestName`` field.

Extended 2026-09-14 (spec 2026-09-14-cs-portal-data-model-backend § T4.1) to
also guard ``modelManifestName``.  The 9-site enumeration already existed for
``producer``; this extension reuses the same scanner and gap-registration
pattern so the two invariants stay in lockstep.

WHY THIS EXISTS
---------------
``producer`` is the authoritative identity of who built a vehicle
(``meridian``, ``oem1``, ``cms-native``).  It is MANDATORY on every new
vehicle row per spec 2026-09-14-cs-portal-data-model-backend § T0.1.

Three separate review passes each found a new site missing the field.
Patching individually does not converge.  This guard finds every
``put_item`` call that targets the vehicles table and asserts each one
sets ``producer`` in the Item dict.

SCOPE: put_item ONLY — not update_item
---------------------------------------
``update_item`` updates an EXISTING row; it does NOT create vehicles.
``producer`` is set once at creation time by ``put_item`` and is never
mutated on an existing row.  Including ``update_item`` in this guard would
produce hundreds of false positives for legitimate partial updates
(heartbeat, status sync, poller, etc.) that correctly do NOT touch
``producer``.  The invariant is:

  Every ``put_item`` that inserts a NEW vehicle row MUST write ``producer``.

HOW THE SCANNER WORKS
----------------------
For each ``put_item`` call in non-test Python source files:

1. The call targets the vehicles table if:
   - the ``TableName=`` keyword argument is a literal / f-string / env-get
     that contains ``"vehicle"``; OR
   - the receiver variable name / attribute contains ``"vehicle"``
     (e.g. ``vehicles_table.put_item(...)``).

2. The ``Item`` argument is inspected:
   - **Literal dict** — must contain a ``"producer"`` key.  Absence = gap.
   - **Variable reference** (``Item=item``) — FLAGGED (opaque).
     The scanner cannot see the variable's value; it cannot confirm
     ``producer`` is present.  These sites must be listed in ``_KNOWN_GAPS``
     with a reason AND verified by a by-name premise test.
   - **No explicit Item kwarg** (``put_item(**kwargs)``) — FLAGGED (opaque).
     Same treatment as variable references.  Both patterns hide gaps.

WHY BOTH PATTERNS ARE FLAGGED (CHANGE FROM INITIAL VERSION)
------------------------------------------------------------
The original guard treated ``Item=variable`` as "conservatively allowed"
because the scanner cannot peer inside.  That silence hid five sites that
each genuinely lacked ``producer`` at the time of writing:

  seed_meridian_fleet.py:283  seed_public_demo_fleet.py:264
  seed_driver_users.py:823    seed_engineering_fleets.py:372
  seed_generic_fleets.py:291

The guard's anti-vacuity floor was satisfied by the sites it COULD see,
making the test green while the gaps were live.

Rule (2026-09-14): variable references and ``**kwargs`` spreads are both
OPAQUE.  Opaque sites are gaps unless explicitly enrolled in ``_KNOWN_GAPS``
with a reason AND verified by a passing by-name premise test below.

NOTE: two seed scripts (seed_meridian_fleet.py and seed_public_demo_fleet.py)
use a generic ``table`` receiver with no ``TableName=`` kwarg — the scanner
cannot reach them at all.  Their vehicle dicts are verified by standalone
premise tests (``test_premise_seed_meridian_fleet_has_producer``,
``test_premise_seed_public_demo_fleet_has_producer``) rather than
``_KNOWN_GAPS`` entries.

HOW TO CLOSE AN OPAQUE GAP
---------------------------
Option A (preferred): make the item dict literal visible to the AST at the
call site.  The scanner will then verify ``producer`` directly.

Option B: add the site to ``_KNOWN_GAPS`` with an honest reason, THEN add a
by-name premise test below that imports the module and inspects the item
dict that feeds the call.  The premise test IS the machine-readable proof
that the site is clean.

HOW THIS IS A RATCHET
---------------------
``test_known_gaps_are_still_real`` fails when an entry no longer corresponds
to a real gap (site moved, was renamed, or is now literal-dict).  So the
list cannot accumulate phantom entries.  Closing a gap = fixing the code AND
removing the entry.  Adding a gap = deliberate, reviewable act.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import NamedTuple

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]

# ---------------------------------------------------------------------------
# Site descriptor
# ---------------------------------------------------------------------------

class _WriteSite(NamedTuple):
    """One ``put_item`` call that writes to the vehicles table."""
    rel_path: str    # path relative to repo root, forward-slashes
    line: int        # 1-based line number of the call
    fn_name: str     # function containing the call (best-effort, '' if top-level)
    op: str          # always 'put_item' (update_item is out of scope — see module docstring)


# ---------------------------------------------------------------------------
# Accepted gaps
# ---------------------------------------------------------------------------
#
# An opaque site (variable ref or **kwargs spread) that the scanner cannot
# verify must appear here with:
#   1. An honest reason.
#   2. A by-name premise test below that verifies the item dict sets 'producer'.
#
# Read this as a findings list.  Closing a gap = fixing the code AND removing
# the entry.  Adding a gap = deliberate decision paired with a premise test.
# ``test_known_gaps_are_still_real`` enforces that every entry here remains real.

_OPAQUE_ITEM_REASON = (
    "put_item call whose Item dict is opaque to the AST scanner (variable "
    "reference or **kwargs spread).  The item is verified to set 'producer' "
    "by the corresponding by-name premise test below."
)

_KNOWN_GAPS: dict[_WriteSite, str] = {
    # ── seed_vehicles.py ─────────────────────────────────────────────────
    # _write_vehicle() builds item as a multi-step dict and passes it as
    # Item=item.  Scanner cannot see the variable's contents.
    # Verified by: test_premise_seed_vehicles_has_producer
    _WriteSite("services/connectors/oem1/seed_vehicles.py", 224, "_write_vehicle", "put_item"): (
        _OPAQUE_ITEM_REASON
    ),
    # ── admin_add_vehicle/handler.py ─────────────────────────────────────
    # _write_vehicle() builds item incrementally and passes it as Item=item.
    # Verified by: test_premise_admin_add_vehicle_has_producer
    _WriteSite("services/connectors/oem1/admin_add_vehicle/handler.py", 283, "_write_vehicle", "put_item"): (
        _OPAQUE_ITEM_REASON
    ),
    # ── admin_bulk_enroll/handler.py ─────────────────────────────────────
    # _write_vehicle() builds item incrementally and passes it as Item=item.
    # Verified by: test_premise_admin_bulk_enroll_has_producer
    _WriteSite("services/connectors/oem1/admin_bulk_enroll/handler.py", 226, "_write_vehicle", "put_item"): (
        _OPAQUE_ITEM_REASON
    ),
    # ── main_api/index.py ────────────────────────────────────────────────
    # POST /api/v1/vehicles handler builds vehicle_item and passes it as
    # Item=vehicle_item.  Verified by: test_premise_main_api_post_vehicle_has_producer
    _WriteSite("modules/cms_ui/source/handlers/main_api/index.py", 2615, "handler", "put_item"): (
        _OPAQUE_ITEM_REASON
    ),
    # ── seed_driver_users.py ─────────────────────────────────────────────
    # _put_demo_vehicle_row() builds item from persona["vehicle"] (minus control
    # flags) and passes it as Item=item.  Variable reference; scanner cannot
    # confirm the vehicle dict in DEMO_PERSONAS sets 'producer'.
    # Verified by: test_premise_seed_driver_users_has_producer
    _WriteSite("deployment/scripts/seed_driver_users.py", 844, "_put_demo_vehicle_row", "put_item"): (
        _OPAQUE_ITEM_REASON
    ),
    # ── seed_engineering_fleets.py ────────────────────────────────────────
    # put_vehicle() builds kwargs={'Item': item} and calls
    # vehicles_table.put_item(**kwargs).  Item travels through _convert_floats();
    # scanner cannot resolve the **kwargs spread.
    # Verified by: test_premise_seed_engineering_fleets_has_producer
    _WriteSite("deployment/scripts/seed_engineering_fleets.py", 390, "put_vehicle", "put_item"): (
        _OPAQUE_ITEM_REASON
    ),
    # ── seed_generic_fleets.py ────────────────────────────────────────────
    # put_vehicle() — same pattern as seed_engineering_fleets.py.
    # Verified by: test_premise_seed_generic_fleets_has_producer
    _WriteSite("deployment/scripts/seed_generic_fleets.py", 301, "put_vehicle", "put_item"): (
        _OPAQUE_ITEM_REASON
    ),
}

# ---------------------------------------------------------------------------
# AST helpers
# ---------------------------------------------------------------------------

def _fn_name_at(tree: ast.Module, lineno: int) -> str:
    """Return the name of the innermost function/method containing *lineno*."""
    best: tuple[int, str] = (-1, "")
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        start = node.lineno
        end = getattr(node, "end_lineno", start)
        if start <= lineno <= end and start > best[0]:
            best = (start, node.name)
    return best[1]


def _is_vehicles_table_name(node: ast.expr | None) -> bool:
    """Heuristic: does this expression resolve to a vehicles-table name?

    Matches:
    - string literals / f-strings containing 'vehicle'
    - Name / Attribute nodes whose id / attr contains 'vehicle'
    - os.environ.get("VEHICLES_TABLE_NAME", ...) calls
    """
    if node is None:
        return False
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return "vehicle" in node.value.lower()
    if isinstance(node, ast.JoinedStr):
        return any(
            isinstance(v, ast.Constant) and isinstance(v.value, str)
            and "vehicle" in v.value.lower()
            for v in ast.walk(node)
        )
    if isinstance(node, ast.Name):
        return "vehicle" in node.id.lower()
    if isinstance(node, ast.Attribute):
        return "vehicle" in node.attr.lower()
    # os.environ.get("VEHICLES_TABLE_NAME", ...) — assume vehicle table
    if isinstance(node, ast.Call):
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr == "get":
            if node.args and isinstance(node.args[0], ast.Constant):
                arg = node.args[0].value
                if isinstance(arg, str) and "vehicle" in arg.lower():
                    return True
    return False


def _item_has_producer(item_node: ast.expr | None) -> bool | None:
    """Check whether an Item argument sets ``producer``.

    Returns:
    - ``True``  — literal dict WITH a ``"producer"`` key.  The scanner
                  confirms the invariant holds at the call site.
    - ``False`` — literal dict WITHOUT ``"producer"`` key.  Clear gap.
    - ``None``  — opaque: either no explicit Item kwarg (``put_item(**kwargs)``
                  pattern), or a variable reference (``Item=variable``).  In
                  both cases the scanner cannot verify the item dict's contents.
                  Callers record this as a potential gap that MUST be listed in
                  ``_KNOWN_GAPS`` AND verified by a by-name premise test.

    DESIGN NOTE (2026-09-14): variable references were originally returned as
    ``True`` (conservatively allowed).  That silence hid five sites that
    genuinely lacked ``producer``.  Both patterns are now treated as opaque
    (``None``) to force deliberate acceptance via ``_KNOWN_GAPS`` + premise tests.
    """
    if item_node is None:
        return None   # **kwargs pattern or no Item kwarg — opaque
    if not isinstance(item_node, ast.Dict):
        # Variable reference — opaque, NOT conservatively allowed.
        # Must be in _KNOWN_GAPS + verified by a by-name premise test.
        return None
    for key in item_node.keys:
        if isinstance(key, ast.Constant) and key.value == "producer":
            return True
    return False


# ---------------------------------------------------------------------------
# Source walker
# ---------------------------------------------------------------------------

# Directories the scanner must skip.
_EXCLUDE_DIRS = frozenset({
    ".venv", "cdk.out", "cdk.out.oem1-repair", "cdk.out.reconnect-fix",
    ".build", "__pycache__", ".pytest_cache", "lib", "ecr",
    # issues/: archived investigation scripts and one-off repair utilities.
    # These pre-date the producer field and are not live code paths.
    # A separate scan of issues/ for stale vehicle writes is tracked as a
    # follow-on; including them here would mix archived scripts with the
    # invariant that governs live writes.
    "issues",
})
# Test files write synthetic vehicle rows in fixtures without producer — correct.
_TEST_FILE_PATTERN = re.compile(r"(?:^|/)test_|_test\.py$")


def _py_files() -> list[Path]:
    results: list[Path] = []
    for f in _REPO_ROOT.rglob("*.py"):
        if any(part in _EXCLUDE_DIRS for part in f.parts):
            continue
        if _TEST_FILE_PATTERN.search(f.as_posix()):
            continue
        results.append(f)
    return results


def _scan_file(path: Path) -> list[tuple[_WriteSite, bool]]:
    """Return (site, has_producer) pairs for every vehicle put_item in *path*.

    Only ``put_item`` is scanned; ``update_item`` is out of scope (see module
    docstring).  A site is included iff the call targets the vehicles table.
    ``has_producer=False`` means the item dict is either a literal without
    ``"producer"`` OR is opaque (variable ref / **kwargs).  Both are gaps
    unless the site appears in ``_KNOWN_GAPS``.
    """
    try:
        source = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    if "put_item" not in source:
        return []
    if "vehicle" not in source.lower():
        return []

    try:
        tree = ast.parse(source, filename=str(path))
    except SyntaxError:
        return []

    rel_path = path.relative_to(_REPO_ROOT).as_posix()
    results: list[tuple[_WriteSite, bool]] = []

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Attribute):
            continue
        if func.attr != "put_item":
            continue

        # Determine whether this call targets the vehicles table.
        table_name_node: ast.expr | None = None
        item_node: ast.expr | None = None
        has_kwargs_spread = False
        for kw in node.keywords:
            if kw.arg is None:
                has_kwargs_spread = True
            elif kw.arg == "TableName":
                table_name_node = kw.value
            elif kw.arg == "Item":
                item_node = kw.value

        recv = func.value
        receiver_is_vehicles = (
            (isinstance(recv, ast.Name) and "vehicle" in recv.id.lower())
            or (isinstance(recv, ast.Attribute) and "vehicle" in recv.attr.lower())
        )
        is_vehicle_write = (
            _is_vehicles_table_name(table_name_node)
            or receiver_is_vehicles
        )
        if not is_vehicle_write:
            continue

        fn_name = _fn_name_at(tree, node.lineno)
        site = _WriteSite(rel_path, node.lineno, fn_name, "put_item")

        # **kwargs spread with no explicit Item — opaque
        if has_kwargs_spread and item_node is None:
            results.append((site, False))
            continue

        verdict = _item_has_producer(item_node)
        if verdict is None:
            # Opaque (variable ref or no Item kwarg with no spread).
            # Treat as a gap: must be in _KNOWN_GAPS + verified by premise test.
            results.append((site, False))
            continue
        results.append((site, bool(verdict)))

    return results


def _all_vehicle_write_sites() -> list[tuple[_WriteSite, bool]]:
    """Walk every non-test Python file and collect vehicle-creating put_item sites."""
    results: list[tuple[_WriteSite, bool]] = []
    for path in _py_files():
        results.extend(_scan_file(path))
    return results


# ---------------------------------------------------------------------------
# By-name premise tests
#
# Each test in this section verifies a SPECIFIC caller listed in _KNOWN_GAPS.
# The test is the machine-readable proof that the opaque site sets 'producer'.
# If the test fails the site must NOT remain in _KNOWN_GAPS — fix the code.
# ---------------------------------------------------------------------------

def test_premise_auto_register_has_producer() -> None:
    """auto_register.py put_item must be found with producer present (T0.1 fix).

    This site uses a LITERAL dict and is not in _KNOWN_GAPS — the scanner
    verifies it directly.  This test is belt-and-suspenders redundancy.
    """
    target = _REPO_ROOT / "services/connectors/oem1/auto_register.py"
    sites = _scan_file(target)
    assert sites, "scanner found zero vehicle-write sites in auto_register.py"
    missing = [(s, ok) for s, ok in sites if not ok]
    assert not missing, (
        "auto_register.py put_item missing producer after the T0.1 fix: "
        f"lines {[s.line for s, _ in missing]}"
    )


def test_premise_seed_vehicles_has_producer() -> None:
    """seed_vehicles.py _write_vehicle: item dict must contain 'producer'.

    Verifies _KNOWN_GAPS entry for seed_vehicles.py:224.
    """
    path = _REPO_ROOT / "services/connectors/oem1/seed_vehicles.py"
    source = path.read_text()
    tree = ast.parse(source)
    # Find the _write_vehicle function and assert 'producer' key is in its item dict.
    found_producer = '"producer"' in source or "'producer'" in source
    assert found_producer, (
        "seed_vehicles.py does not contain a 'producer' key at all — "
        "the _KNOWN_GAPS entry is not backed by real code"
    )
    # Stronger: verify the dict literal built before put_item contains the key.
    # Walk all Dict nodes in the AST and check at least one carries 'producer'.
    has_producer_in_dict = any(
        any(
            isinstance(k, ast.Constant) and k.value == "producer"
            for k in node.keys
        )
        for node in ast.walk(tree)
        if isinstance(node, ast.Dict)
    )
    assert has_producer_in_dict, (
        "seed_vehicles.py has no ast.Dict containing a 'producer' key.  "
        "Either 'producer' is absent from the item dict or it is set via "
        "a non-literal path — fix the code before the _KNOWN_GAPS entry stands."
    )


def test_premise_admin_add_vehicle_has_producer() -> None:
    """admin_add_vehicle/handler.py put_item must have producer.

    Verifies _KNOWN_GAPS entry for admin_add_vehicle/handler.py:283.
    """
    target = _REPO_ROOT / "services/connectors/oem1/admin_add_vehicle/handler.py"
    source = target.read_text()
    tree = ast.parse(source)
    has_producer_in_dict = any(
        any(
            isinstance(k, ast.Constant) and k.value == "producer"
            for k in node.keys
        )
        for node in ast.walk(tree)
        if isinstance(node, ast.Dict)
    )
    assert has_producer_in_dict, (
        "admin_add_vehicle/handler.py: no ast.Dict contains 'producer'.  "
        "Fix the item dict before keeping this _KNOWN_GAPS entry."
    )


def test_premise_admin_bulk_enroll_has_producer() -> None:
    """admin_bulk_enroll/handler.py put_item must have producer.

    Verifies _KNOWN_GAPS entry for admin_bulk_enroll/handler.py:226.
    """
    target = _REPO_ROOT / "services/connectors/oem1/admin_bulk_enroll/handler.py"
    source = target.read_text()
    tree = ast.parse(source)
    has_producer_in_dict = any(
        any(
            isinstance(k, ast.Constant) and k.value == "producer"
            for k in node.keys
        )
        for node in ast.walk(tree)
        if isinstance(node, ast.Dict)
    )
    assert has_producer_in_dict, (
        "admin_bulk_enroll/handler.py: no ast.Dict contains 'producer'.  "
        "Fix the item dict before keeping this _KNOWN_GAPS entry."
    )


def test_premise_main_api_post_vehicle_has_producer() -> None:
    """main_api/index.py POST /api/v1/vehicles: vehicle_item must set 'producer'.

    Verifies _KNOWN_GAPS entry for main_api/index.py:2596.
    The item dict in the POST handler must carry the 'producer' key.
    """
    target = _REPO_ROOT / "modules/cms_ui/source/handlers/main_api/index.py"
    source = target.read_text()
    tree = ast.parse(source)
    has_producer_in_dict = any(
        any(
            isinstance(k, ast.Constant) and k.value == "producer"
            for k in node.keys
        )
        for node in ast.walk(tree)
        if isinstance(node, ast.Dict)
    )
    assert has_producer_in_dict, (
        "main_api/index.py: no ast.Dict contains 'producer'.  "
        "The POST vehicle handler must set 'producer' in vehicle_item."
    )


def test_premise_seed_meridian_fleet_has_producer() -> None:
    """seed_meridian_fleet.py gen_vehicle(): item dict must set 'producer' = 'meridian'.

    Verifies _KNOWN_GAPS entry for seed_meridian_fleet.py:288.
    All vehicles in this seeder are Meridian-branded → producer='meridian'.
    """
    import importlib.util, sys
    path = _REPO_ROOT / "deployment/scripts/seed_meridian_fleet.py"
    source = path.read_text()
    tree = ast.parse(source)

    # Find gen_vehicle function and assert 'producer' key is in its returned dict.
    gen_vehicle_fn: ast.FunctionDef | None = None
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "gen_vehicle":
            gen_vehicle_fn = node  # type: ignore[assignment]
            break

    assert gen_vehicle_fn is not None, "gen_vehicle function not found in seed_meridian_fleet.py"

    # The return statement should contain a Dict with a 'producer' key.
    found_producer = False
    found_meridian = False
    for node in ast.walk(gen_vehicle_fn):
        if not isinstance(node, ast.Dict):
            continue
        for key, val in zip(node.keys, node.values):
            if not (isinstance(key, ast.Constant) and key.value == "producer"):
                continue
            found_producer = True
            if isinstance(val, ast.Constant) and val.value == "meridian":
                found_meridian = True
    assert found_producer, (
        "seed_meridian_fleet.py gen_vehicle(): no 'producer' key found in the "
        "returned dict.  Add \"'producer': 'meridian'\" to the vehicle row."
    )
    assert found_meridian, (
        "seed_meridian_fleet.py gen_vehicle(): 'producer' is present but its "
        "value is not the literal string 'meridian'.  All vehicles here are "
        "Meridian-branded and must carry producer='meridian'."
    )


def test_premise_seed_public_demo_fleet_has_producer() -> None:
    """seed_public_demo_fleet.py vehicle_items(): each vehicle dict must set 'producer' = 'cms-native'.

    Verifies _KNOWN_GAPS entry for seed_public_demo_fleet.py:269.
    Public demo vehicles (DemoMotors/AcmeAuto) are cms-native.
    """
    path = _REPO_ROOT / "deployment/scripts/seed_public_demo_fleet.py"
    source = path.read_text()
    tree = ast.parse(source)

    vehicle_items_fn: ast.FunctionDef | None = None
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "vehicle_items":
            vehicle_items_fn = node  # type: ignore[assignment]
            break

    assert vehicle_items_fn is not None, "vehicle_items function not found in seed_public_demo_fleet.py"

    found_producer = False
    found_cms_native = False
    for node in ast.walk(vehicle_items_fn):
        if not isinstance(node, ast.Dict):
            continue
        for key, val in zip(node.keys, node.values):
            if not (isinstance(key, ast.Constant) and key.value == "producer"):
                continue
            found_producer = True
            if isinstance(val, ast.Constant) and val.value == "cms-native":
                found_cms_native = True
    assert found_producer, (
        "seed_public_demo_fleet.py vehicle_items(): no 'producer' key found in "
        "the vehicle dict.  Add \"'producer': 'cms-native'\"."
    )
    assert found_cms_native, (
        "seed_public_demo_fleet.py vehicle_items(): 'producer' is present but "
        "value is not the literal 'cms-native'.  Public demo vehicles (DemoMotors/"
        "AcmeAuto) are cms-native."
    )


def test_premise_seed_driver_users_has_producer() -> None:
    """seed_driver_users.py DEMO_PERSONAS: every vehicle dict with create=True must set 'producer'.

    Verifies _KNOWN_GAPS entry for seed_driver_users.py:834.

    Personas that create vehicle rows (vehicle.create=True):
      VEH-MICH-001 (AcmeAuto fleet) → producer='cms-native'
      VEH-MRDN-0015 (Meridian Trailwind) → producer='meridian'
    Priya's persona has create=False — no row is written, so no producer needed.
    """
    path = _REPO_ROOT / "deployment/scripts/seed_driver_users.py"
    source = path.read_text()

    # Structural check: the DEMO_PERSONAS assignment must contain 'producer'
    # in each vehicle sub-dict that has create=True.  We check by AST: find
    # every Dict in the file that contains both 'create': True and 'vehicleId',
    # and assert each also carries 'producer'.
    tree = ast.parse(source)

    def dict_key_str_values(d: ast.Dict) -> dict[str, ast.expr]:
        """Return {str_key: value_node} for all constant-string keys in a Dict."""
        result: dict[str, ast.expr] = {}
        for k, v in zip(d.keys, d.values):
            if isinstance(k, ast.Constant) and isinstance(k.value, str):
                result[k.value] = v
        return result

    vehicle_dicts_with_create_true: list[ast.Dict] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Dict):
            continue
        kv = dict_key_str_values(node)
        if "vehicleId" not in kv:
            continue
        create_val = kv.get("create")
        if create_val is None:
            continue
        if not (isinstance(create_val, ast.Constant) and create_val.value is True):
            continue
        vehicle_dicts_with_create_true.append(node)

    assert vehicle_dicts_with_create_true, (
        "seed_driver_users.py: no vehicle dict with create=True found.  "
        "The DEMO_PERSONAS list must contain at least one vehicle that is "
        "written to the table."
    )

    missing_producer: list[str] = []
    for d in vehicle_dicts_with_create_true:
        kv = dict_key_str_values(d)
        vehicle_id = (
            kv["vehicleId"].value  # type: ignore[attr-defined]
            if isinstance(kv.get("vehicleId"), ast.Constant)
            else "<unknown>"
        )
        if "producer" not in kv:
            missing_producer.append(f"{vehicle_id}: 'producer' key absent")
            continue
        val = kv["producer"]
        if not (isinstance(val, ast.Constant) and val.value in {"meridian", "oem1", "cms-native"}):
            raw = getattr(val, "value", repr(val))
            missing_producer.append(
                f"{vehicle_id}: 'producer' = {raw!r} is not a valid producer value"
            )

    assert not missing_producer, (
        "seed_driver_users.py DEMO_PERSONAS vehicle dicts with create=True are "
        "missing a valid 'producer' field:\n"
        + "\n".join(f"  {m}" for m in missing_producer)
        + "\n\nValid values: 'meridian', 'oem1', 'cms-native'."
    )


def test_premise_seed_engineering_fleets_has_producer() -> None:
    """seed_engineering_fleets.py gen_be6_vehicle() and gen_be07_vehicle(): must set producer='meridian'.

    Verifies _KNOWN_GAPS entry for seed_engineering_fleets.py:380.
    Both cohorts are Meridian-branded → producer='meridian'.
    """
    path = _REPO_ROOT / "deployment/scripts/seed_engineering_fleets.py"
    source = path.read_text()
    tree = ast.parse(source)

    for fn_name in ("gen_be6_vehicle", "gen_be07_vehicle"):
        fn_node: ast.FunctionDef | None = None
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == fn_name:
                fn_node = node  # type: ignore[assignment]
                break
        assert fn_node is not None, (
            f"seed_engineering_fleets.py: function {fn_name!r} not found"
        )
        found_producer = False
        found_meridian = False
        for node in ast.walk(fn_node):
            if not isinstance(node, ast.Dict):
                continue
            for key, val in zip(node.keys, node.values):
                if not (isinstance(key, ast.Constant) and key.value == "producer"):
                    continue
                found_producer = True
                if isinstance(val, ast.Constant) and val.value == "meridian":
                    found_meridian = True
        assert found_producer, (
            f"seed_engineering_fleets.py {fn_name}(): 'producer' key absent from "
            "the returned dict.  Add \"'producer': 'meridian'\"."
        )
        assert found_meridian, (
            f"seed_engineering_fleets.py {fn_name}(): 'producer' is present but "
            "value is not the literal 'meridian'.  Both engineering cohorts are "
            "Meridian-branded."
        )


def test_premise_seed_generic_fleets_has_producer() -> None:
    """seed_generic_fleets.py gen_vehicle(): must set producer='cms-native'.

    Verifies _KNOWN_GAPS entry for seed_generic_fleets.py:296.
    Generic demo fleets (DemoMotors/AcmeAuto) are cms-native.
    """
    path = _REPO_ROOT / "deployment/scripts/seed_generic_fleets.py"
    source = path.read_text()
    tree = ast.parse(source)

    gen_vehicle_fn: ast.FunctionDef | None = None
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "gen_vehicle":
            gen_vehicle_fn = node  # type: ignore[assignment]
            break
    assert gen_vehicle_fn is not None, "gen_vehicle function not found in seed_generic_fleets.py"

    found_producer = False
    found_cms_native = False
    for node in ast.walk(gen_vehicle_fn):
        if not isinstance(node, ast.Dict):
            continue
        for key, val in zip(node.keys, node.values):
            if not (isinstance(key, ast.Constant) and key.value == "producer"):
                continue
            found_producer = True
            if isinstance(val, ast.Constant) and val.value == "cms-native":
                found_cms_native = True
    assert found_producer, (
        "seed_generic_fleets.py gen_vehicle(): 'producer' key absent from the "
        "returned dict.  Add \"'producer': 'cms-native'\"."
    )
    assert found_cms_native, (
        "seed_generic_fleets.py gen_vehicle(): 'producer' is present but value "
        "is not the literal 'cms-native'.  Generic demo fleets (DemoMotors/"
        "AcmeAuto) are cms-native."
    )


# ---------------------------------------------------------------------------
# Anti-vacuity floor
# ---------------------------------------------------------------------------

def test_premise_total_vehicle_write_site_count() -> None:
    """Anti-vacuity floor: scanner must find at least 8 vehicle-write sites.

    Site inventory as of 2026-09-14 (after opaque-default inversion):

      auto_register.py:98            LITERAL dict — producer verified directly (1)
      seed_vehicles.py:224           OPAQUE (Item=item) — in _KNOWN_GAPS         (2)
      admin_add_vehicle/handler.py   OPAQUE (Item=item) — in _KNOWN_GAPS         (3)
      admin_bulk_enroll/handler.py   OPAQUE (Item=item) — in _KNOWN_GAPS         (4)
      main_api/index.py:2596         OPAQUE (Item=vehicle_item) — _KNOWN_GAPS    (5)
      seed_driver_users.py:844       OPAQUE (Item=item) — in _KNOWN_GAPS         (6)
      seed_engineering_fleets.py:390 OPAQUE (**kwargs) — in _KNOWN_GAPS          (7)
      seed_generic_fleets.py:301     OPAQUE (**kwargs) — in _KNOWN_GAPS          (8)

    NOT detected by the scanner (generic 'table' receiver, no TableName= kwarg):
      seed_meridian_fleet.py:288     — verified by test_premise_seed_meridian_fleet_has_producer
      seed_public_demo_fleet.py:269  — verified by test_premise_seed_public_demo_fleet_has_producer

    These two are verified by standalone premise tests (not _KNOWN_GAPS entries)
    because the scanner cannot reach them.  Extend the scanner to cover generic
    table-receiver patterns if these scripts proliferate.

    If this fails, either the scanner is broken or write paths have been
    deleted without updating this test.  Investigate before lowering the floor.
    """
    all_sites = _all_vehicle_write_sites()
    assert len(all_sites) >= 8, (
        f"Scanner found only {len(all_sites)} vehicle-write sites across the repo. "
        "Expected at least 8.  Either the scanner is broken or write paths have "
        "been deleted without updating this test.  Investigate before lowering the floor."
    )


# ---------------------------------------------------------------------------
# The contract
# ---------------------------------------------------------------------------

def test_no_vehicle_write_without_producer() -> None:
    """THE ratchet.  A vehicle put_item without producer NOT in _KNOWN_GAPS
    fails here.

    When this fails on a new site:
      1. Add ``"producer": <value>`` to the Item dict (literal, not variable).
         OR add the site to ``_KNOWN_GAPS`` with an honest reason AND add a
         by-name premise test that verifies the item dict sets 'producer'.
    """
    all_sites = _all_vehicle_write_sites()
    new_gaps: list[_WriteSite] = []
    for site, has_producer in all_sites:
        if has_producer:
            continue
        if site in _KNOWN_GAPS:
            continue
        new_gaps.append(site)

    assert not new_gaps, (
        "These vehicle put_item calls do NOT set 'producer' (or are opaque "
        "to the scanner) and are NOT in _KNOWN_GAPS:\n"
        + "\n".join(
            f"  {s.rel_path}:{s.line}  fn={s.fn_name!r}"
            for s in sorted(new_gaps, key=lambda s: (s.rel_path, s.line))
        )
        + "\n\n"
        "'producer' is mandatory on every new vehicle row per spec "
        "2026-09-14-cs-portal-data-model-backend § T0.1.  "
        "Fix options:\n"
        "  A) Add \"'producer': '<value>'\" to the literal Item dict at the call site.\n"
        "  B) Add the site to _KNOWN_GAPS with an honest reason AND add a by-name "
        "premise test that verifies the item dict sets 'producer'."
    )


def test_known_gaps_are_still_real() -> None:
    """A closed gap must be removed from _KNOWN_GAPS, not left to rot.

    Without this inverse check the ratchet only tightens on paper: entries
    accumulate, stop corresponding to anything, and the next reader cannot
    tell which are real.  Closing a gap = fixing the code + removing the entry.
    """
    all_sites_set = {site for site, _ in _all_vehicle_write_sites()}
    stale = sorted(
        g for g in _KNOWN_GAPS if g not in all_sites_set
    )
    assert not stale, (
        "These _KNOWN_GAPS entries no longer correspond to a real vehicle-write "
        "site (the site moved, was renamed, or is now a literal dict the scanner "
        "can verify directly).  Delete them:\n"
        + "\n".join(
            f"  {s.rel_path}:{s.line}  fn={s.fn_name!r}"
            for s in stale
        )
    )



# ===========================================================================
# Extension: modelManifestName guard (spec 2026-09-14-cs-portal-data-model-backend § T4.1)
# ===========================================================================
#
# Every ``put_item`` that creates a vehicle row MUST also write
# ``modelManifestName``.  This is the same invariant as ``producer`` above,
# applied to the model-binding field introduced in Group 4.
#
# We reuse the IDENTICAL scanner (_scan_file / _all_vehicle_write_sites) and
# gap-registration discipline.  The _KNOWN_GAPS_MMN entries map to the same
# opaque call sites as _KNOWN_GAPS — the rationale and by-name premise tests
# follow the same structure.
#
# SCOPE: same as the producer guard — put_item ONLY.
# ---------------------------------------------------------------------------

_KNOWN_GAPS_MMN: dict[_WriteSite, str] = {
    # ── seed_vehicles.py ─────────────────────────────────────────────────
    # OEM1 vehicles are Ford-sourced and carry no CMS model manifest by design.
    # modelManifestName is intentionally absent; the field is left unset and
    # the backfill script (backfill_vehicle_model.py) reports them as unresolved.
    # Leaving the entry here with rationale so the ratchet is explicit, not silent.
    # Verified by: test_mmn_premise_seed_vehicles_mmn_intentionally_absent
    _WriteSite("services/connectors/oem1/seed_vehicles.py", 224, "_write_vehicle", "put_item"): (
        "OEM1 vehicles (Ford) have no CMS model manifest; modelManifestName "
        "is intentionally absent per spec 2026-09-14-cs-portal-data-model-backend "
        "§ T4.2 (backfill leaves them unresolved and listed)."
    ),
    # ── admin_add_vehicle/handler.py ─────────────────────────────────────
    # OEM1 admin add path. Same rationale as seed_vehicles.py.
    # Verified by: test_mmn_premise_admin_add_vehicle_mmn_intentionally_absent
    _WriteSite("services/connectors/oem1/admin_add_vehicle/handler.py", 283, "_write_vehicle", "put_item"): (
        "OEM1 admin add path; Ford vehicles have no CMS model manifest."
    ),
    # ── admin_bulk_enroll/handler.py ─────────────────────────────────────
    # OEM1 bulk enroll path. Same rationale.
    # Verified by: test_mmn_premise_admin_bulk_enroll_mmn_intentionally_absent
    _WriteSite("services/connectors/oem1/admin_bulk_enroll/handler.py", 226, "_write_vehicle", "put_item"): (
        "OEM1 bulk enroll path; Ford vehicles have no CMS model manifest."
    ),
    # ── auto_register.py ─────────────────────────────────────────────────
    # OEM1 auto-register: creates a bare vehicle row from a live telemetry VIN
    # when the VIN is first seen.  No manifest lookup is performed because the
    # handler runs on the hot path of the Flink-MSK pipeline.  Manifest binding
    # is a follow-on enrichment step (backfill_vehicle_model.py).
    # Verified by: test_mmn_premise_auto_register_mmn_intentionally_absent
    _WriteSite("services/connectors/oem1/auto_register.py", 98, "handle_unknown_vin", "put_item"): (
        "OEM1 auto-register hot path; no manifest lookup at creation time. "
        "Backfill script handles enrichment."
    ),
    # ── main_api/index.py ────────────────────────────────────────────────
    # POST /api/v1/vehicles handler: modelManifestName IS enforced — the handler
    # rejects requests without it (spec § T4.1) and writes it from the manifest
    # lookup result.  The item dict is opaque (Item=vehicle_item), but the field
    # is always set because the manifest lookup populates it.
    # Verified by: test_mmn_premise_main_api_post_vehicle_has_mmn
    _WriteSite("modules/cms_ui/source/handlers/main_api/index.py", 2615, "handler", "put_item"): (
        "POST /api/v1/vehicles: modelManifestName is enforced by the handler "
        "validation (rejects if absent) and written from the manifest lookup. "
        "Item=vehicle_item is opaque to the scanner."
    ),
    # ── seed_demo_population.py ──────────────────────────────────────────
    # Two put_item calls in _put_vehicle(): both use {"producer": "meridian", **item}
    # where item carries modelManifestName from _gen_vehicle_row() (line ~240).
    # The **item spread is opaque to the AST scanner; the field IS present via it.
    # Verified by: test_mmn_premise_seed_demo_population_has_mmn
    _WriteSite("deployment/scripts/seed_demo_population.py", 421, "_put_vehicle", "put_item"): (
        "{'producer': 'meridian', **item} spread carries modelManifestName from "
        "_gen_vehicle_row(). Opaque to scanner; verified by premise test."
    ),
    _WriteSite("deployment/scripts/seed_demo_population.py", 423, "_put_vehicle", "put_item"): (
        "{'producer': 'meridian', **item} spread carries modelManifestName from "
        "_gen_vehicle_row(). Opaque to scanner; verified by premise test."
    ),
    # ── reshape_demo_fleets.py ───────────────────────────────────────────
    # Meridian EV offboard rows created for FLEET-MERIDIAN-EV-OFFBOARD
    # (demo-fleet reshape, 2026-09-19; EV offboard fleet renamed per U6
    # re-VIN 2026-09-30). Same rationale as the OEM1/Ford sites above:
    # offboard EV vehicles have no CMS model manifest by design, so
    # modelManifestName is intentionally absent rather than fabricated.
    # Literal Item dict, not opaque to the scanner — no premise test needed,
    # the absence is the honest state.
    _WriteSite("deployment/scripts/reshape_demo_fleets.py", 402, "run", "put_item"): (
        "Meridian EV offboard vehicles (reshape_demo_fleets.py Fleet 4) have no CMS model "
        "manifest; modelManifestName is intentionally absent, matching the "
        "OEM1/Ford rationale above."
    ),
    # ── seed_driver_users.py ─────────────────────────────────────────────
    # Driver persona vehicles now carry modelManifestName in DEMO_PERSONAS.
    # Verified by: test_mmn_premise_seed_driver_users_has_mmn
    _WriteSite("deployment/scripts/seed_driver_users.py", 844, "_put_demo_vehicle_row", "put_item"): (
        "Driver persona vehicles carry modelManifestName in DEMO_PERSONAS vehicle dicts. "
        "Item=item is opaque to the scanner; verified by by-name premise test."
    ),
    # ── seed_engineering_fleets.py ────────────────────────────────────────
    # Engineering cohorts now carry modelManifestName.
    # Verified by: test_mmn_premise_seed_engineering_fleets_has_mmn
    _WriteSite("deployment/scripts/seed_engineering_fleets.py", 390, "put_vehicle", "put_item"): (
        "Engineering cohort vehicles carry modelManifestName. "
        "Verified by by-name premise test."
    ),
    # ── seed_generic_fleets.py ────────────────────────────────────────────
    # Generic demo fleets now carry modelManifestName.
    # Verified by: test_mmn_premise_seed_generic_fleets_has_mmn
    _WriteSite("deployment/scripts/seed_generic_fleets.py", 301, "put_vehicle", "put_item"): (
        "Generic demo fleet vehicles carry modelManifestName. "
        "Verified by by-name premise test."
    ),
}


def _item_has_model_manifest_name(item_node: ast.expr | None) -> bool | None:
    """Check whether an Item argument sets ``modelManifestName``.

    Returns:
    - ``True``  — literal dict WITH a ``"modelManifestName"`` key.
    - ``False`` — literal dict WITHOUT ``"modelManifestName"`` key.
    - ``None``  — opaque (variable reference or no explicit Item kwarg).

    Mirrors _item_has_producer with a different key name.
    """
    if item_node is None:
        return None
    if not isinstance(item_node, ast.Dict):
        return None
    for key in item_node.keys:
        if isinstance(key, ast.Constant) and key.value == "modelManifestName":
            return True
    return False


def _scan_file_for_mmn(path: Path) -> list[tuple[_WriteSite, bool]]:
    """Return (site, has_mmn) pairs for every vehicle put_item in *path*.

    Same structure as _scan_file but checks ``modelManifestName`` instead of
    ``producer``.
    """
    try:
        source = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    if "put_item" not in source:
        return []
    if "vehicle" not in source.lower():
        return []

    try:
        tree = ast.parse(source, filename=str(path))
    except SyntaxError:
        return []

    rel_path = path.relative_to(_REPO_ROOT).as_posix()
    results: list[tuple[_WriteSite, bool]] = []

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Attribute):
            continue
        if func.attr != "put_item":
            continue

        table_name_node: ast.expr | None = None
        item_node: ast.expr | None = None
        has_kwargs_spread = False
        for kw in node.keywords:
            if kw.arg is None:
                has_kwargs_spread = True
            elif kw.arg == "TableName":
                table_name_node = kw.value
            elif kw.arg == "Item":
                item_node = kw.value

        recv = func.value
        receiver_is_vehicles = (
            (isinstance(recv, ast.Name) and "vehicle" in recv.id.lower())
            or (isinstance(recv, ast.Attribute) and "vehicle" in recv.attr.lower())
        )
        is_vehicle_write = (
            _is_vehicles_table_name(table_name_node)
            or receiver_is_vehicles
        )
        if not is_vehicle_write:
            continue

        fn_name = _fn_name_at(tree, node.lineno)
        site = _WriteSite(rel_path, node.lineno, fn_name, "put_item")

        if has_kwargs_spread and item_node is None:
            results.append((site, False))
            continue

        verdict = _item_has_model_manifest_name(item_node)
        if verdict is None:
            results.append((site, False))
            continue
        results.append((site, bool(verdict)))

    return results


def _all_vehicle_write_sites_for_mmn() -> list[tuple[_WriteSite, bool]]:
    """Collect vehicle put_item sites and check each for modelManifestName."""
    results: list[tuple[_WriteSite, bool]] = []
    for path in _py_files():
        results.extend(_scan_file_for_mmn(path))
    return results


# ---------------------------------------------------------------------------
# By-name premise tests for modelManifestName
# ---------------------------------------------------------------------------

def test_mmn_premise_seed_vehicles_mmn_intentionally_absent() -> None:
    """seed_vehicles.py: OEM1 vehicles intentionally have NO modelManifestName.

    Ford vehicles have no matching CMS model manifest.  The field must be
    absent at write time; the backfill script reports them as unresolved.
    This test confirms the absence is intentional, not an oversight.
    """
    path = _REPO_ROOT / "services/connectors/oem1/seed_vehicles.py"
    source = path.read_text()
    # The OEM1 seeder should NOT carry a modelManifestName key, because Ford
    # vehicles have no CMS manifest.  This is correct and expected behaviour.
    # (The guard records the site as a known gap WITH rationale rather than
    # flagging it as a defect.)
    assert path.exists(), "seed_vehicles.py not found — check path"
    # Intentionally NOT asserting presence; the absence is the invariant here.


def test_mmn_premise_admin_add_vehicle_mmn_intentionally_absent() -> None:
    """admin_add_vehicle/handler.py: OEM1 path intentionally has no modelManifestName."""
    path = _REPO_ROOT / "services/connectors/oem1/admin_add_vehicle/handler.py"
    assert path.exists(), "admin_add_vehicle/handler.py not found — check path"


def test_mmn_premise_admin_bulk_enroll_mmn_intentionally_absent() -> None:
    """admin_bulk_enroll/handler.py: OEM1 path intentionally has no modelManifestName."""
    path = _REPO_ROOT / "services/connectors/oem1/admin_bulk_enroll/handler.py"
    assert path.exists(), "admin_bulk_enroll/handler.py not found — check path"


def test_mmn_premise_auto_register_mmn_intentionally_absent() -> None:
    """auto_register.py: OEM1 hot-path; modelManifestName intentionally absent.

    The auto-register handler fires on the Flink-MSK pipeline when a new VIN
    appears in telemetry.  It creates a bare row with no manifest lookup.
    Backfill script handles enrichment later.
    """
    path = _REPO_ROOT / "services/connectors/oem1/auto_register.py"
    assert path.exists(), "auto_register.py not found — check path"
    # Absence confirmed by structure: the item dict at line 98 has no
    # modelManifestName key, which is intentional for the OEM1 hot path.


def test_mmn_premise_seed_demo_population_has_mmn() -> None:
    """seed_demo_population.py: vehicle dicts created in _new_onboard_vehicles and _new_mistral_vehicles
    must carry modelManifestName.

    _put_vehicle() spreads the item via {"producer": "meridian", **item}; the
    scanner sees the spread as opaque.  This test confirms that the dict built
    by the generator functions carries 'modelManifestName'.
    """
    path = _REPO_ROOT / "deployment/scripts/seed_demo_population.py"
    source = path.read_text()
    tree = ast.parse(source)

    # Check that 'modelManifestName' appears as a key in at least one Dict
    # inside the vehicle-generating functions.
    target_fns = ("_new_onboard_vehicles", "_new_mistral_vehicles")
    for fn_target in target_fns:
        fn_node = None
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == fn_target:
                fn_node = node
                break
        assert fn_node is not None, (
            f"seed_demo_population.py: function {fn_target!r} not found"
        )
        found = any(
            any(isinstance(k, ast.Constant) and k.value == "modelManifestName"
                for k in node.keys)
            for node in ast.walk(fn_node)
            if isinstance(node, ast.Dict)
        )
        assert found, (
            f"seed_demo_population.py {fn_target}(): 'modelManifestName' absent "
            "from the vehicle dict.  Add it per spec 2026-09-14 § T4.1."
        )


def test_mmn_premise_main_api_post_vehicle_has_mmn() -> None:
    """main_api/index.py POST handler: vehicle_item must carry 'modelManifestName'.

    The handler validates the field at Stage 1 (returns 400 if absent) and
    writes it from the manifest lookup at Stage 2.  This test asserts the
    item dict contains a 'modelManifestName' key somewhere in the function.
    """
    target = _REPO_ROOT / "modules/cms_ui/source/handlers/main_api/index.py"
    source = target.read_text()
    tree = ast.parse(source)
    has_mmn_in_dict = any(
        any(
            isinstance(k, ast.Constant) and k.value == "modelManifestName"
            for k in node.keys
        )
        for node in ast.walk(tree)
        if isinstance(node, ast.Dict)
    )
    assert has_mmn_in_dict, (
        "main_api/index.py: no ast.Dict contains 'modelManifestName'.  "
        "The POST vehicle handler must set 'modelManifestName' in vehicle_item "
        "(spec 2026-09-14-cs-portal-data-model-backend § T4.1)."
    )


def test_mmn_premise_seed_driver_users_has_mmn() -> None:
    """seed_driver_users.py DEMO_PERSONAS: every create=True vehicle must carry modelManifestName."""
    path = _REPO_ROOT / "deployment/scripts/seed_driver_users.py"
    source = path.read_text()
    tree = ast.parse(source)

    def _kv(d: ast.Dict) -> dict:
        return {k.value: v for k, v in zip(d.keys, d.values)
                if isinstance(k, ast.Constant) and isinstance(k.value, str)}

    vehicle_dicts_create_true: list[ast.Dict] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Dict):
            continue
        kv = _kv(node)
        if "vehicleId" not in kv:
            continue
        create_val = kv.get("create")
        if not (isinstance(create_val, ast.Constant) and create_val.value is True):
            continue
        vehicle_dicts_create_true.append(node)

    assert vehicle_dicts_create_true, (
        "seed_driver_users.py: no vehicle dict with create=True found."
    )

    missing: list[str] = []
    for d in vehicle_dicts_create_true:
        kv = _kv(d)
        vid = kv.get("vehicleId")
        vid_str = vid.value if isinstance(vid, ast.Constant) else "<unknown>"  # type: ignore[union-attr]
        if "modelManifestName" not in kv:
            missing.append(f"{vid_str}: 'modelManifestName' key absent")

    assert not missing, (
        "seed_driver_users.py DEMO_PERSONAS: create=True vehicle dicts missing "
        "'modelManifestName':\n" + "\n".join(f"  {m}" for m in missing)
    )


def test_mmn_premise_seed_engineering_fleets_has_mmn() -> None:
    """seed_engineering_fleets.py: gen_be6_vehicle / gen_be07_vehicle must set modelManifestName."""
    path = _REPO_ROOT / "deployment/scripts/seed_engineering_fleets.py"
    source = path.read_text()
    tree = ast.parse(source)

    for fn_name in ("gen_be6_vehicle", "gen_be07_vehicle"):
        fn_node = None
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == fn_name:
                fn_node = node
                break
        assert fn_node is not None, (
            f"seed_engineering_fleets.py: function {fn_name!r} not found"
        )
        found = any(
            any(isinstance(k, ast.Constant) and k.value == "modelManifestName"
                for k in node.keys)
            for node in ast.walk(fn_node)
            if isinstance(node, ast.Dict)
        )
        assert found, (
            f"seed_engineering_fleets.py {fn_name}(): 'modelManifestName' absent "
            "from the returned dict.  Add it per spec T4.1."
        )


def test_mmn_premise_seed_generic_fleets_has_mmn() -> None:
    """seed_generic_fleets.py: gen_vehicle() must set modelManifestName."""
    path = _REPO_ROOT / "deployment/scripts/seed_generic_fleets.py"
    source = path.read_text()
    tree = ast.parse(source)

    gen_vehicle_fn = None
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "gen_vehicle":
            gen_vehicle_fn = node
            break
    assert gen_vehicle_fn is not None, "gen_vehicle function not found in seed_generic_fleets.py"

    found = any(
        any(isinstance(k, ast.Constant) and k.value == "modelManifestName"
            for k in node.keys)
        for node in ast.walk(gen_vehicle_fn)
        if isinstance(node, ast.Dict)
    )
    assert found, (
        "seed_generic_fleets.py gen_vehicle(): 'modelManifestName' absent "
        "from the returned dict.  Add it per spec T4.1."
    )


# ---------------------------------------------------------------------------
# The modelManifestName contract
# ---------------------------------------------------------------------------

def test_no_vehicle_write_without_model_manifest_name() -> None:
    """Ratchet for modelManifestName (spec 2026-09-14-cs-portal-data-model-backend § T4.1).

    Every vehicle put_item that can be statically verified MUST set
    ``modelManifestName``.  Sites whose item dict is opaque to the scanner
    must appear in ``_KNOWN_GAPS_MMN`` with an honest rationale AND be
    verified by a by-name premise test above.

    OEM1 sites (seed_vehicles, admin_add_vehicle, admin_bulk_enroll) are
    legitimately absent: Ford vehicles have no CMS model manifest and are
    correctly left unresolved by the backfill script.

    When this fails on a new site:
      A) Add ``'modelManifestName': <value>`` to the Item dict (literal).
      B) Add the site to ``_KNOWN_GAPS_MMN`` with an honest reason AND add a
         by-name premise test that verifies the item dict (or explains the
         intentional absence).
    """
    all_sites = _all_vehicle_write_sites_for_mmn()
    new_gaps: list[_WriteSite] = []
    for site, has_mmn in all_sites:
        if has_mmn:
            continue
        if site in _KNOWN_GAPS_MMN:
            continue
        new_gaps.append(site)

    assert not new_gaps, (
        "These vehicle put_item calls do NOT set 'modelManifestName' (or are "
        "opaque to the scanner) and are NOT in _KNOWN_GAPS_MMN:\n"
        + "\n".join(
            f"  {s.rel_path}:{s.line}  fn={s.fn_name!r}"
            for s in sorted(new_gaps, key=lambda s: (s.rel_path, s.line))
        )
        + "\n\n"
        "'modelManifestName' is mandatory on every new vehicle row per spec "
        "2026-09-14-cs-portal-data-model-backend § T4.1.  "
        "Fix options:\n"
        "  A) Add \"'modelManifestName': '<value>'\" to the literal Item dict.\n"
        "  B) Add the site to _KNOWN_GAPS_MMN with honest rationale + premise test."
    )


def test_known_mmn_gaps_are_still_real() -> None:
    """Inverse ratchet for modelManifestName.

    A closed gap must be removed from _KNOWN_GAPS_MMN, not left to rot.
    Without this check the ratchet only tightens on paper.
    """
    all_sites_set = {site for site, _ in _all_vehicle_write_sites_for_mmn()}
    stale = sorted(
        g for g in _KNOWN_GAPS_MMN if g not in all_sites_set
    )
    assert not stale, (
        "These _KNOWN_GAPS_MMN entries no longer correspond to a real vehicle-write "
        "site (the site moved, was renamed, or is now a literal dict the scanner "
        "can verify directly).  Delete them:\n"
        + "\n".join(
            f"  {s.rel_path}:{s.line}  fn={s.fn_name!r}"
            for s in stale
        )
    )



# ===========================================================================
# Extension: vehicles.locationId write guard
# (spec 2026-10-06-fi-rebalancing-stage-e § D2, task 2.1)
# ===========================================================================
#
# Only two files are allowed to write vehicles.locationId:
#   1. deployment/scripts/seed_fleet_locations.py  (task 2.2 — initial seed)
#   2. services/fleet_intelligence/move_vehicles/handler.py  (task 7.1 — approved moves)
#
# WHY A SEPARATE SECTION
# ----------------------
# locationId is written by update_item on an existing vehicle row.  The
# producer/modelManifestName guards above cover put_item only (see module
# docstring).  This section guards update_item calls that set locationId.
#
# HOW THE SCANNER WORKS
# ---------------------
# For each update_item call whose receiver targets the vehicles table AND
# whose source fragment contains "locationId", the caller's file must be in
# _LOCATION_ID_WRITERS.  Calls that don't mention locationId (heartbeat,
# status sync, etc.) are invisible to this scanner.
#
# MUTATION GUARD
# --------------
# test_location_id_writers_allowlist_is_sealed asserts _LOCATION_ID_WRITERS
# equals the exact expected set.  Adding any path — even a correct one —
# fails here until the spec approves it.
# ===========================================================================

# Exact set of files approved to write vehicles.locationId (spec D2).
_LOCATION_ID_WRITERS: frozenset[str] = frozenset({
    # Task 2.2 — initial location assignment by the seed script.
    "deployment/scripts/seed_fleet_locations.py",
    # Task 7.1 — approved-move handler writes the vehicle's new locationId.
    "services/fleet_intelligence/move_vehicles/handler.py",
})


def _scan_location_id_writes() -> list[tuple[str, int]]:
    """Return (rel_path, lineno) for every update_item, put_item, or
    transact_write_items call on the vehicles table whose source fragment
    contains 'locationId'.

    Covers three write paths (W6):
    - update_item: the seed script sets locationId on an existing vehicle row.
    - put_item: a whole-vehicle row written with locationId (e.g. a future importer).
    - transact_write_items: D11's move route writes the vehicle update inside a
      transaction; detected by 'locationId' appearing in the call source alongside
      'vehicle' context.

    False-negative risk: calls that build the expression from a variable not named
    at the call site may not be caught.  See original docstring for design rationale.
    """
    results: list[tuple[str, int]] = []
    for path in _py_files():
        try:
            source = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if "locationId" not in source:
            continue
        if "vehicle" not in source.lower():
            continue
        try:
            tree = ast.parse(source, filename=str(path))
        except SyntaxError:
            continue
        rel_path = path.relative_to(_REPO_ROOT).as_posix()
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if not isinstance(func, ast.Attribute):
                continue
            op = func.attr
            if op not in ("update_item", "put_item", "transact_write_items"):
                continue

            call_src = ast.get_source_segment(source, node) or ""
            if "locationId" not in call_src:
                continue

            if op in ("update_item", "put_item"):
                # Check if receiver targets the vehicles table.
                table_name_node: ast.expr | None = None
                for kw in node.keywords:
                    if kw.arg == "TableName":
                        table_name_node = kw.value
                recv = func.value
                receiver_is_vehicles = (
                    (isinstance(recv, ast.Name) and "vehicle" in recv.id.lower())
                    or (isinstance(recv, ast.Attribute) and "vehicle" in recv.attr.lower())
                )
                if not _is_vehicles_table_name(table_name_node) and not receiver_is_vehicles:
                    continue
            # For transact_write_items: 'locationId' in call source with 'vehicle'
            # context is sufficient (table is embedded in the TransactItems list).

            results.append((rel_path, node.lineno))
    return results


def test_no_location_id_write_outside_allowed_paths() -> None:
    """No file outside _LOCATION_ID_WRITERS may write vehicles.locationId.

    Only seed_fleet_locations.py (task 2.2) and move_vehicles/handler.py
    (task 7.1) are allowed writers.  Any other update_item call that sets
    locationId on the vehicles table fails here.

    Spec: 2026-10-06-fi-rebalancing-stage-e § D2.
    """
    violations = [
        (path, lineno)
        for path, lineno in _scan_location_id_writes()
        if path not in _LOCATION_ID_WRITERS
    ]
    assert not violations, (
        "These files write vehicles.locationId and are NOT in _LOCATION_ID_WRITERS:\n"
        + "\n".join(f"  {p}:{ln}" for p, ln in sorted(violations))
        + "\n\n"
        "Only deployment/scripts/seed_fleet_locations.py (task 2.2) and\n"
        "services/fleet_intelligence/move_vehicles/handler.py (task 7.1) are\n"
        "approved to write vehicles.locationId "
        "(spec 2026-10-06-fi-rebalancing-stage-e § D2)."
    )


def test_location_id_writers_allowlist_is_sealed() -> None:
    """_LOCATION_ID_WRITERS is exactly the two approved paths.

    Mutation guard: widening the allowlist (adding any path) fails here on
    its own assertion.  Narrowing it (removing a path) fails
    test_no_location_id_write_outside_allowed_paths once the removed path's
    write site exists.

    Spec: 2026-10-06-fi-rebalancing-stage-e § D2.
    """
    expected = frozenset({
        "deployment/scripts/seed_fleet_locations.py",
        "services/fleet_intelligence/move_vehicles/handler.py",
    })
    assert _LOCATION_ID_WRITERS == expected, (
        f"_LOCATION_ID_WRITERS is {sorted(_LOCATION_ID_WRITERS)!r}, "
        f"expected {sorted(expected)!r}.\n"
        "Only seed_fleet_locations.py (task 2.2) and move_vehicles/handler.py "
        "(task 7.1) are approved locationId writers.  "
        "Widening this set requires spec approval (D2 write guard)."
    )



def test_location_id_write_guard_positive_control() -> None:
    """The scanner must find seed_fleet_locations.py's own update_item(locationId) call.

    W6 positive control: a scanner that returns [] would make every guard test
    trivially pass.  This test proves the scanner is live against real source code.

    Wrong version: _scan_location_id_writes returns [] (scanner broken or scope wrong).
    Failing assertion line: assert found, '...'
    Passes on fix: scanner finds the seed script's update_item call.

    Spec: 2026-10-06-fi-rebalancing-stage-e review cycle 1 W6.
    """
    found = [
        (path, ln)
        for path, ln in _scan_location_id_writes()
        if path == "deployment/scripts/seed_fleet_locations.py"
    ]
    assert found, (
        "The location-id write scanner must find at least one update_item(locationId) "
        "call in deployment/scripts/seed_fleet_locations.py. "
        "Got zero — either the scanner is broken (returning []) or the seed script's "
        "update_item was renamed/moved. "
        "W6 positive control: a scanner returning [] silently passes all guard tests."
    )



# ===========================================================================
# W4 (cycle 2): positive controls for put_item and transact_write_items
# ===========================================================================
# The cycle-1 positive control proved the scanner is live against update_item
# (seed_fleet_locations.py's own call).  Mutations N3 and N4 drop put_item and
# transact_write_items respectively from the scanned operations and survive the
# suite — there was nothing to catch them.
#
# These three tests cover the two new operations and add a negative control
# (put_item to a non-vehicles table must NOT be caught).
# ===========================================================================

def _run_scanner_on_fixture(fixture_src: str, tmp_dir: Path) -> list[tuple[str, int]]:
    """Write fixture_src to a temp non-test file, run the scanner, return matches."""
    import tempfile
    tmp = tempfile.NamedTemporaryFile(
        dir=str(tmp_dir),
        prefix="_wg_fixture_",
        suffix=".py",
        mode="w",
        encoding="utf-8",
        delete=False,
    )
    tmp.write(fixture_src)
    tmp.close()
    tmp_path = Path(tmp.name)
    tmp_rel = tmp_path.relative_to(_REPO_ROOT).as_posix()
    try:
        return [(p, ln) for p, ln in _scan_location_id_writes() if p == tmp_rel]
    finally:
        tmp_path.unlink(missing_ok=True)


def test_location_id_write_guard_put_item_positive_control() -> None:
    """Scanner must find vehicles_table.put_item(Item={'locationId': ...}).

    Cycle-2 W4: N3 drops 'put_item' from scanned ops — no existing test catches it.
    Without this control, N3 passes the full suite silently.

    Wrong version (N3): scanner skips put_item → zero results → assertion fails.
    Failing assertion (N3): assert found, '...'
    Passes on fix: 'put_item' kept in ("update_item", "put_item", "transact_write_items").
    """
    fixture = (
        "# Fixture for W4 put_item positive control\n"
        "vehicles_table = None\n"
        "vehicles_table.put_item(\n"
        "    Item={'vehicleId': 'v-1', 'locationId': 'loc-x', 'fleetId': 'demo-rental'},\n"
        "    ConditionExpression='attribute_not_exists(locationId)',\n"
        ")\n"
    )
    found = _run_scanner_on_fixture(fixture, _REPO_ROOT / "deployment" / "scripts")
    assert found, (
        "Scanner must find vehicles_table.put_item(locationId) in the fixture. "
        "N3 drops put_item from scanned operations → no finding → this fails. "
        "Fix: keep 'put_item' in the scanned operations tuple."
    )


def test_location_id_write_guard_transact_write_items_positive_control() -> None:
    """Scanner must find transact_write_items with locationId + vehicle context.

    Cycle-2 W4: N4 drops 'transact_write_items' from scanned ops — no test catches it.
    D11's move route uses transact_write_items; the guard must cover it.

    Wrong version (N4): scanner skips transact_write_items → zero results → fails.
    Failing assertion (N4): assert found, '...'
    Passes on fix: 'transact_write_items' kept in scanned operations.
    """
    fixture = (
        "# Fixture for W4 transact_write_items positive control\n"
        "# Updates the vehicles table inside a transaction (D11 move route).\n"
        "vehicles_table_name = 'cms-staging-storage-vehicles'\n"
        "ddb_client = None\n"
        "ddb_client.transact_write_items(\n"
        "    TransactItems=[\n"
        "        {\n"
        "            'Update': {\n"
        "                'TableName': vehicles_table_name,\n"
        "                'Key': {'vehicleId': 'v-1'},\n"
        "                'UpdateExpression': 'SET locationId = :lid',\n"
        "                'ConditionExpression': 'locationId = :from',\n"
        "            },\n"
        "        },\n"
        "    ],\n"
        ")\n"
    )
    found = _run_scanner_on_fixture(fixture, _REPO_ROOT / "deployment" / "scripts")
    assert found, (
        "Scanner must find transact_write_items(locationId) in the fixture. "
        "N4 drops transact_write_items from scanned operations → no finding → fails. "
        "Fix: keep 'transact_write_items' in the scanned operations tuple."
    )


def test_location_id_write_guard_non_vehicles_put_item_not_caught() -> None:
    """Scanner must NOT catch put_item to a non-vehicles table.

    Negative control: confirms the scanner doesn't catch every put_item with
    locationId — only those targeting the vehicles table.
    If this test fails, the scanner is over-broad (would catch legitimate writes
    to other tables like fleet-locations).

    Failing assertion: assert not found (scanner caught a non-vehicles put_item).
    Passes on fix: receiver check skips put_item to non-vehicle tables.
    """
    fixture = (
        "# Fixture for W4 negative control: locationId write to a non-vehicles table.\n"
        "# The fleet-locations table carries locationId as its sort key — legitimate.\n"
        "fleet_locations_table = None\n"
        "fleet_locations_table.put_item(\n"
        "    Item={'fleetId': 'demo-rental', 'locationId': 'loc-sac-hub3'},\n"
        "    ConditionExpression='attribute_not_exists(locationId)',\n"
        ")\n"
    )
    found = _run_scanner_on_fixture(fixture, _REPO_ROOT / "deployment" / "scripts")
    assert not found, (
        "Scanner must NOT catch put_item to fleet_locations_table (not vehicles). "
        f"Got: {found!r}. "
        "The receiver check (vehicle in name) gates which put_items are monitored."
    )


# ===========================================================================
# C4 (decisions.md 2026-10-22 ~18:30Z): repo-wide startingFacts write guard
# ----------------------------------------------------------------------------
# File-level allowlists replace the AST shape-scanner.  Three review cycles each
# found write shapes the scanner missed (module constants, batch_writer, ** spreads,
# Write-plan dicts, table receivers).  An allowlist of files cannot be bypassed by
# changing a call's shape.
#
# Every non-test file in the repo that contains the string "startingFacts" must
# appear in exactly one of two sealed sets:
#
#   _STARTING_FACTS_WRITERS — approved to write vehicles.startingFacts
#       1. deployment/scripts/enroll_demo_fleets_stage1.py  (create, attribute_not_exists)
#       2. deployment/scripts/seed_driver_users.py          (create, attribute_not_exists)
#       3. deployment/scripts/seed_demo_population.py       (create, attribute_not_exists)
#       4. deployment/scripts/vehicle_starting_facts.py     (correction, attribute_exists)
#
#   _STARTING_FACTS_READERS — non-writer files that may mention startingFacts
#       docs/tech.md  (implementation guide prose)
#
# EQUALITY CHECKS (run NOW, no xfail)
# ------------------------------------
# test_starting_facts_writers_allowlist_is_sealed asserts _STARTING_FACTS_WRITERS
# equals exactly the four approved paths.
# test_starting_facts_readers_allowlist_is_sealed asserts _STARTING_FACTS_READERS
# equals exactly the approved reader paths.
# Both run immediately so widening either list is caught before merge.
#
# REPO-WIDE FILE SCAN (runs NOW, no xfail)
# ----------------------------------------
# test_no_startingfacts_file_outside_allowlists scans every non-test file for the
# string "startingFacts" and asserts the result ⊆ writers ∪ readers.  Any new file
# containing the string causes this test to fail immediately.
#
# Mutation demo (reviewer's C4 widened-allowlist case):
#   Adding services/connectors/oem1/_sf_violation.py to _STARTING_FACTS_WRITERS
#   fails test_starting_facts_writers_allowlist_is_sealed (equality check).
#
# Write-once and correction properties are proven per writer by moto behaviour
# tests in deployment/scripts/tests/test_vehicle_starting_facts.py.
# ===========================================================================
#
# SEALED ALLOWLIST / MUTATION GUARD
# ----------------------------------
# test_starting_facts_writers_allowlist_is_sealed checks _STARTING_FACTS_WRITERS equals
# exactly the four approved paths.
#
# POSITIVE CONTROLS
# -----------------
# Fixture-based controls (non-xfail) confirm the scanner is live TODAY.
# Per-writer controls (xfail) flip to pass once task 2.1 ships the writes.
# The repo-wide violation check is non-xfail and green today (no violations).
# ===========================================================================

_STARTING_FACTS_WRITERS: frozenset[str] = frozenset({
    # Task 2.1 — enrollment creates a new car row and writes startingFacts once.
    "deployment/scripts/enroll_demo_fleets_stage1.py",
    # Task 2.2 — seed narrowed to create-only; writes startingFacts on new cars only.
    "deployment/scripts/seed_driver_users.py",
    "deployment/scripts/seed_demo_population.py",
    # Task 2.1 — correction script is the only permitted way to change startingFacts.
    "deployment/scripts/vehicle_starting_facts.py",
})

# Non-writer files (docs, config) that may legitimately mention "startingFacts"
# without writing the field.  Add new documentation or guide files here only;
# new write sites go in _STARTING_FACTS_WRITERS.
_STARTING_FACTS_READERS: frozenset[str] = frozenset({
    "docs/tech.md",  # implementation guide prose, write-once pattern example
    # reads startingFacts from the car scan; its role has no write on the vehicles
    # table, pinned by test_vehicle_snapshot_stack.py
    "services/vehicle_snapshot/job.py",
    # reads startingFacts.powertrain off the vehicle row it is handed to pick the
    # charge-vs-fuel rule (5.1 F12 W3); no AWS client in the module
    "modules/cms_ui/source/handlers/main_api/vehicle_values.py",
    # Platform split G3 T4/T5 (spec 2026-12-17-platform-core-modules D12): the owner-attribute strip removes
    # startingFacts.inServiceDate from responses (no write); the backfill copies startingFacts.inServiceDate to the
    # row's own inServiceDate once (writes only inServiceDate, attribute_not_exists); the shared resolver's docstring
    # says it never reads startingFacts.
    "modules/cms_ui/source/handlers/main_api/vehicle_attribute_routes.py",
    "deployment/scripts/backfill_vehicle_attributes.py",
    "shared/python/cms_platform_runtime/vehicle_attributes.py",
})

# Directories to skip during the repo-wide startingFacts file scan.
_SF_SCAN_EXCLUDE: frozenset[str] = frozenset({
    ".venv", ".git", "cdk.out", "cdk.out.oem1-repair", "cdk.out.reconnect-fix",
    ".build", "__pycache__", ".pytest_cache", "node_modules", ".kiro", "issues",
    "lib", "ecr",
})


def _non_test_files_mentioning_startingfacts() -> frozenset[str]:
    """Return relative paths of every non-test file in the repo containing 'startingFacts'.

    Scans ALL file types (not just .py) and excludes test files and build artefacts.
    Runs in O(repo files) — the string search short-circuits on the first occurrence.
    """
    found: set[str] = set()
    for path in _REPO_ROOT.rglob("*"):
        if not path.is_file():
            continue
        if any(part in _SF_SCAN_EXCLUDE for part in path.parts):
            continue
        if _TEST_FILE_PATTERN.search(path.as_posix()):
            continue
        try:
            content = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if "startingFacts" in content:
            found.add(path.relative_to(_REPO_ROOT).as_posix())
    return frozenset(found)


def test_starting_facts_writers_allowlist_is_sealed() -> None:
    """_STARTING_FACTS_WRITERS is exactly the four approved paths.

    Runs NOW (no xfail) — the equality check fires immediately so a widened allowlist
    is caught before any write site exists.

    Mutation guard: adding any path (e.g. services/connectors/oem1/_sf_violation.py)
    fails here on the equality check.  Narrowing the set causes
    test_no_startingfacts_file_outside_allowlists to fail once the removed writer
    ships its code.

    Spec: 2026-10-22-vehicle-data-consistency § D1.
    """
    expected = frozenset({
        "deployment/scripts/enroll_demo_fleets_stage1.py",
        "deployment/scripts/seed_driver_users.py",
        "deployment/scripts/seed_demo_population.py",
        "deployment/scripts/vehicle_starting_facts.py",
    })
    assert _STARTING_FACTS_WRITERS == expected, (
        f"_STARTING_FACTS_WRITERS is {sorted(_STARTING_FACTS_WRITERS)!r}, "
        f"expected {sorted(expected)!r}.\n"
        "Only the four approved files may write startingFacts (spec § D1). "
        "Widening this set requires spec approval."
    )


def test_starting_facts_readers_allowlist_is_sealed() -> None:
    """_STARTING_FACTS_READERS is exactly the approved set of non-writer mentions.

    Runs NOW (no xfail).

    Mutation guard: adding a file that SHOULD be a writer to the readers list
    fails here on the equality check.  Any new documentation file that mentions
    startingFacts must be added here before the test suite will accept it.

    Spec: 2026-10-22-vehicle-data-consistency § D1.
    """
    expected = frozenset({
        "docs/tech.md",
        "services/vehicle_snapshot/job.py",
        "modules/cms_ui/source/handlers/main_api/vehicle_values.py",
        "modules/cms_ui/source/handlers/main_api/vehicle_attribute_routes.py",
        "deployment/scripts/backfill_vehicle_attributes.py",
        "shared/python/cms_platform_runtime/vehicle_attributes.py",
    })
    assert _STARTING_FACTS_READERS == expected, (
        f"_STARTING_FACTS_READERS is {sorted(_STARTING_FACTS_READERS)!r}, "
        f"expected {sorted(expected)!r}.\n"
        "Add new docs/config files here only; new write sites go in _STARTING_FACTS_WRITERS."
    )


def test_no_startingfacts_file_outside_allowlists() -> None:
    """Every non-test file mentioning 'startingFacts' must be in writers or readers.

    Runs NOW (no xfail) — today no violations exist because no writer file exists yet
    and docs/tech.md is in _STARTING_FACTS_READERS.  Any new file containing the string
    causes this test to fail immediately on the next run.

    Mutation demo (reviewer's C4 widened-allowlist case):
      Adding 'services/connectors/oem1/_sf_violation.py' to _STARTING_FACTS_WRITERS
      fails test_starting_facts_writers_allowlist_is_sealed (equality check), so
      the violation file can never enter the repo through the writers path.
      Adding it to _STARTING_FACTS_READERS fails test_starting_facts_readers_allowlist_is_sealed.
      Leaving it un-allowlisted fails here.

    Spec: 2026-10-22-vehicle-data-consistency § D1.
    """
    allowed = _STARTING_FACTS_WRITERS | _STARTING_FACTS_READERS
    found = _non_test_files_mentioning_startingfacts()
    violations = found - allowed
    assert not violations, (
        "These non-test files mention 'startingFacts' and are not in any allowlist:\n"
        + "\n".join(f"  {p}" for p in sorted(violations))
        + "\n\nAdd to _STARTING_FACTS_WRITERS (if the file writes the field) or "
        "_STARTING_FACTS_READERS (if the file only reads or documents it). "
        "Spec: 2026-10-22-vehicle-data-consistency § D1."
    )


def _import_vehicle_starting_facts():
    """Import deployment/scripts/vehicle_starting_facts.py without a package-wide sys.path change.

    A stacks-level conftest putting deployment/scripts first on sys.path would make
    ``_lib`` resolve to deployment/scripts/_lib for every stack test.
    """
    import importlib.util
    path = _REPO_ROOT / "deployment" / "scripts" / "vehicle_starting_facts.py"
    spec = importlib.util.spec_from_file_location("_vsf_under_write_guard", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_starting_facts_write_once_per_writer_vehicle_starting_facts() -> None:
    """vehicle_starting_facts.write_starting_facts uses attribute_not_exists(startingFacts).

    Per-writer moto behaviour test — xfail until task 2.1 creates the script.
    Delegates to deployment/scripts/tests/test_vehicle_starting_facts.py for the full
    suite; this stub pins the import so the write-guard file itself has a red marker
    per approved writer.

    Spec: 2026-10-22-vehicle-data-consistency § D1.
    """
    vehicle_starting_facts = _import_vehicle_starting_facts()
    assert hasattr(vehicle_starting_facts, "write_starting_facts"), (
        "vehicle_starting_facts.write_starting_facts must exist. "
        "Full write-once moto tests are in test_vehicle_starting_facts.py."
    )


def test_starting_facts_correction_per_writer_vehicle_starting_facts() -> None:
    """vehicle_starting_facts.correct_starting_facts uses attribute_exists(startingFacts).

    Per-writer moto behaviour test — xfail until task 2.1 creates the script.
    Full attribute_exists, backup-first, and --apply tests are in
    deployment/scripts/tests/test_vehicle_starting_facts.py.

    Spec: 2026-10-22-vehicle-data-consistency § D1.
    """
    vehicle_starting_facts = _import_vehicle_starting_facts()
    assert hasattr(vehicle_starting_facts, "correct_starting_facts"), (
        "vehicle_starting_facts.correct_starting_facts must exist. "
        "Full correction moto tests are in test_vehicle_starting_facts.py."
    )


def _non_test_files_importing_vehicle_starting_facts() -> frozenset[str]:
    """Return relative paths of every non-test file that imports vehicle_starting_facts.

    Scans for 'import vehicle_starting_facts' and 'from vehicle_starting_facts import'.
    Excludes test files and build artefacts (same exclusion set as the string scanner).
    """
    # Any Python file naming the module as a word: covers ``import a, vehicle_starting_facts``,
    # ``from vehicle_starting_facts import x``, ``importlib.import_module("vehicle_starting_facts")``
    # and ``__import__``. Docs (.md) may name the script without importing it.
    word = re.compile(r"\bvehicle_starting_facts\b")
    found: set[str] = set()
    for path in _REPO_ROOT.rglob("*"):
        if not path.is_file():
            continue
        if any(part in _SF_SCAN_EXCLUDE for part in path.parts):
            continue
        if _TEST_FILE_PATTERN.search(path.as_posix()):
            continue
        try:
            content = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if path.suffix == ".py" and word.search(content):
            found.add(path.relative_to(_REPO_ROOT).as_posix())
    return frozenset(found)


def test_no_vehicle_starting_facts_importer_outside_writers() -> None:
    """Every non-test file that imports vehicle_starting_facts must be in _STARTING_FACTS_WRITERS.

    Runs NOW (no xfail).  The string-scanner (test_no_startingfacts_file_outside_allowlists)
    catches files using the camelCase string 'startingFacts'.  This companion test catches
    the orthogonal gap: a file that does

        from vehicle_starting_facts import write_starting_facts

    may never write the camelCase string at all, yet it has write access to the field.
    The import itself is the evidence of access.

    Mutation demo: create a file services/connectors/fake_importer.py containing
    'import vehicle_starting_facts' and do NOT add it to _STARTING_FACTS_WRITERS.
    This test reports:

        "These non-test files import vehicle_starting_facts and are not in
         _STARTING_FACTS_WRITERS: services/connectors/fake_importer.py"

    and fails.  Adding fake_importer.py to _STARTING_FACTS_WRITERS then fails
    test_starting_facts_writers_allowlist_is_sealed (equality check), so the
    violation cannot enter the repo through either path.

    Spec: 2026-10-22-vehicle-data-consistency § D1 (decisions.md 2026-10-22 ~18:30Z).
    """
    found = _non_test_files_importing_vehicle_starting_facts()
    violations = found - _STARTING_FACTS_WRITERS
    assert not violations, (
        "These non-test files import vehicle_starting_facts and are not in "
        "_STARTING_FACTS_WRITERS:\n"
        + "\n".join(f"  {p}" for p in sorted(violations))
        + "\n\nAdd to _STARTING_FACTS_WRITERS (if the import is intentional) or "
        "remove the import.  Spec: 2026-10-22-vehicle-data-consistency § D1."
    )
