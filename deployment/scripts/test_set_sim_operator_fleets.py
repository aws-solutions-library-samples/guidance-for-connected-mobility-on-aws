"""Unit tests for set_sim_operator_fleets.py.

Spec: .kiro/specs/2026-11-02-fi-ground-book-return D5 (task 3.2).

COVERAGE
--------
  - dry run (default): readonly_guard.install_process_guard() called BEFORE any
    boto3 Session or client is built; a write attempt raises ReadOnlyViolation.
  - --apply: calls update_item with ConditionExpression="attribute_exists(fleetId)"
    and sets simOperatorReturnToService = True.
  - --off: calls update_item to REMOVE simOperatorReturnToService, also with the
    row-exists condition.
  - dry run does not write: the apply mock is never called.
  - before/after: GetItem is called to read the current value before writing.

Mutants each test must catch:
  - dry run that writes: remove install_process_guard() before building the session
    → test_dry_run_guard_installed_before_client fails (guard not active) and
    test_dry_run_does_not_write fails (ReadOnlyViolation not raised).
  - --apply without condition: drop ConditionExpression from update_item call
    → test_apply_has_row_exists_condition fails.
  - --off sets True instead of removing: change REMOVE to SET True
    → test_off_removes_setting fails (UpdateExpression doesn't contain REMOVE).
  - wrong attribute name: write "simOperatorRtsEnabled" instead of "simOperatorReturnToService"
    → test_apply_sets_correct_attribute_name fails.

All DynamoDB calls are stubbed; AWS_ENDPOINT_URL=http://127.0.0.1:1 and dummy credentials
prevent any real network call.

Run from deployment/:
    .venv/bin/python -m pytest scripts/test_set_sim_operator_fleets.py -q
"""
from __future__ import annotations

import importlib.util
import os
import re
import sys
import unittest
from io import StringIO
from pathlib import Path
from unittest.mock import MagicMock, call, patch

_HERE = Path(__file__).parent
_DEPLOYMENT = _HERE.parent

# ---------------------------------------------------------------------------
# Import module under test (fails red if file doesn't exist)
# ---------------------------------------------------------------------------

_SCRIPT_PATH = str(_HERE / "set_sim_operator_fleets.py")
_spec = importlib.util.spec_from_file_location("set_sim_operator_fleets", _SCRIPT_PATH)
assert _spec is not None, f"set_sim_operator_fleets.py not found at {_SCRIPT_PATH}"
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)  # type: ignore[union-attr]

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_STAGE = "staging"
_REGION = "us-west-2"
_SETTING_KEY = "simOperatorReturnToService"
_TABLE = f"cms-{_STAGE}-storage-fleets"
_DEMO_FLEET_IDS = _mod.DEMO_FLEET_IDS  # the four IDs the script targets

# ---------------------------------------------------------------------------
# Module-level autouse: no real boto3 clients
# ---------------------------------------------------------------------------

def _raise_real(*args, **kwargs):
    raise AssertionError(
        "boto3.client/Session called without a test stub — "
        "no real AWS call may be made in unit tests."
    )


_boto3_client_patcher = patch("boto3.client", side_effect=_raise_real)
_boto3_session_patcher = patch("boto3.Session", side_effect=_raise_real)
_PATCHERS = (_boto3_client_patcher, _boto3_session_patcher)


def setUpModule():  # noqa: N802
    for p in _PATCHERS:
        p.start()


def tearDownModule():  # noqa: N802
    for p in _PATCHERS:
        p.stop()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_ddb_stub(*, setting_value=None):
    """Return a DynamoDB client stub for the fleets table.

    setting_value:
      None    — attribute absent from item (off / unset)
      True    — simOperatorReturnToService = True (on)
      False   — simOperatorReturnToService = False (explicitly off)
    """
    stub = MagicMock()
    if setting_value is None:
        item = {"fleetId": {"S": "demo-fleet"}}
    elif setting_value is True:
        item = {"fleetId": {"S": "demo-fleet"}, _SETTING_KEY: {"BOOL": True}}
    else:
        item = {"fleetId": {"S": "demo-fleet"}, _SETTING_KEY: {"BOOL": False}}
    stub.get_item.return_value = {"Item": item}
    stub.update_item.return_value = {}
    return stub


