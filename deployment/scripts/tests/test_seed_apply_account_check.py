# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Guards for the --apply / --account-id / stage checks on the three write-capable
seed scripts flagged by security review g2-unreviewed cycle 1.

Scripts covered:
  * ``seed_demo_population.py``      — Warning 1 (prod default + no stage guard, no STS)
  * ``reshape_demo_fleets.py``       — Warning 2 (--stage prod allowed, no STS)
  * ``seed_public_demo_fleet.py``    — Warning 3 (targets prod by design, STS is the sole defence)

What these tests pin (the properties the Warnings describe, not just the presence of a flag):

  1. ``--apply`` without ``--account-id`` exits 2 with a REFUSED message and makes NO
     mutating DynamoDB call. Mutation: delete the ``if not account_id`` branch →
     the ``put_item``/``update_item`` fires, caught here.
  2. ``--apply --account-id X`` with STS returning a different Account exits 2 with a
     REFUSED message naming the wrong account, and makes NO mutating DynamoDB call.
     Mutation: change the comparison to ``account_id in live`` or drop the check →
     the write fires, caught here.
  3. For ``seed_demo_population.py`` and ``reshape_demo_fleets.py``, ``--apply`` with a
     non-staging stage exits 2 with a REFUSED message naming the stage, and makes NO
     mutating DynamoDB call. Mutation: widen ``_ALLOWED_STAGES`` to include ``"prod"``
     or delete the stage check → the write fires, caught here.

Pattern: the Account-check calls ``sts:GetCallerIdentity`` through boto3 before
anything mutating. Each test monkey-patches the module's boto3 Session / client so the
STS answer is deterministic AND spies on every ``put_item`` / ``update_item`` to prove
no mutation leaks past the gate. The gate exits via ``sys.exit(2)``, caught by
``pytest.raises(SystemExit)``.
"""
from __future__ import annotations

import io
import os
import sys
from contextlib import redirect_stderr
from unittest.mock import MagicMock

import pytest

_SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _make_session(sts_account: str):
    """A MagicMock boto3.Session whose sts client reports ``sts_account`` and
    whose dynamodb client/resource records every write.

    The ``mutations`` list is appended to on every ``put_item`` / ``update_item``
    / ``batch_writer`` touch; any assertion that expects "no write happened"
    checks it is empty.
    """
    mutations: list[tuple[str, dict]] = []

    def _record(op: str):
        def _side_effect(**kw):
            mutations.append((op, kw))
            return {}
        return _side_effect

    ddb_client = MagicMock(name="ddb-client")
    ddb_client.put_item.side_effect = _record("put_item")
    ddb_client.update_item.side_effect = _record("update_item")
    # scan is read-only — return an empty page so build_plan paths complete.
    ddb_client.scan.return_value = {"Items": []}

    ddb_resource = MagicMock(name="ddb-resource")
    table = MagicMock(name="ddb-table")
    table.put_item.side_effect = _record("put_item")
    table.update_item.side_effect = _record("update_item")
    table.scan.return_value = {"Items": []}
    batch = MagicMock(name="batch-writer")
    batch.__enter__.return_value = batch
    batch.__exit__.return_value = False
    batch.put_item.side_effect = _record("batch_put_item")
    table.batch_writer.return_value = batch
    ddb_resource.Table.return_value = table

    sts = MagicMock(name="sts-client")
    sts.get_caller_identity.return_value = {"Account": sts_account}

    session = MagicMock(name="session")

    def _client(name, *a, **k):
        if name == "sts":
            return sts
        if name == "dynamodb":
            return ddb_client
        raise AssertionError(f"unexpected client call: {name}")

    session.client.side_effect = _client
    session.resource.return_value = ddb_resource

    return session, mutations


# ===========================================================================
# Warning 1 — seed_demo_population.py
# ===========================================================================


class TestSeedDemoPopulationAccountCheck:
    """``seed_demo_population.py`` --apply must enforce stage ∈ {staging} AND
    --account-id checked against sts:GetCallerIdentity."""

    @pytest.fixture
    def mod(self, monkeypatch):
        """Import the module fresh with boto3 mocked so the module-level
        ``session = boto3.Session(...)`` and ``dynamodb = session.resource(...)``
        don't need credentials. Returns (module, session, mutations)."""
        session, mutations = _make_session(sts_account="111111111111")
        import boto3
        monkeypatch.setattr(boto3, "Session", lambda **kw: session)
        if "seed_demo_population" in sys.modules:
            del sys.modules["seed_demo_population"]
        import importlib
        m = importlib.import_module("seed_demo_population")
        return m, session, mutations

    def test_apply_refuses_without_account_id(self, mod, monkeypatch):
        """--apply with no --account-id MUST exit 2 and MUST NOT write."""
        m, _session, mutations = mod
        # STAGE is read at import from DEPLOYMENT_STAGE (default "prod");
        # override to staging so this test exercises the account-id gate
        # specifically, not the stage gate (that one has its own test below).
        monkeypatch.setattr(m, "STAGE", "staging")
        monkeypatch.setattr(sys, "argv", ["seed_demo_population.py", "--apply"])
        err = io.StringIO()
        with pytest.raises(SystemExit) as exc, redirect_stderr(err):
            m.main()
        assert exc.value.code == 2
        assert "REFUSED" in err.getvalue()
        assert "--account-id" in err.getvalue()
        assert mutations == [], (
            "no mutation must occur before the account-id gate; "
            f"saw: {mutations!r}"
        )

    def test_apply_refuses_wrong_account(self, mod, monkeypatch):
        """--apply --account-id=X with STS=Y exits 2 and MUST NOT write."""
        m, _session, mutations = mod
        # STAGE at import was "prod" (from env) — override to staging so this
        # test exercises the account-id gate specifically, not the stage gate.
        monkeypatch.setattr(m, "STAGE", "staging")
        monkeypatch.setattr(
            sys, "argv",
            ["seed_demo_population.py", "--apply", "--account-id", "987654321098"],
        )
        err = io.StringIO()
        with pytest.raises(SystemExit) as exc, redirect_stderr(err):
            m.main()
        assert exc.value.code == 2
        assert "REFUSED" in err.getvalue()
        # The live account (sts fixture: 111111111111) is named, so an operator
        # can tell "right flag, wrong credentials" from "wrong flag".
        assert "111111111111" in err.getvalue()
        assert "987654321098" in err.getvalue()
        assert mutations == [], (
            "no mutation must occur when the STS account disagrees; "
            f"saw: {mutations!r}"
        )

    def test_apply_refuses_prod_stage(self, mod, monkeypatch):
        """--apply with STAGE != 'staging' exits 2 and MUST NOT write — closes
        the "DEPLOYMENT_STAGE defaults to prod" footgun in the Warning. This
        is the mutation of _ALLOWED_STAGES: widen it to {staging, prod} and
        this test turns red."""
        m, _session, mutations = mod
        monkeypatch.setattr(m, "STAGE", "prod")
        monkeypatch.setattr(
            sys, "argv",
            ["seed_demo_population.py", "--apply", "--account-id", "111111111111"],
        )
        err = io.StringIO()
        with pytest.raises(SystemExit) as exc, redirect_stderr(err):
            m.main()
        assert exc.value.code == 2
        text = err.getvalue()
        assert "REFUSED" in text
        assert "prod" in text  # names the refused stage
        assert mutations == [], (
            "no mutation must occur when the stage gate refuses; "
            f"saw: {mutations!r}"
        )