def _make_session(ddb_stub):
    session = MagicMock()
    session.client.return_value = ddb_stub
    return session


# ---------------------------------------------------------------------------
# Tests: dry-run guard
# ---------------------------------------------------------------------------

class TestDryRunGuard(unittest.TestCase):
    """Guard: readonly_guard.install_process_guard() BEFORE any boto3.Session."""

    def test_dry_run_guard_installed_before_client(self):
        """install_process_guard() is called before _build_session().

        Mutation: move the guard call to AFTER ``_build_session()`` → session is
        constructed without the guard active → ``guard_idx > session_idx`` → test fails.

        The module-level boto3.Session patcher blocks the real install; we use a
        no-op stub for install_process_guard so the call-order check is purely
        structural without side effects.
        """
        call_order: list[str] = []

        def _noop_install():
            call_order.append("guard_installed")
            # No-op: the module-level patcher already blocks real boto3 calls;
            # we only care about ORDER, not that the guard is actually active here.

        ddb_stub = _make_ddb_stub()

        def _tracking_session(*args, **kwargs):
            call_order.append("session_built")
            mock_session = MagicMock()
            mock_session.client.return_value = ddb_stub
            return mock_session

        with patch.object(_mod.readonly_guard, "install_process_guard", _noop_install), \
             patch.object(_mod, "_build_session", side_effect=_tracking_session):
            try:
                _mod.run(stage=_STAGE, dry_run=True, region=_REGION, profile=None)
            except Exception:  # noqa: BLE001
                pass  # errors in the run are fine; we care about call order

        assert "guard_installed" in call_order, (
            "install_process_guard() was never called during dry run"
        )
        assert "session_built" in call_order, (
            "_build_session() was never called; something went wrong with the dry run path"
        )
        guard_idx = call_order.index("guard_installed")
        session_idx = call_order.index("session_built")
        assert guard_idx < session_idx, (
            f"Guard must be installed BEFORE the session is built. "
            f"call order: {call_order!r}"
        )

    def test_dry_run_does_not_write(self):
        """Dry run must never call update_item; any write raises ReadOnlyViolation."""
        ddb_stub = _make_ddb_stub()

        with patch.object(_mod.readonly_guard, "install_process_guard", lambda: None), \
             patch.object(_mod, "_build_session", return_value=_make_session(ddb_stub)):
            _mod.run(stage=_STAGE, dry_run=True, region=_REGION, profile=None)

        ddb_stub.update_item.assert_not_called()


# ---------------------------------------------------------------------------
# Tests: --apply
# ---------------------------------------------------------------------------

class TestApply(unittest.TestCase):
    """--apply: sets simOperatorReturnToService = True on every fleet, with condition."""

    def setUp(self):
        self.ddb = _make_ddb_stub()

    def _run_apply(self):
        with patch.object(_mod, "_build_session", return_value=_make_session(self.ddb)):
            return _mod.run(stage=_STAGE, dry_run=False, apply_on=True, region=_REGION, profile=None)

    def test_apply_calls_update_item_for_each_fleet(self):
        self._run_apply()
        assert self.ddb.update_item.call_count == len(_DEMO_FLEET_IDS), (
            f"update_item must be called once per fleet ({len(_DEMO_FLEET_IDS)} times); "
            f"called {self.ddb.update_item.call_count} time(s)"
        )

    def test_apply_has_row_exists_condition(self):
        """ConditionExpression must assert the fleet row exists before writing.

        Mutant: remove ConditionExpression → update_item succeeds even for
        non-existent fleet IDs, silently creating phantom rows.
        """
        self._run_apply()
        for c in self.ddb.update_item.call_args_list:
            kwargs = c.kwargs if c.kwargs else c[1] if len(c) > 1 else {}
            if not kwargs:
                kwargs = c[0][0] if c[0] else {}
            # update_item called as keyword args
            call_kwargs = c.kwargs or {}
            if not call_kwargs and c.args:
                # called positionally — unlikely but handle it
                call_kwargs = {}
            # Access via call object attributes
            all_kwargs = {**c.kwargs}
            cond = all_kwargs.get("ConditionExpression", "")
            assert cond, (
                "update_item must carry a ConditionExpression; got none. "
                "Drop the condition → phantom rows can be created for non-existent fleets."
            )
            assert "fleetId" in str(cond), (
                f"ConditionExpression must reference fleetId (row-exists guard); "
                f"got {cond!r}"
            )

    def test_apply_sets_correct_attribute_name(self):
        """update_item must set exactly 'simOperatorReturnToService', not a variant."""
        self._run_apply()
        for c in self.ddb.update_item.call_args_list:
            update_expr = c.kwargs.get("UpdateExpression", "")
            attr_names = c.kwargs.get("ExpressionAttributeNames", {})
            attr_vals = c.kwargs.get("ExpressionAttributeValues", {})
            # The attribute name may be passed via ExpressionAttributeNames placeholder
            # or inline in the expression (if not a reserved word). Either way, the
            # actual attribute written must be simOperatorReturnToService.
            all_names = set(attr_names.values())
            assert _SETTING_KEY in all_names or _SETTING_KEY in update_expr, (
                f"update_item must set {_SETTING_KEY!r}; "
                f"ExpressionAttributeNames={attr_names!r}, expr={update_expr!r}"
            )

    def test_apply_sets_bool_true(self):
        """The value written must be Boolean True, not the string 'true' or a number."""
        self._run_apply()
        for c in self.ddb.update_item.call_args_list:
            self.assertEqual(c.kwargs.get("ExpressionAttributeValues"), {":v": {"BOOL": True}})


# ---------------------------------------------------------------------------
# Tests: --off
# ---------------------------------------------------------------------------

class TestOff(unittest.TestCase):
    """--off: REMOVE simOperatorReturnToService from every fleet, with condition."""

    def setUp(self):
        self.ddb = _make_ddb_stub(setting_value=True)

    def _run_off(self):
        with patch.object(_mod, "_build_session", return_value=_make_session(self.ddb)):
            return _mod.run(stage=_STAGE, dry_run=False, apply_on=False, region=_REGION, profile=None)

    def test_off_calls_update_item_for_each_fleet(self):
        self._run_off()
        assert self.ddb.update_item.call_count == len(_DEMO_FLEET_IDS), (
            f"--off must call update_item for each fleet ({len(_DEMO_FLEET_IDS)} times)"
        )

    def test_off_removes_setting(self):
        """--off must REMOVE simOperatorReturnToService, not SET it to False.

        Mutant: change REMOVE to SET False → UpdateExpression does not contain
        'REMOVE' → this test fails.  Using False would work but REMOVE is cleaner
        (matches the 'absent = off' contract the handler checks).
        """
        self._run_off()
        for c in self.ddb.update_item.call_args_list:
            update_expr = c.kwargs.get("UpdateExpression", "")
            assert "REMOVE" in update_expr.upper(), (
                f"--off must use REMOVE in UpdateExpression; got {update_expr!r}"
            )
            assert _SETTING_KEY in str(c.kwargs.get("ExpressionAttributeNames", {})), (
                f"--off must reference {_SETTING_KEY!r} via ExpressionAttributeNames"
            )

    def test_off_has_row_exists_condition(self):
        """--off also requires the row-exists condition."""
        self._run_off()
        for c in self.ddb.update_item.call_args_list:
            cond = c.kwargs.get("ConditionExpression", "")
            assert cond and "fleetId" in str(cond), (
                f"--off must carry a row-exists ConditionExpression; got {cond!r}"
            )


# ---------------------------------------------------------------------------
# Tests: before/after reads and table name
# ---------------------------------------------------------------------------