# ===========================================================================
# Warning 2 — reshape_demo_fleets.py
# ===========================================================================


class TestReshapeDemoFleetsAccountCheck:
    """``reshape_demo_fleets.py`` --apply must enforce --stage ∈ {staging} AND
    --account-id checked against sts:GetCallerIdentity."""

    @pytest.fixture
    def mod(self, monkeypatch):
        """Fresh import with boto3.Session returning the recording session."""
        session, mutations = _make_session(sts_account="111111111111")
        if "reshape_demo_fleets" in sys.modules:
            del sys.modules["reshape_demo_fleets"]
        import importlib
        m = importlib.import_module("reshape_demo_fleets")
        monkeypatch.setattr(m.boto3, "Session", lambda **kw: session)
        # reconcile_fleet_enrollment is only called at end-of-run; stub it so
        # the test does not need its signature.
        monkeypatch.setattr(m, "reconcile_fleet_enrollment",
                            lambda *a, **k: {"plan": {}, "drift": False, "result": None})
        return m, session, mutations

    def test_apply_refuses_without_account_id(self, mod):
        """run(..., dry_run=False, account_id=None) MUST exit 2 and MUST NOT write."""
        m, _session, mutations = mod
        err = io.StringIO()
        with pytest.raises(SystemExit) as exc, redirect_stderr(err):
            m.run(stage="staging", region="us-west-2", profile=None,
                  dry_run=False, print_plan_only=False, account_id=None)
        assert exc.value.code == 2
        assert "REFUSED" in err.getvalue()
        assert "--account-id" in err.getvalue()
        assert mutations == [], f"no mutation allowed; saw: {mutations!r}"

    def test_apply_refuses_wrong_account(self, mod):
        """run(..., account_id='222...') with STS=111... exits 2, no write."""
        m, _session, mutations = mod
        err = io.StringIO()
        with pytest.raises(SystemExit) as exc, redirect_stderr(err):
            m.run(stage="staging", region="us-west-2", profile=None,
                  dry_run=False, print_plan_only=False, account_id="987654321098")
        assert exc.value.code == 2
        text = err.getvalue()
        assert "REFUSED" in text
        assert "111111111111" in text
        assert "987654321098" in text
        assert mutations == [], f"no mutation allowed; saw: {mutations!r}"

    def test_apply_refuses_prod_stage(self, mod):
        """run(..., stage='prod', dry_run=False) MUST exit 2 and MUST NOT touch
        cms-prod-* tables. Mutation: adding 'prod' to _ALLOWED_STAGES or dropping
        the stage check lets --apply --stage prod proceed — this test red."""
        m, _session, mutations = mod
        err = io.StringIO()
        with pytest.raises(SystemExit) as exc, redirect_stderr(err):
            m.run(stage="prod", region="us-east-1", profile=None,
                  dry_run=False, print_plan_only=False, account_id="111111111111")
        assert exc.value.code == 2
        text = err.getvalue()
        assert "REFUSED" in text
        assert "prod" in text
        assert mutations == [], f"no mutation allowed; saw: {mutations!r}"


# ===========================================================================
# Warning 3 — seed_public_demo_fleet.py (targets prod by design; STS is the sole defence)
# ===========================================================================


class TestSeedPublicDemoFleetAccountCheck:
    """``seed_public_demo_fleet.py`` --apply must check --account-id against
    sts:GetCallerIdentity. By design this script runs against prod, so no
    stage gate — the account-id check is the ONLY defence."""

    @pytest.fixture
    def mod(self, monkeypatch):
        session, mutations = _make_session(sts_account="111111111111")

        if "seed_public_demo_fleet" in sys.modules:
            del sys.modules["seed_public_demo_fleet"]
        import importlib
        m = importlib.import_module("seed_public_demo_fleet")

        # The script uses two boto3 entry points:
        #   boto3.client("sts", ...)    — in _assert_apply_safe
        #   boto3.resource("dynamodb", ...)  — in main() after the gate opens
        # Patch both via the module's own boto3 reference.
        monkeypatch.setattr(
            m.boto3, "client",
            lambda name, **k: session.client(name, **k),
        )
        monkeypatch.setattr(
            m.boto3, "resource",
            lambda name, **k: session.resource(name, **k),
        )
        return m, session, mutations

    def test_apply_refuses_without_account_id(self, mod, monkeypatch):
        """--apply with no --account-id exits 2 and MUST NOT write."""
        m, _session, mutations = mod
        monkeypatch.setattr(sys, "argv", ["seed_public_demo_fleet.py", "--apply"])
        err = io.StringIO()
        with pytest.raises(SystemExit) as exc, redirect_stderr(err):
            m.main()
        assert exc.value.code == 2
        assert "REFUSED" in err.getvalue()
        assert "--account-id" in err.getvalue()
        assert mutations == [], (
            "no mutation allowed before the account-id gate — this is the "
            "only defence against a wrong-account prod write; "
            f"saw: {mutations!r}"
        )

    def test_apply_refuses_wrong_account(self, mod, monkeypatch):
        """--apply --account-id=X with STS=Y exits 2 and MUST NOT write."""
        m, _session, mutations = mod
        monkeypatch.setattr(
            sys, "argv",
            ["seed_public_demo_fleet.py", "--apply", "--account-id", "987654321098"],
        )
        err = io.StringIO()
        with pytest.raises(SystemExit) as exc, redirect_stderr(err):
            m.main()
        assert exc.value.code == 2
        text = err.getvalue()
        assert "REFUSED" in text
        assert "111111111111" in text
        assert "987654321098" in text
        assert mutations == [], (
            "no mutation allowed when STS disagrees — the account-id check "
            "is the sole defence against a wrong-account prod write; "
            f"saw: {mutations!r}"
        )


# ===========================================================================
# Shape sanity — the three scripts all follow the ce772ae1 pattern (grep-level)
# ===========================================================================


SCRIPTS_WITH_ACCOUNT_CHECK = [
    "seed_demo_population.py",
    "reshape_demo_fleets.py",
    "seed_public_demo_fleet.py",
]


@pytest.mark.parametrize("script", SCRIPTS_WITH_ACCOUNT_CHECK)
def test_script_sources_declare_account_id_flag(script):
    """Each flagged script's source MUST declare an ``--account-id`` argparse flag.
    Catches a future refactor that silently drops the flag — the gate would still
    run but accept any invocation."""
    path = os.path.join(_SCRIPTS, script)
    src = open(path, encoding="utf-8").read()
    assert '"--account-id"' in src, (
        f"{script} must expose --account-id (security review Warning 1/2/3)"
    )


@pytest.mark.parametrize("script", SCRIPTS_WITH_ACCOUNT_CHECK)
def test_script_sources_call_get_caller_identity(script):
    """Each flagged script's source MUST call ``sts.get_caller_identity``
    (directly or through a session). Catches a future refactor that removes
    the STS verification call."""
    path = os.path.join(_SCRIPTS, script)
    src = open(path, encoding="utf-8").read()
    assert "get_caller_identity" in src, (
        f"{script} must call sts:GetCallerIdentity to verify credentials "
        "(security review Warning 1/2/3)"
    )