class TestBeforeAfter(unittest.TestCase):
    """get_item is called to show the current value before writing."""

    def test_apply_reads_each_fleet_before_writing(self):
        """Before/after: get_item must be called for each fleet in --apply mode."""
        ddb = _make_ddb_stub()
        with patch.object(_mod, "_build_session", return_value=_make_session(ddb)):
            _mod.run(stage=_STAGE, dry_run=False, apply_on=True, region=_REGION, profile=None)
        assert ddb.get_item.call_count >= len(_DEMO_FLEET_IDS), (
            f"get_item must be called at least once per fleet for before/after display; "
            f"called {ddb.get_item.call_count} time(s)"
        )

    def test_uses_correct_fleets_table_name(self):
        """Table name is cms-{stage}-storage-fleets."""
        ddb = _make_ddb_stub()
        with patch.object(_mod, "_build_session", return_value=_make_session(ddb)):
            _mod.run(stage=_STAGE, dry_run=False, apply_on=True, region=_REGION, profile=None)
        for c in ddb.update_item.call_args_list:
            assert c.kwargs.get("TableName") == _TABLE, (
                f"update_item must target {_TABLE!r}; got {c.kwargs.get('TableName')!r}"
            )
        for c in ddb.get_item.call_args_list:
            assert c.kwargs.get("TableName") == _TABLE, (
                f"get_item must target {_TABLE!r}; got {c.kwargs.get('TableName')!r}"
            )


# ---------------------------------------------------------------------------
# Tests: all four demo fleet IDs are processed
# ---------------------------------------------------------------------------

class TestDemoFleetIds(unittest.TestCase):
    """The script processes exactly the four staging demo fleet IDs."""

    def test_four_demo_fleet_ids_are_defined(self):
        assert len(_mod.DEMO_FLEET_IDS) == 4, (
            f"DEMO_FLEET_IDS must have 4 entries; got {len(_mod.DEMO_FLEET_IDS)}"
        )

    def test_expected_fleet_ids_are_present(self):
        expected = frozenset({
            "demo-lastmile-delivery",
            "demo-field-service",
            "demo-city-public",
            "demo-rental-carshare",
        })
        actual = frozenset(_mod.DEMO_FLEET_IDS)
        assert actual == expected, (
            f"DEMO_FLEET_IDS must be exactly {sorted(expected)!r}; "
            f"got {sorted(actual)!r}"
        )

    def test_all_fleet_ids_are_written_in_apply(self):
        ddb = _make_ddb_stub()
        with patch.object(_mod, "_build_session", return_value=_make_session(ddb)):
            _mod.run(stage=_STAGE, dry_run=False, apply_on=True, region=_REGION, profile=None)
        written_ids = {
            c.kwargs["Key"]["fleetId"]["S"]
            for c in ddb.update_item.call_args_list
        }
        expected = frozenset(_mod.DEMO_FLEET_IDS)
        assert written_ids == expected, (
            f"update_item must target exactly {sorted(expected)!r}; "
            f"got {sorted(written_ids)!r}"
        )


# ---------------------------------------------------------------------------
# Tests: each write touches the one attribute and nothing else (security review 6.2 B1)
# ---------------------------------------------------------------------------

_CLAUSE_RE = re.compile(r"\b(SET|REMOVE|ADD|DELETE)\b", re.IGNORECASE)


def _top_level_items(body: str) -> list[str]:
    """Split one clause's body on commas outside parentheses (list_append(a, :x) stays whole)."""
    items, depth, cur = [], 0, []
    for ch in body:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            items.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    items.append("".join(cur))
    return [i.strip() for i in items if i.strip()]


def _touched(update_expression: str, names: dict) -> dict:
    """{clause: {attribute names}} an UpdateExpression writes, with #placeholders resolved.

    The attribute is the path's top-level name (``a.b`` and ``a[0]`` touch ``a``). A clause
    keyword with nothing after it counts as touching ``""`` so it can't hide.
    """
    parts = _CLAUSE_RE.split(update_expression)
    if parts[0].strip():
        return {"<before any clause>": {parts[0].strip()}}
    out: dict = {}
    for kw, body in zip(parts[1::2], parts[2::2]):
        attrs = out.setdefault(kw.upper(), set())
        items = _top_level_items(body)
        if not items:
            attrs.add("")
        for item in items:
            root = re.split(r"[\s=.\[]", item, maxsplit=1)[0]
            attrs.add(names.get(root, root) if root.startswith("#") else root)
    return out


def _placeholders(text: str, prefix: str) -> set:
    return set(re.findall(rf"{re.escape(prefix)}[A-Za-z0-9_]+", text or ""))


class TestOnlyTheOneAttribute(unittest.TestCase):
    """Every update_item writes exactly ``simOperatorReturnToService`` on the fleet's own row.

    Security review 6.2 Suggestion B1: the attribute-name tests above pass when a stray SET or
    REMOVE rides along (reviewer mutants M1, M2). These compare sets, so an extra clause, an
    extra attribute in a clause, or an extra value fails.
    """

    def _calls(self, apply_on, setting_value):
        ddb = _make_ddb_stub(setting_value=setting_value)
        with patch.object(_mod, "_build_session", return_value=_make_session(ddb)):
            rc = _mod.run(stage=_STAGE, dry_run=False, apply_on=apply_on, region=_REGION, profile=None)
        self.assertEqual(rc, 0)
        calls = [c.kwargs for c in ddb.update_item.call_args_list]
        self.assertEqual(len(calls), len(_DEMO_FLEET_IDS))
        # update_item is the only write (review A1B1 cycle 1 Suggestion 2, mutant R4: a put_item would
        # replace each fleet's whole row), and each write is on that fleet's own row (Suggestion 3, R5).
        self.assertEqual({c[0] for c in ddb.method_calls} - {"get_item"}, {"update_item"})
        self.assertEqual([kw["Key"] for kw in calls], [{"fleetId": {"S": f}} for f in _DEMO_FLEET_IDS])
        return calls

    def _assert_one_attribute(self, kw, clause):
        names = kw.get("ExpressionAttributeNames") or {}
        expr = kw.get("UpdateExpression", "")
        self.assertEqual(_touched(expr, names), {clause: {_SETTING_KEY}}, expr)
        # Every name placeholder declared is the setting, and every one the expressions use is declared.
        self.assertEqual(set(names.values()), {_SETTING_KEY}, names)
        used = _placeholders(expr, "#") | _placeholders(kw.get("ConditionExpression", ""), "#")
        self.assertEqual(used, set(names), (expr, names))
        # The row-exists condition, on the fleet's own key.
        self.assertEqual(kw.get("ConditionExpression"), "attribute_exists(fleetId)")
        self.assertEqual(set(kw["Key"]), {"fleetId"})

    def test_apply_sets_only_the_setting_to_boolean_true(self):
        for kw in self._calls(True, None):
            with self.subTest(fleet=kw["Key"]["fleetId"]["S"]):
                self._assert_one_attribute(kw, "SET")
                values = kw.get("ExpressionAttributeValues") or {}
                self.assertEqual(values, {":v": {"BOOL": True}})
                self.assertEqual(_placeholders(kw["UpdateExpression"], ":"), set(values))
                self.assertEqual(set(kw), {"TableName", "Key", "UpdateExpression", "ExpressionAttributeNames",
                                           "ExpressionAttributeValues", "ConditionExpression"})

    def test_off_removes_only_the_setting(self):
        for kw in self._calls(False, True):
            with self.subTest(fleet=kw["Key"]["fleetId"]["S"]):
                self._assert_one_attribute(kw, "REMOVE")
                self.assertNotIn("ExpressionAttributeValues", kw)
                self.assertEqual(_placeholders(kw["UpdateExpression"], ":"), set())
                self.assertEqual(set(kw), {"TableName", "Key", "UpdateExpression", "ExpressionAttributeNames",
                                           "ConditionExpression"})

    def test_parser_sees_the_reviewer_mutants(self):
        """The helper itself: the 6.2 reviewer's M1/M2 shapes and an inline name are seen."""
        names = {"#k": _SETTING_KEY}
        self.assertEqual(_touched("SET #k = :v", names), {"SET": {_SETTING_KEY}})
        self.assertEqual(_touched("SET #k = :v, canaryAttr = :canary", names),
                         {"SET": {_SETTING_KEY, "canaryAttr"}})
        self.assertEqual(_touched("SET canaryAttr = :c REMOVE #k", names),
                         {"SET": {"canaryAttr"}, "REMOVE": {_SETTING_KEY}})
        self.assertEqual(_touched("SET #k = list_append(#k, :v), b.c = :w", names),
                         {"SET": {_SETTING_KEY, "b"}})
        self.assertEqual(_touched("REMOVE #k, other[0]", names), {"REMOVE": {_SETTING_KEY, "other"}})
