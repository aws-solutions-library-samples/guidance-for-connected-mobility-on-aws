# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Unit tests for lks_preflight.py — T5.1 (FG5.1 fixes) + FG5.5 (cycle-2 fixes).

Spec: .kiro/specs/2026-12-01-fwe-last-known-state/spec.md, Design E step 0.

All tests run with stub clients only (no AWS calls).
Credentials must be unset before running:
  export AWS_ACCESS_KEY_ID=x AWS_SECRET_ACCESS_KEY=x AWS_DEFAULT_REGION=us-west-2
  unset AWS_PROFILE AWS_SESSION_TOKEN
  python3 -m pytest -q -p no:cacheprovider deployment/scripts/tests/test_lks_preflight.py

Coverage:
  1.  All checks pass           → exit 0
  2.  FWE version wrong         → exit 1 (FAIL on FWE Version check)
  3.  No running agents         → exit 1 (FAIL on FWE Version check)
  4.  Agent count > 10          → exit 1 (FAIL on Agent count check)
  5.  Unversioned manifest ID   → exit 1 (FAIL on Versioned manifest check)
  6.  Stage 1 mid-deploy        → exit 1 (FAIL on Mid-deploy check)
  7.  Stage 2d mid-deploy       → exit 1 (FAIL on Mid-deploy check)
  8.  Built-in signal missing from manifest → exit 1
  9.  Built-in signal missing from catalog  → exit 1
  10. LKS stack exists (reported; does not block)
  11. LKS stack missing (reported; does not block)
  12. No write calls in script source (AST allowlist — fails closed, W7)
  13. main() makes no write calls under write-raising stubs
  14. Write guard self-check: the DDB write guard does raise
  15. Mid-deploy check reports the files it examined
  16. Both built-in templates checked independently
  17. W2: agent wrong manifest activation → exit 1
  18. W2: 1.3.50 banner rejected (exact version check)
  19. W3: wrong pk for CURRENT_BUILD caught (stub keyed by pk+sk)
  20. W3: wrong pk for MANIFEST caught (empty signal set → check 5 FAIL)
  21. --allow-open-spec: open spec passes when confirmed
  22. W1: recorded activation line passes; different hash fails
  23. W8: _default_currentspec_paths returns main checkout only from worktree
  24. W8: main() --currentspec with stage 1 slug → rc 1; --allow-open-spec → rc 0
  25. W8: main() default currentspec path is checked (not skipped)
  19. W3: wrong pk for CURRENT_BUILD caught (stub keyed by pk+sk)
  20. W3: wrong pk for MANIFEST caught (empty signal set → check 5 FAIL)
  21. W4: main() under write-raising stubs (run_task / invoke mutants caught)
  22. --allow-open-spec: open spec passes when confirmed
  23. Mutant: --allow-open-spec ignored is caught
  24. Mutant: check 3 reads CURRENT_BUILD only (no agent log) is caught (W2)
  25. Mutant: 1.3.50 banner accepted is caught (W2 / Suggestion 2)
"""
from __future__ import annotations

import ast
import os
import subprocess
import sys
import tempfile
import unittest.mock as mock

import pytest
from botocore.exceptions import ClientError

_HERE = os.path.dirname(os.path.abspath(__file__))
_SCRIPTS_DIR = os.path.abspath(os.path.join(_HERE, ".."))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from lks_preflight import run_preflight  # noqa: E402

# ---------------------------------------------------------------------------
# Stub clients
# ---------------------------------------------------------------------------

_DDB_WRITE_METHODS = frozenset({
    "put_item", "update_item", "delete_item", "batch_write_item",
    "transact_write_items", "execute_statement",
})
_ECS_WRITE_METHODS = frozenset({
    "run_task", "register_task_definition", "deregister_task_definition",
    "start_task", "stop_task",
})
_LOGS_WRITE_METHODS = frozenset({
    "put_log_events", "put_retention_policy", "delete_log_group",
    "delete_log_stream", "create_log_group", "create_log_stream",
})
_CFN_WRITE_METHODS = frozenset({
    "create_stack", "update_stack", "delete_stack",
    "create_change_set", "execute_change_set",
})
_LAMBDA_WRITE_METHODS = frozenset({"invoke", "invoke_async"})


class _StubDdbClient:
    """Write-guarded DDB client stub keyed by (pk, sk).

    Only returns items for the exact (pk, sk) pairs written by
    write_version_snapshot; returns {} for any other key.  This catches
    mutants that read CURRENT_BUILD or MANIFEST from a wrong pk.
    """

    def __init__(
        self,
        manifest_name: str = "meridian-azimuth-v1",
        sync_id: str = "meridian-azimuth-v1@abc123def456",
        manifest_signal_ids: frozenset = None,
        catalog_signal_ids: frozenset = None,
        models: list = None,
        extra_bases: dict = None,
    ):
        """``models``: (name, status, ref) rows of the model-manifest table; default one
        ACTIVE model on ``manifest_name``. ``extra_bases``: {base: (sync_id, signal_ids)}
        published alongside ``manifest_name``."""
        self._manifest_name = manifest_name
        self._sync_id = sync_id
        self._manifest_ids = manifest_signal_ids or frozenset()
        self._catalog_ids = catalog_signal_ids or frozenset()
        self._models = models if models is not None else [("TEST-MODEL", "ACTIVE", manifest_name)]
        self._bases = {manifest_name: (sync_id, self._manifest_ids)}
        self._bases.update(extra_bases or {})

    def get_item(self, *, TableName: str, Key: dict, **kwargs):
        pk = (Key.get("pk") or {}).get("S", "")
        sk = (Key.get("sk") or {}).get("S", "")
        if "decoder-manifest" in TableName:
            for base, (sync_id, ids) in self._bases.items():
                # CURRENT_BUILD: keyed by DECODER#{base}#1
                if pk == f"DECODER#{base}#1" and sk == "CURRENT_BUILD":
                    return {"Item": {"syncId": {"S": sync_id}}}
                # MANIFEST snapshot: keyed by DECODER#{sync_id}#1
                if pk == f"DECODER#{sync_id}#1" and sk == "MANIFEST":
                    ns = [str(x) for x in sorted(ids)]
                    return {"Item": {"signalIds": {"NS": ns}}}
        # Any other (pk, sk) → item absent (catches wrong-pk mutants)
        return {"Item": {}}

    def scan(self, *, TableName: str, ExclusiveStartKey=None, **kwargs):
        if "signal-catalog" in TableName:
            items = [{"signal_id": {"N": str(x)}} for x in sorted(self._catalog_ids)]
        elif "model-manifest" in TableName:
            items = []
            for name, status, ref in self._models:
                row = {"modelManifestName": {"S": name}, "modelManifestVersion": {"S": "1"},
                       "status": {"S": status}}
                if ref is not None:
                    row["decoderManifestRef"] = {"S": ref}
                items.append(row)
        else:
            items = []
        return {"Items": items, "Count": len(items)}

    def __getattr__(self, name: str):
        if name in _DDB_WRITE_METHODS:
            raise AssertionError(
                f"write method '{name}' called on DDB client — preflight must be read-only"
            )
        raise AttributeError(name)


class _StubEcsClient:
    """Write-guarded ECS stub returning a list of running task ARNs."""

    def __init__(self, task_ids: list[str] = None):
        self._task_ids = task_ids or []

    def list_tasks(self, *, cluster: str, family: str, desiredStatus: str = "RUNNING", **kwargs):
        arns = [
            f"arn:aws:ecs:us-west-2:123456789012:task/{cluster}/{tid}"
            for tid in self._task_ids
        ]
        return {"taskArns": arns}

    def describe_tasks(self, *, cluster: str, tasks: list, **kwargs):
        described = []
        for arn in tasks:
            described.append({
                "taskArn": arn,
                "lastStatus": "RUNNING",
                "overrides": {"containerOverrides": []},
            })
        return {"tasks": described}

    def __getattr__(self, name: str):
        if name in _ECS_WRITE_METHODS:
            raise AssertionError(
                f"write method '{name}' called on ECS client — preflight must be read-only"
            )
        raise AttributeError(name)


class _StubLogsClient:
    """Write-guarded CloudWatch Logs stub.

    For each task_id in ``version_ok_ids``, the log stream contains a line
    with the exact version banner 'FWE Version: 1.3.5, git tag: v1.3.5'.

    For each task_id in ``manifest_ok_ids`` (default: same as version_ok_ids),
    the log stream contains a manifest activation line
    'FWE activated Decoder Manifest: <manifest_sync_id>'.
    """

    def __init__(
        self,
        version_ok_ids: frozenset = None,
        manifest_ok_ids: frozenset = None,
        manifest_sync_id: str = "meridian-azimuth-v1@abc123def456",
    ):
        self._ok_ids = version_ok_ids or frozenset()
        # None means "same set as version_ok_ids" — agents with correct version
        # also have the correct manifest activation by default.
        self._manifest_ok_ids = manifest_ok_ids
        self._manifest_sync_id = manifest_sync_id

    def get_log_events(self, *, logGroupName: str, logStreamName: str, **kwargs):
        # stream name format: "fwe/fwe-agent/{task_id}"
        parts = logStreamName.split("/")
        task_id = parts[-1] if parts else ""
        events = []
        if task_id in self._ok_ids:
            events.append({"message": "FWE Version: 1.3.5, git tag: v1.3.5"})
        manifest_ok_ids = (
            self._manifest_ok_ids if self._manifest_ok_ids is not None else self._ok_ids
        )
        if task_id in manifest_ok_ids:
            # Use the real FWE 1.3.5 activation line format, as recorded in
            # .kiro/specs/2026-12-01-fwe-campaign-sync-correctness/live-check/t72-run3.jsonl.txt:23
            events.append(
                {
                    "message": (
                        f"FWE activated Decoder Manifest: "
                        f"using decoder manifest:{self._manifest_sync_id} "
                        f"resulting in decoding rules for 4 protocols. "
                        f"Decoder CAN channels: 0 and OBD PIDs:0"
                    )
                }
            )
        return {"events": events, "nextForwardToken": "token-end"}

    def __getattr__(self, name: str):
        if name in _LOGS_WRITE_METHODS:
            raise AssertionError(
                f"write method '{name}' called on logs client — preflight must be read-only"
            )
        raise AttributeError(name)


class _StubCfnClient:
    """Write-guarded CFN stub."""

    def __init__(self, stack_exists: bool = False, stack_status: str = "CREATE_COMPLETE"):
        self._exists = stack_exists
        self._status = stack_status

    def describe_stacks(self, *, StackName: str, **kwargs):
        if self._exists:
            return {"Stacks": [{"StackStatus": self._status}]}
        # Raise a ClientError matching what the real service returns.
        raise ClientError(
            {
                "Error": {
                    "Code": "ValidationError",
                    "Message": f"Stack with id {StackName} does not exist",
                }
            },
            "DescribeStacks",
        )

    def __getattr__(self, name: str):
        if name in _CFN_WRITE_METHODS:
            raise AssertionError(
                f"write method '{name}' called on CFN client — preflight must be read-only"
            )
        raise AttributeError(name)


# ---------------------------------------------------------------------------
# Shared lks_config fixture
# ---------------------------------------------------------------------------

_SIGNAL_IDS_VEHICLE_STATUS = [66, 243, 60, 283, 59, 276, 275, 45, 257, 56, 156, 150, 210, 269, 223]
_SIGNAL_IDS_VEHICLE_LOCATION = [219, 220, 36]
_ALL_BUILTIN_IDS = frozenset(_SIGNAL_IDS_VEHICLE_STATUS + _SIGNAL_IDS_VEHICLE_LOCATION)

_LKS_CONFIG = {
    "settings": {},
    "builtInTemplates": [
        {
            "name": "vehicle-status",
            "signalIds": _SIGNAL_IDS_VEHICLE_STATUS,
        },
        {
            "name": "vehicle-location",
            "signalIds": _SIGNAL_IDS_VEHICLE_LOCATION,
        },
    ],
}

_TASK_IDS = ["task1aabbcc", "task2ddeeff"]
_VERSIONED_SYNC_ID = "meridian-azimuth-v1@abc123def456"


def _make_clients(
    task_ids=None,
    version_ok_ids=None,
    sync_id=_VERSIONED_SYNC_ID,
    manifest_ids=None,
    catalog_ids=None,
    stack_exists=False,
    manifest_ok_ids=None,
    manifest_sync_id=_VERSIONED_SYNC_ID,
    manifest_name="meridian-azimuth-v1",
):
    if task_ids is None:
        task_ids = list(_TASK_IDS)
    if version_ok_ids is None:
        version_ok_ids = frozenset(task_ids)
    if manifest_ids is None:
        manifest_ids = frozenset(_ALL_BUILTIN_IDS)
    if catalog_ids is None:
        catalog_ids = frozenset(_ALL_BUILTIN_IDS)
    return (
        _StubDdbClient(
            manifest_name=manifest_name,
            sync_id=sync_id,
            manifest_signal_ids=manifest_ids,
            catalog_signal_ids=catalog_ids,
        ),
        _StubEcsClient(task_ids=task_ids),
        _StubLogsClient(
            version_ok_ids=frozenset(version_ok_ids),
            manifest_ok_ids=frozenset(manifest_ok_ids) if manifest_ok_ids is not None else None,
            manifest_sync_id=manifest_sync_id,
        ),
        _StubCfnClient(stack_exists=stack_exists),
    )


def _run(tmp_path, **kwargs):
    """Run run_preflight with a clean temp dir and no currentspec paths."""
    ddb, ecs, logs, cfn = _make_clients(**{k: v for k, v in kwargs.items()
                                           if k in ("task_ids", "version_ok_ids", "sync_id",
                                                     "manifest_ids", "catalog_ids", "stack_exists",
                                                     "manifest_ok_ids", "manifest_sync_id",
                                                     "manifest_name")})
    if "ddb_client" in kwargs:
        ddb = kwargs["ddb_client"]
    if "ecs_client" in kwargs:
        ecs = kwargs["ecs_client"]
    if "logs_client" in kwargs:
        logs = kwargs["logs_client"]
    if "cfn_client" in kwargs:
        cfn = kwargs["cfn_client"]
    return run_preflight(
        stage="stub",
        region="us-west-2",
        ddb_client=ddb,
        ecs_client=ecs,
        logs_client=logs,
        cfn_client=cfn,
        lks_config=kwargs.get("lks_config", _LKS_CONFIG),
        repo_root=str(tmp_path),
        currentspec_paths=[],  # skip real-filesystem paths in tests
        allow_open_specs=kwargs.get("allow_open_specs", set()),
    )


# ---------------------------------------------------------------------------
# 1. All checks pass → exit 0
# ---------------------------------------------------------------------------

def test_all_pass_exit_0(tmp_path, capsys):
    rc = _run(tmp_path)
    assert rc == 0
    out = capsys.readouterr().out
    assert "PREFLIGHT PASS" in out
    assert "FAIL" not in out


# ---------------------------------------------------------------------------
# 2. FWE version wrong → exit 1
# ---------------------------------------------------------------------------

def test_fwe_version_wrong_exit_1(tmp_path, capsys):
    rc = _run(tmp_path, version_ok_ids=frozenset(["task1aabbcc"]))
    assert rc == 1
    out = capsys.readouterr().out
    assert "FAIL" in out
    assert "FWE Version" in out
    assert "task2ddeeff" in out


# ---------------------------------------------------------------------------
# 3. No running agents → exit 1
# ---------------------------------------------------------------------------

def test_no_running_agents_exit_1(tmp_path, capsys):
    rc = _run(tmp_path, task_ids=[])
    assert rc == 1
    out = capsys.readouterr().out
    assert "FAIL" in out
    assert "FWE Version" in out


# ---------------------------------------------------------------------------
# 4. Agent count > 10 → exit 1
# ---------------------------------------------------------------------------

def test_agent_count_too_many_exit_1(tmp_path, capsys):
    task_ids = [f"task{i:02d}" for i in range(11)]
    rc = _run(tmp_path, task_ids=task_ids, version_ok_ids=frozenset(task_ids))
    assert rc == 1
    out = capsys.readouterr().out
    assert "FAIL" in out
    assert "Agent count" in out


# ---------------------------------------------------------------------------
# 5. Unversioned manifest ID → exit 1
# ---------------------------------------------------------------------------

def test_unversioned_manifest_id_exit_1(tmp_path, capsys):
    rc = _run(tmp_path, sync_id="meridian-azimuth-v1")
    assert rc == 1
    out = capsys.readouterr().out
    assert "FAIL" in out
    assert "Versioned manifest" in out


def test_missing_current_build_exit_1(tmp_path, capsys):
    """CURRENT_BUILD pointer absent → versioned manifest check fails."""

    class _NoCBDdb(_StubDdbClient):
        def get_item(self, *, TableName: str, Key: dict, **kwargs):
            sk = (Key.get("sk") or {}).get("S", "")
            if sk == "CURRENT_BUILD":
                return {"Item": {}}  # no syncId
            return super().get_item(TableName=TableName, Key=Key, **kwargs)

    ddb = _NoCBDdb(manifest_signal_ids=_ALL_BUILTIN_IDS, catalog_signal_ids=_ALL_BUILTIN_IDS)
    rc = _run(tmp_path, ddb_client=ddb)
    assert rc == 1
    out = capsys.readouterr().out
    assert "FAIL" in out
    assert "Versioned manifest" in out


# ---------------------------------------------------------------------------
# 6. Stage 1 mid-deploy → exit 1
# ---------------------------------------------------------------------------

def test_stage1_mid_deploy_exit_1(tmp_path, capsys):
    spec_dir = tmp_path / ".kiro" / "specs"
    spec_dir.mkdir(parents=True)
    (spec_dir / "currentspec.md").write_text("2026-12-01-fwe-campaign-sync-correctness\n")

    ddb, ecs, logs, cfn = _make_clients()
    rc = run_preflight(
        stage="stub",
        region="us-west-2",
        ddb_client=ddb,
        ecs_client=ecs,
        logs_client=logs,
        cfn_client=cfn,
        lks_config=_LKS_CONFIG,
        repo_root=str(tmp_path),
        currentspec_paths=[str(spec_dir / "currentspec.md")],
    )
    assert rc == 1
    out = capsys.readouterr().out
    assert "FAIL" in out
    assert "mid-deploy" in out.lower()
    assert "2026-12-01-fwe-campaign-sync-correctness" in out


# ---------------------------------------------------------------------------
# 7. Stage 2d mid-deploy → exit 1
# ---------------------------------------------------------------------------

def test_stage2d_mid_deploy_exit_1(tmp_path, capsys):
    spec_dir = tmp_path / ".kiro" / "specs"
    spec_dir.mkdir(parents=True)
    (spec_dir / "currentspec.md").write_text("2026-12-01-fwe-agent-v1-3-5\n")

    ddb, ecs, logs, cfn = _make_clients()
    rc = run_preflight(
        stage="stub",
        region="us-west-2",
        ddb_client=ddb,
        ecs_client=ecs,
        logs_client=logs,
        cfn_client=cfn,
        lks_config=_LKS_CONFIG,
        repo_root=str(tmp_path),
        currentspec_paths=[str(spec_dir / "currentspec.md")],
    )
    assert rc == 1
    out = capsys.readouterr().out
    assert "FAIL" in out
    assert "2026-12-01-fwe-agent-v1-3-5" in out


# ---------------------------------------------------------------------------
# 8. Built-in signal missing from manifest → exit 1
# ---------------------------------------------------------------------------

def test_builtin_signal_missing_from_manifest_exit_1(tmp_path, capsys):
    partial_manifest = frozenset(_ALL_BUILTIN_IDS - {66})
    rc = _run(tmp_path, manifest_ids=partial_manifest)
    assert rc == 1
    out = capsys.readouterr().out
    assert "FAIL" in out
    assert "Built-in signals" in out
    assert "manifest snapshot" in out
    assert "66" in out


# ---------------------------------------------------------------------------
# 9. Built-in signal missing from catalog → exit 1
# ---------------------------------------------------------------------------

def test_builtin_signal_missing_from_catalog_exit_1(tmp_path, capsys):
    partial_catalog = frozenset(_ALL_BUILTIN_IDS - {219})
    rc = _run(tmp_path, catalog_ids=partial_catalog)
    assert rc == 1
    out = capsys.readouterr().out
    assert "FAIL" in out
    assert "Built-in signals" in out
    assert "catalog" in out
    assert "219" in out


# ---------------------------------------------------------------------------
# 10. LKS stack exists — reported, does not block
# ---------------------------------------------------------------------------

def test_lks_stack_exists_reported(tmp_path, capsys):
    rc = _run(tmp_path, stack_exists=True)
    assert rc == 0
    out = capsys.readouterr().out
    assert "REPORT" in out
    assert "cms-stub-lks" in out


# ---------------------------------------------------------------------------
# 11. LKS stack missing — reported, does not block
# ---------------------------------------------------------------------------

def test_lks_stack_missing_reported(tmp_path, capsys):
    rc = _run(tmp_path, stack_exists=False)
    assert rc == 0
    out = capsys.readouterr().out
    assert "REPORT" in out
    assert "does not exist" in out


# ---------------------------------------------------------------------------
# 12. No write calls in lks_preflight.py source (AST allowlist — fails closed)
#
# W7 fix: extends the allowlist to catch (a) boto3.<attr>(...) chained calls
# where <attr> is not 'Session', (b) aliases assigned from client variables,
# and (c) direct boto3 attribute accesses other than boto3.Session.
# An allowlist fails closed: a new write call is caught even if its method
# name is not in a known write-method list.
# ---------------------------------------------------------------------------

_CLIENT_VARS = frozenset({
    "ddb_client", "ecs_client", "logs_client", "cfn_client", "session",
})
_READ_ALLOWLIST = frozenset({
    "get_item", "scan",                        # DDB reads
    "list_tasks", "describe_tasks",            # ECS reads
    "get_log_events",                          # Logs reads
    "describe_stacks",                         # CFN reads
    "client",                                  # boto3 session factory (creates a client)
})
_SCRIPT_PATH = os.path.join(_SCRIPTS_DIR, "lks_preflight.py")


def _get_root_name(node) -> str | None:
    """Walk attribute / call chains to find the root Name node's id, or None."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return _get_root_name(node.value)
    if isinstance(node, ast.Call):
        return _get_root_name(node.func)
    return None


def test_no_write_calls_ast():
    """Every method called on a known AWS client must be in the read allowlist.

    Extended (W7) to catch:
    - boto3.<attr>(...) where attr != 'Session' (e.g. boto3.client("cfn").delete_stack())
    - client aliases (cf = cfn_client; cf.delete_stack())
    - chained receivers where the root is boto3 or a known client var

    Limitation (S7): a write call wrapped in its own `try/except Exception` with a
    `getattr` receiver cannot be caught by AST analysis or by the write-raising stubs,
    because the method name is resolved at runtime (not statically) and the guard fires
    before the write method is dispatched. This is an acceptable gap in a reviewed
    deploy script; any such pattern requires explicit code review sign-off.
    """
    with open(_SCRIPT_PATH) as f:
        source = f.read()
    tree = ast.parse(source, filename=_SCRIPT_PATH)

    # First pass: collect all names that hold a client handle.
    # Seed with parameter names and direct client var names.
    client_vars: set[str] = set(_CLIENT_VARS)
    for node in ast.walk(tree):
        # Function / method parameter names ending in _client.
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for arg in node.args.args:
                if arg.arg.endswith("_client") or arg.arg in _CLIENT_VARS:
                    client_vars.add(arg.arg)
        # Assignments: cf = cfn_client  |  cf = session.client("cloudformation")
        if isinstance(node, ast.Assign):
            rhs = node.value
            rhs_root = _get_root_name(rhs)
            # Simple alias: cf = cfn_client
            if isinstance(rhs, ast.Name) and rhs.id in client_vars:
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name):
                        client_vars.add(tgt.id)
            # From .client() / .resource(): cf = session.client(...)
            elif (
                isinstance(rhs, ast.Call)
                and isinstance(rhs.func, ast.Attribute)
                and rhs.func.attr in ("client", "resource")
                and rhs_root in client_vars | {"boto3"}
            ):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name):
                        client_vars.add(tgt.id)

    violations: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if not isinstance(node.func, ast.Attribute):
            continue
        method = node.func.attr
        receiver = node.func.value

        # (a) boto3.Session or boto3.<attr>: only Session is allowed.
        if isinstance(receiver, ast.Name) and receiver.id == "boto3":
            if method != "Session":
                violations.append(
                    f"line {node.lineno}: boto3.{method}() is not boto3.Session()"
                )
            continue

        # (b) Chained: boto3.client(...).method() or session.client(...).method()
        # Only flag when the immediate receiver is a .client() or .resource() call,
        # which returns a boto3 service client.  Other chained calls (e.g.
        # ecs_client.describe_tasks(...).get(...)) return dicts, not clients.
        if (
            isinstance(receiver, ast.Call)
            and isinstance(receiver.func, ast.Attribute)
            and receiver.func.attr in ("client", "resource")
        ):
            root = _get_root_name(receiver)
            if root in client_vars | {"boto3"} and method not in _READ_ALLOWLIST:
                violations.append(
                    f"line {node.lineno}: {root}.{receiver.func.attr}(...).{method}() "
                    f"is not in the read allowlist"
                )
            continue

        # (c) Direct call on a client variable (or alias).
        if isinstance(receiver, ast.Name) and receiver.id in client_vars:
            if method not in _READ_ALLOWLIST:
                violations.append(
                    f"line {node.lineno}: {receiver.id}.{method}() "
                    f"is not in the read allowlist"
                )

    assert not violations, (
        "lks_preflight.py calls write (or unknown) methods on AWS clients:\n"
        + "\n".join(violations)
    )


# ---------------------------------------------------------------------------
# 13. main() makes no write calls under write-raising stubs
#
# Patches boto3.Session so that every client returned is a write-raising stub.
# Catches mutants that add ecs_client.run_task(...) or lambda.invoke(...)
# directly in main() (they would fire before run_preflight is called).
# ---------------------------------------------------------------------------

class _WriteForbiddenSession:
    """Fake boto3.Session whose .client() returns write-raising stubs."""

    def client(self, service_name: str, **kwargs):
        if service_name in ("dynamodb",):
            return _StubDdbClient(manifest_signal_ids=_ALL_BUILTIN_IDS,
                                  catalog_signal_ids=_ALL_BUILTIN_IDS)
        if service_name in ("ecs",):
            return _StubEcsClient(task_ids=list(_TASK_IDS))
        if service_name in ("logs",):
            return _StubLogsClient(version_ok_ids=frozenset(_TASK_IDS))
        if service_name in ("cloudformation",):
            return _StubCfnClient()
        # For any other service (e.g. lambda), return a stub that raises on any call.
        return _AnyWriteRaisesClient(service_name)


class _AnyWriteRaisesClient:
    """Raises AssertionError on every method call (for unknown service stubs)."""
    def __init__(self, name):
        self._name = name

    def __getattr__(self, attr):
        raise AssertionError(
            f"unexpected call to {self._name}.{attr}() — main() must not call "
            f"extra services before delegating to run_preflight"
        )


def test_main_no_write_calls(tmp_path, capsys):
    """main() under write-raising stubs exits without raising AssertionError.

    Catches mutants that add run_task / invoke calls directly in main(),
    since those fire before run_preflight and bypass the read-only checks.
    """
    import lks_preflight as lp

    fake_session = _WriteForbiddenSession()
    with mock.patch("boto3.Session", return_value=fake_session):
        # run_preflight needs a real lks_config; patch _load_lks_config too.
        with mock.patch.object(lp, "_load_lks_config", return_value=_LKS_CONFIG):
            # _default_currentspec_paths will try git; use an empty list via
            # the patch so no filesystem access is needed.
            with mock.patch.object(
                lp, "_default_currentspec_paths", return_value=[]
            ):
                rc = lp.main(["--stage", "stub", "--region", "us-west-2"])
    # If a write-raising stub fires, the test raises AssertionError before this.
    # rc may be 1 (agents empty / no version) — that is fine; the point is no
    # write call was made.
    assert isinstance(rc, int)


# ---------------------------------------------------------------------------
# 14. Write guard self-check
# ---------------------------------------------------------------------------

def test_write_guard_ddb_raises():
    ddb = _StubDdbClient()
    with pytest.raises(AssertionError, match="write method"):
        ddb.put_item(TableName="t", Item={"pk": {"S": "v"}})


# ---------------------------------------------------------------------------
# 15. Mid-deploy check reports the files it examined
# ---------------------------------------------------------------------------

def test_mid_deploy_reports_checked_files(tmp_path, capsys):
    rc = _run(tmp_path)
    assert rc == 0
    out = capsys.readouterr().out
    assert "Mid-deploy" in out


# ---------------------------------------------------------------------------
# 16. Both built-in templates checked independently
# ---------------------------------------------------------------------------

def test_both_builtins_checked(tmp_path, capsys):
    partial_manifest = frozenset(_ALL_BUILTIN_IDS - {36})
    rc = _run(tmp_path, manifest_ids=partial_manifest)
    assert rc == 1
    out = capsys.readouterr().out
    assert "vehicle-location" in out
    assert "36" in out


# ---------------------------------------------------------------------------
# 17. W2: agent has wrong manifest activation → exit 1
# ---------------------------------------------------------------------------

def test_agent_wrong_manifest_activation_exit_1(tmp_path, capsys):
    """Agent's latest manifest activation names a different ID → FAIL.

    Catches the 'CURRENT_BUILD only' mutant (W2): if check 3 only reads
    CURRENT_BUILD from DDB without verifying agent logs, this test passes
    even when the agent never activated the right manifest.
    """
    rc = _run(
        tmp_path,
        manifest_sync_id="meridian-azimuth-v1@WRONGWRONGWRONG",  # different from DDB CURRENT_BUILD
    )
    assert rc == 1
    out = capsys.readouterr().out
    assert "FAIL" in out
    assert "manifest" in out.lower()


# ---------------------------------------------------------------------------
# 18. W2 / Suggestion 2: 1.3.50 banner must be rejected (exact version check)
# ---------------------------------------------------------------------------

def test_version_1350_banner_rejected_exit_1(tmp_path, capsys):
    """Agent log with 'FWE Version: 1.3.50, git tag: v1.3.50' must FAIL.

    The old substring check would pass '1.3.50' because '1.3.5' is a
    substring.  The fixed check requires no digit immediately after the
    version token.
    """
    # Provide a custom logs stub that returns a 1.3.50 banner, not 1.3.5.
    class _WrongVersionLogs(_StubLogsClient):
        def get_log_events(self, *, logGroupName, logStreamName, **kwargs):
            parts = logStreamName.split("/")
            task_id = parts[-1] if parts else ""
            if task_id in self._ok_ids:
                return {
                    "events": [
                        {"message": "FWE Version: 1.3.50, git tag: v1.3.50"},
                        {
                            "message": (
                                f"FWE activated Decoder Manifest: "
                                f"using decoder manifest:{self._manifest_sync_id} "
                                f"resulting in decoding rules for 4 protocols."
                            )
                        },
                    ],
                    "nextForwardToken": "token-end",
                }
            return {"events": [], "nextForwardToken": "token-end"}

    ddb, ecs, _, cfn = _make_clients()
    logs = _WrongVersionLogs(
        version_ok_ids=frozenset(_TASK_IDS),
        manifest_sync_id=_VERSIONED_SYNC_ID,
    )
    rc = run_preflight(
        stage="stub",
        region="us-west-2",
        ddb_client=ddb,
        ecs_client=ecs,
        logs_client=logs,
        cfn_client=cfn,
        lks_config=_LKS_CONFIG,
        repo_root=str(tmp_path),
        currentspec_paths=[],
    )
    assert rc == 1
    out = capsys.readouterr().out
    assert "FAIL" in out
    assert "FWE Version" in out


# ---------------------------------------------------------------------------
# 19. W3: wrong pk for CURRENT_BUILD → check 3 FAIL (stub keyed by pk+sk)
# ---------------------------------------------------------------------------

def test_wrong_current_build_pk_caught(tmp_path, capsys):
    """The ACTIVE model's ref is 'other-fleet'; stub only publishes 'meridian-azimuth-v1'.

    The fixed _check_versioned_manifest reads DECODER#other-fleet#1, but the
    stub only answers for DECODER#meridian-azimuth-v1#1 → Item absent → FAIL.
    Catches the mutant that uses the hardcoded literal pk.
    """
    ddb = _StubDdbClient(
        manifest_name="meridian-azimuth-v1",   # stub keyed to old name
        sync_id=_VERSIONED_SYNC_ID,
        manifest_signal_ids=_ALL_BUILTIN_IDS,
        catalog_signal_ids=_ALL_BUILTIN_IDS,
        models=[("MERIDIAN-SIROCCO", "ACTIVE", "other-fleet")],
    )
    rc = _run(tmp_path, ddb_client=ddb)
    assert rc == 1
    out = capsys.readouterr().out
    assert "FAIL" in out
    assert "Versioned manifest" in out


def test_correct_current_build_pk_passes(tmp_path, capsys):
    """With the ACTIVE model's ref 'other-fleet', the stub keyed to 'other-fleet' passes."""
    ddb = _StubDdbClient(
        manifest_name="other-fleet",    # stub keyed to correct name
        sync_id=_VERSIONED_SYNC_ID,
        manifest_signal_ids=_ALL_BUILTIN_IDS,
        catalog_signal_ids=_ALL_BUILTIN_IDS,
    )
    rc = _run(tmp_path, ddb_client=ddb)
    assert rc == 0


# ---------------------------------------------------------------------------
# 20. W3: wrong pk for MANIFEST → empty signal set → check 5 FAIL
# ---------------------------------------------------------------------------

def test_wrong_manifest_pk_caught(tmp_path, capsys):
    """MANIFEST read returns {} for a wrong pk → all built-in signals missing.

    The stub only returns MANIFEST for DECODER#{sync_id}#1; a mutant using a
    different pk gets an empty item and check 5 fails.
    """
    class _EmptyManifestDdb(_StubDdbClient):
        """Returns {} for MANIFEST regardless of pk."""
        def get_item(self, *, TableName, Key, **kwargs):
            sk = (Key.get("sk") or {}).get("S", "")
            if "decoder-manifest" in TableName and sk == "MANIFEST":
                return {"Item": {}}  # simulate wrong-pk mutant
            return super().get_item(TableName=TableName, Key=Key, **kwargs)

    ddb = _EmptyManifestDdb(
        sync_id=_VERSIONED_SYNC_ID,
        manifest_signal_ids=_ALL_BUILTIN_IDS,
        catalog_signal_ids=_ALL_BUILTIN_IDS,
    )
    rc = _run(tmp_path, ddb_client=ddb)
    assert rc == 1
    out = capsys.readouterr().out
    assert "FAIL" in out
    assert "Built-in signals" in out


# ---------------------------------------------------------------------------
# 21. --allow-open-spec: open spec passes when confirmed
# ---------------------------------------------------------------------------

def test_allow_open_spec_passes(tmp_path, capsys):
    """Stage 1 slug open in currentspec.md but confirmed by --allow-open-spec → PASS."""
    spec_dir = tmp_path / ".kiro" / "specs"
    spec_dir.mkdir(parents=True)
    (spec_dir / "currentspec.md").write_text("2026-12-01-fwe-campaign-sync-correctness\n")

    ddb, ecs, logs, cfn = _make_clients()
    rc = run_preflight(
        stage="stub",
        region="us-west-2",
        ddb_client=ddb,
        ecs_client=ecs,
        logs_client=logs,
        cfn_client=cfn,
        lks_config=_LKS_CONFIG,
        repo_root=str(tmp_path),
        currentspec_paths=[str(spec_dir / "currentspec.md")],
        allow_open_specs={"2026-12-01-fwe-campaign-sync-correctness"},
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "FAIL" not in out
    assert "allowed" in out.lower()


# ---------------------------------------------------------------------------
# 22. W1: Recorded FWE activation line passes; different hash fails
# ---------------------------------------------------------------------------

# Verbatim CloudWatch log message from the recorded live FWE 1.3.5 run
# (.kiro/specs/2026-12-01-fwe-campaign-sync-correctness/live-check/t72-run3.jsonl.txt:23).
# The full log prefix is included so a 'startswith' parse mutant is caught:
# the message starts with '[Thread: 81]', NOT with the activation keyword.
_REAL_RECORDED_SYNC_ID = "meridian-azimuth-v1@d709385d19c5"
_REAL_ACTIVATION_LINE = (
    "[Thread: 81] [2026-12-02T17:29:29.967Z] [INFO ] "
    "[CollectionSchemeManager.cpp:306] [doWork()]: "
    "[FWE activated Decoder Manifest: "
    "using decoder manifest:meridian-azimuth-v1@d709385d19c5 "
    "resulting in decoding rules for 4 protocols. "
    "Decoder CAN channels: 0 and OBD PIDs:0]"
)


def test_real_activation_line_passes(tmp_path, capsys):
    """The recorded FWE 1.3.5 activation line passes check 3 exactly."""
    ddb = _StubDdbClient(
        sync_id=_REAL_RECORDED_SYNC_ID,
        manifest_signal_ids=_ALL_BUILTIN_IDS,
        catalog_signal_ids=_ALL_BUILTIN_IDS,
    )

    class _RealLineLogs(_StubLogsClient):
        def get_log_events(self, *, logGroupName, logStreamName, **kwargs):
            parts = logStreamName.split("/")
            task_id = parts[-1] if parts else ""
            events = []
            if task_id in self._ok_ids:
                events.append({"message": "FWE Version: 1.3.5, git tag: v1.3.5"})
                events.append({"message": _REAL_ACTIVATION_LINE})
            return {"events": events, "nextForwardToken": "token-end"}

    logs = _RealLineLogs(version_ok_ids=frozenset(_TASK_IDS))
    rc = run_preflight(
        stage="stub",
        region="us-west-2",
        ddb_client=ddb,
        ecs_client=_StubEcsClient(task_ids=list(_TASK_IDS)),
        logs_client=logs,
        cfn_client=_StubCfnClient(),
        lks_config=_LKS_CONFIG,
        repo_root=str(tmp_path),
        currentspec_paths=[],
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "PASS" in out
    assert _REAL_RECORDED_SYNC_ID in out


def test_real_activation_line_wrong_hash_fails(tmp_path, capsys):
    """Same activation line format but a different hash in the log → FAIL.

    Catches a mutant that takes the first token after the prefix (which is
    'using') instead of extracting via 'using decoder manifest:<id>'.
    Uses the verbatim full-prefix format so a 'startswith' mutant is also
    reflected here (the prefix is '[Thread: 81] ...', not the keyword).
    """
    wrong_line = (
        "[Thread: 81] [2026-12-02T17:29:29.967Z] [INFO ] "
        "[CollectionSchemeManager.cpp:306] [doWork()]: "
        "[FWE activated Decoder Manifest: "
        "using decoder manifest:meridian-azimuth-v1@WRONGWRONGWRONG "
        "resulting in decoding rules for 4 protocols. "
        "Decoder CAN channels: 0 and OBD PIDs:0]"
    )
    # DDB says the recorded ID; agent log says a different one.
    ddb = _StubDdbClient(
        sync_id=_REAL_RECORDED_SYNC_ID,
        manifest_signal_ids=_ALL_BUILTIN_IDS,
        catalog_signal_ids=_ALL_BUILTIN_IDS,
    )

    class _WrongHashLogs(_StubLogsClient):
        def get_log_events(self, *, logGroupName, logStreamName, **kwargs):
            parts = logStreamName.split("/")
            task_id = parts[-1] if parts else ""
            events = []
            if task_id in self._ok_ids:
                events.append({"message": "FWE Version: 1.3.5, git tag: v1.3.5"})
                events.append({"message": wrong_line})
            return {"events": events, "nextForwardToken": "token-end"}

    logs = _WrongHashLogs(version_ok_ids=frozenset(_TASK_IDS))
    rc = run_preflight(
        stage="stub",
        region="us-west-2",
        ddb_client=ddb,
        ecs_client=_StubEcsClient(task_ids=list(_TASK_IDS)),
        logs_client=logs,
        cfn_client=_StubCfnClient(),
        lks_config=_LKS_CONFIG,
        repo_root=str(tmp_path),
        currentspec_paths=[],
    )
    assert rc == 1
    out = capsys.readouterr().out
    assert "FAIL" in out
    assert "manifest" in out.lower()


# ---------------------------------------------------------------------------
# 23. W8: _default_currentspec_paths returns main checkout only (not worktree)
# ---------------------------------------------------------------------------

def test_default_currentspec_paths_main_checkout(tmp_path):
    """Main checkout: git-common-dir is '.git'; result is repo_root's currentspec."""
    from lks_preflight import _default_currentspec_paths

    with mock.patch("subprocess.run") as mock_run:
        mock_run.return_value = mock.Mock(returncode=0, stdout=".git\n")
        paths = _default_currentspec_paths(str(tmp_path))

    expected = os.path.join(str(tmp_path), ".kiro", "specs", "currentspec.md")
    assert paths == [expected]


def test_default_currentspec_paths_worktree(tmp_path):
    """Linked worktree: git-common-dir returns main's .git; only main path returned.

    Catches the mutant where the function also appends repo_root's path (the
    worktree's own currentspec.md) when git is available.
    """
    from lks_preflight import _default_currentspec_paths

    main_root = tmp_path / "main"
    main_root.mkdir()
    # git-common-dir from a worktree returns an absolute path to the main .git dir
    main_git_path = str(main_root / ".git")

    worktree_root = tmp_path / "worktree"
    worktree_root.mkdir()

    with mock.patch("subprocess.run") as mock_run:
        mock_run.return_value = mock.Mock(returncode=0, stdout=main_git_path + "\n")
        paths = _default_currentspec_paths(str(worktree_root))

    # Only the main checkout's currentspec.md should be returned.
    expected = os.path.join(str(main_root), ".kiro", "specs", "currentspec.md")
    assert paths == [expected], f"expected [{expected!r}], got {paths!r}"
    # The worktree's own path must NOT be included.
    worktree_spec = os.path.join(str(worktree_root), ".kiro", "specs", "currentspec.md")
    assert worktree_spec not in paths


# ---------------------------------------------------------------------------
# 24. W8: main() --currentspec with stage 1 slug → rc 1; --allow-open-spec → rc 0
# ---------------------------------------------------------------------------

def _make_full_session_factory():
    """Return a factory for a boto3.Session mock that returns real stub clients."""
    def _client_factory(svc, **kw):
        if svc == "dynamodb":
            return _StubDdbClient(
                manifest_signal_ids=_ALL_BUILTIN_IDS,
                catalog_signal_ids=_ALL_BUILTIN_IDS,
            )
        if svc == "ecs":
            return _StubEcsClient(task_ids=list(_TASK_IDS))
        if svc == "logs":
            return _StubLogsClient(version_ok_ids=frozenset(_TASK_IDS))
        if svc == "cloudformation":
            return _StubCfnClient()
        return _AnyWriteRaisesClient(svc)

    class _Sess:
        client = staticmethod(_client_factory)

    return _Sess()


def test_main_currentspec_rc1_then_rc0(tmp_path, capsys):
    """main() --currentspec with stage 1 slug → rc 1; add --allow-open-spec → rc 0.

    Catches two mutants:
    - 'main() drops --allow-open-spec': without the flag, rc is always 1 for
      the stage-1 slug; with the flag and no code to pass it through, rc stays 1.
    - 'main() passes currentspec_paths=[]': the mid-deploy check always passes
      when no paths are checked, so rc would be 0 without the flag even without
      --allow-open-spec.
    """
    import lks_preflight as lp

    spec_file = tmp_path / "currentspec.md"
    spec_file.write_text("2026-12-01-fwe-campaign-sync-correctness\n")

    sess = _make_full_session_factory()
    with mock.patch("boto3.Session", return_value=sess):
        with mock.patch.object(lp, "_load_lks_config", return_value=_LKS_CONFIG):
            rc1 = lp.main([
                "--stage", "stub",
                "--region", "us-west-2",
                "--currentspec", str(spec_file),
            ])
    out1 = capsys.readouterr().out
    assert rc1 == 1, f"expected rc 1, got {rc1}; output:\n{out1}"
    assert "mid-deploy" in out1.lower()

    with mock.patch("boto3.Session", return_value=sess):
        with mock.patch.object(lp, "_load_lks_config", return_value=_LKS_CONFIG):
            rc0 = lp.main([
                "--stage", "stub",
                "--region", "us-west-2",
                "--currentspec", str(spec_file),
                "--allow-open-spec", "2026-12-01-fwe-campaign-sync-correctness",
            ])
    out0 = capsys.readouterr().out
    assert rc0 == 0, f"expected rc 0, got {rc0}; output:\n{out0}"
    assert "FAIL" not in out0


# ---------------------------------------------------------------------------
# 25. W8: main() default currentspec path is checked (not skipped)
#
# Catches '_default_currentspec_paths returns []': if main() passes [] to
# run_preflight by default, check 4 always prints PASS with "no currentspec.md
# found", even when the main checkout's currentspec.md contains a stage-1 slug.
# ---------------------------------------------------------------------------

def test_main_default_currentspec_checked(tmp_path, capsys):
    """main() uses the default currentspec path and checks it for mid-deploy slugs."""
    import lks_preflight as lp

    spec_file = tmp_path / "currentspec.md"
    spec_file.write_text("2026-12-01-fwe-campaign-sync-correctness\n")

    sess = _make_full_session_factory()
    with mock.patch("boto3.Session", return_value=sess):
        with mock.patch.object(lp, "_load_lks_config", return_value=_LKS_CONFIG):
            # Mock _default_currentspec_paths to return our temp file.
            with mock.patch.object(
                lp, "_default_currentspec_paths", return_value=[str(spec_file)]
            ):
                rc = lp.main(["--stage", "stub", "--region", "us-west-2"])
    out = capsys.readouterr().out
    assert rc == 1, (
        "mid-deploy check must FAIL when default currentspec.md holds a "
        "stage-1 slug; a mutant passing [] would make this rc 0"
    )
    assert "mid-deploy" in out.lower()


# ---------------------------------------------------------------------------
# 30. S3: Latest activation wins — older match, newer mismatch → FAIL
#
# Two activation lines in the same log stream:
#   older event  → sync ID matches CURRENT_BUILD
#   newer event  → sync ID does not match CURRENT_BUILD
# Expected result: FAIL (the LATEST activation is what matters).
#
# Catches the 'first activation instead of latest' mutant: a mutant that
# records only the first matching line (and stops updating latest_manifest_sync)
# would take the older line (which matches), producing rc 0 instead of 1.
# ---------------------------------------------------------------------------

def test_latest_activation_wins(tmp_path, capsys):
    """Latest activation line is checked; an older matching line is not enough.

    Older event: activation with CURRENT_BUILD sync ID (matches).
    Newer event: activation with wrong hash (does not match).
    Expected: FAIL — the latest activation is wrong.

    Catches the 'first activation instead of latest' mutant.
    """
    correct_line = (
        "[Thread: 81] [2026-12-02T17:29:29.967Z] [INFO ] "
        "[CollectionSchemeManager.cpp:306] [doWork()]: "
        "[FWE activated Decoder Manifest: "
        f"using decoder manifest:{_REAL_RECORDED_SYNC_ID} "
        "resulting in decoding rules for 4 protocols. "
        "Decoder CAN channels: 0 and OBD PIDs:0]"
    )
    newer_wrong_line = (
        "[Thread: 81] [2026-12-02T17:31:00.000Z] [INFO ] "
        "[CollectionSchemeManager.cpp:306] [doWork()]: "
        "[FWE activated Decoder Manifest: "
        "using decoder manifest:meridian-azimuth-v1@NEWERWRONGWRONG "
        "resulting in decoding rules for 4 protocols. "
        "Decoder CAN channels: 0 and OBD PIDs:0]"
    )

    class _TwoActivationLogs(_StubLogsClient):
        def get_log_events(self, *, logGroupName, logStreamName, **kwargs):
            parts = logStreamName.split("/")
            task_id = parts[-1] if parts else ""
            events = []
            if task_id in self._ok_ids:
                events.append({"message": "FWE Version: 1.3.5, git tag: v1.3.5"})
                # Older line first: matches CURRENT_BUILD
                events.append({"message": correct_line})
                # Newer line second: does NOT match CURRENT_BUILD
                events.append({"message": newer_wrong_line})
            return {"events": events, "nextForwardToken": "token-end"}

    ddb = _StubDdbClient(
        sync_id=_REAL_RECORDED_SYNC_ID,
        manifest_signal_ids=_ALL_BUILTIN_IDS,
        catalog_signal_ids=_ALL_BUILTIN_IDS,
    )
    logs = _TwoActivationLogs(version_ok_ids=frozenset(_TASK_IDS))
    rc = run_preflight(
        stage="stub",
        region="us-west-2",
        ddb_client=ddb,
        ecs_client=_StubEcsClient(task_ids=list(_TASK_IDS)),
        logs_client=logs,
        cfn_client=_StubCfnClient(),
        lks_config=_LKS_CONFIG,
        repo_root=str(tmp_path),
        currentspec_paths=[],
    )
    assert rc == 1, (
        "LATEST activation (wrong hash) must win; "
        "a 'first activation instead of latest' mutant would return rc 0 "
        "because the first (older) line matches CURRENT_BUILD"
    )
    out = capsys.readouterr().out
    assert "FAIL" in out
    assert "manifest" in out.lower()


# ---------------------------------------------------------------------------
# 31. W5: Real git worktree — _default_currentspec_paths from worktree returns
#     main checkout's file; check 4 FAILs on stage 1's slug.
#
# Uses a real git repository (git init / commit / git worktree add) so that
# the actual git command arguments are exercised, not a mock.
#
# Catches the '--git-dir' mutant: from a linked worktree,
#   git rev-parse --git-dir  → <main>/.git/worktrees/<wt-name>
#   os.path.dirname(...)     → <main>/.git/worktrees/   (wrong parent)
# whereas
#   git rev-parse --git-common-dir  → <main>/.git
#   os.path.dirname(...)            → <main>/             (correct parent)
# The mutant resolves currentspec.md to a path that does not exist, so
# check 4 prints "PASS (no currentspec.md found)" even when stage 1 is open.
# ---------------------------------------------------------------------------

def test_default_currentspec_paths_real_worktree(tmp_path):
    """Real linked worktree: _default_currentspec_paths returns main checkout's path.

    Asserts the correct path from BOTH the main checkout and the linked worktree,
    and that check 4 FAILs when stage 1's slug is in the main checkout's
    currentspec.md (even when run_preflight is called with repo_root pointing
    at the worktree).

    Catches the '--git-dir' mutant (uses --git-dir instead of --git-common-dir).
    """
    from lks_preflight import _default_currentspec_paths

    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
        "GIT_TERMINAL_PROMPT": "0",
    }

    # ── Create main git repository ────────────────────────────────────────
    main_root = tmp_path / "main"
    main_root.mkdir()
    subprocess.run(
        ["git", "init", str(main_root)], check=True, capture_output=True, env=git_env
    )
    (main_root / "README.md").write_text("test")
    subprocess.run(
        ["git", "-C", str(main_root), "add", "README.md"],
        check=True, capture_output=True, env=git_env,
    )
    subprocess.run(
        ["git", "-C", str(main_root), "commit", "-m", "init"],
        check=True, capture_output=True, env=git_env,
    )

    # ── Write stage 1 slug in the main checkout's currentspec.md ─────────
    main_spec_dir = main_root / ".kiro" / "specs"
    main_spec_dir.mkdir(parents=True)
    main_spec_file = main_spec_dir / "currentspec.md"
    main_spec_file.write_text("2026-12-01-fwe-campaign-sync-correctness\n")

    # ── Create a linked worktree ──────────────────────────────────────────
    wt_path = tmp_path / "wt"
    subprocess.run(
        ["git", "-C", str(main_root), "worktree", "add", "--detach", str(wt_path)],
        check=True, capture_output=True, env=git_env,
    )

    # ── From main checkout: returns main's currentspec.md ────────────────
    paths_main = _default_currentspec_paths(str(main_root))
    assert paths_main == [str(main_spec_file)], (
        f"From main checkout: expected [{str(main_spec_file)!r}], got {paths_main!r}"
    )

    # ── From linked worktree: must also return main's currentspec.md ──────
    # With the '--git-dir' mutant, --git-dir returns <main>/.git/worktrees/<wt>,
    # whose dirname is <main>/.git/worktrees/ (wrong); the correct path is not
    # found and check 4 prints "PASS (no currentspec.md found)".
    paths_wt = _default_currentspec_paths(str(wt_path))
    assert paths_wt == [str(main_spec_file)], (
        f"From worktree: expected [{str(main_spec_file)!r}], got {paths_wt!r}. "
        "Failing mutant: '--git-dir' returns <main>/.git/worktrees/<wt>, whose "
        "dirname is <main>/.git/worktrees/ instead of <main>/, so the wrong "
        "currentspec.md path is returned."
    )

    # ── check 4 must FAIL when run_preflight uses the worktree as repo_root ─
    ddb, ecs, logs, cfn = _make_clients()
    rc = run_preflight(
        stage="stub",
        region="us-west-2",
        ddb_client=ddb,
        ecs_client=ecs,
        logs_client=logs,
        cfn_client=cfn,
        lks_config=_LKS_CONFIG,
        repo_root=str(wt_path),
        currentspec_paths=None,  # use _default_currentspec_paths(wt_path)
    )
    assert rc == 1, (
        "check 4 must FAIL: stage 1 slug is in main checkout's currentspec.md. "
        "With the '--git-dir' mutant, the slug is not found and rc is incorrectly 0."
    )


# ---------------------------------------------------------------------------
# 32. S7: Throttling ClientError from get_log_events propagates out of run_preflight.
#
# Catches the 'every ClientError ends the log read' mutant: with that mutant,
# the ThrottlingException is silently swallowed (break), and the agent appears
# to have no version banner, causing an incorrect silent FAIL instead of an
# exception propagating to the caller.
# ---------------------------------------------------------------------------

def test_throttle_client_error_propagates(tmp_path):
    """A ThrottlingException from get_log_events propagates; it is not silently swallowed.

    The correct code re-raises all ClientErrors except ResourceNotFoundException.
    The mutant 'every ClientError ends the log read' would break on ThrottlingException
    too, silently truncating the read; the caller would receive rc 1 (version FAIL)
    instead of an exception, masking the mid-read truncation.

    Catches the 'every ClientError ends the log read' mutant.
    """
    _throttle = ClientError(
        {"Error": {"Code": "ThrottlingException", "Message": "Rate exceeded"}},
        "GetLogEvents",
    )

    class _ThrottlingAfterFirstPage:
        """Returns one page of events, then raises ThrottlingException on the next call."""

        def __init__(self):
            self._calls = 0

        def get_log_events(self, *, logGroupName, logStreamName, **kwargs):
            self._calls += 1
            if self._calls > 1:
                raise _throttle
            # First page: a benign log line (no version banner), pagination token
            return {
                "events": [{"message": "ECSAgent startup"}],
                "nextForwardToken": "page2",
            }

        def __getattr__(self, name: str):
            if name in _LOGS_WRITE_METHODS:
                raise AssertionError(
                    f"write method '{name}' called on logs client"
                )
            raise AttributeError(name)

    ddb, ecs, _, cfn = _make_clients()
    logs = _ThrottlingAfterFirstPage()

    with pytest.raises(ClientError) as exc_info:
        run_preflight(
            stage="stub",
            region="us-west-2",
            ddb_client=ddb,
            ecs_client=ecs,
            logs_client=logs,
            cfn_client=cfn,
            lks_config=_LKS_CONFIG,
            repo_root=str(tmp_path),
            currentspec_paths=[],
        )
    assert exc_info.value.response["Error"]["Code"] == "ThrottlingException", (
        "ThrottlingException must propagate; a 'break on all ClientErrors' mutant "
        "would swallow it and return rc 1 instead, failing this pytest.raises check."
    )


# ---------------------------------------------------------------------------
# 33. S7: Non-ClientError from describe_stacks propagates out of run_preflight.
#
# _report_lks_stack catches only ClientError; a non-ClientError (e.g.
# AssertionError from a write-guard stub) must propagate.
#
# Catches the '_report_lks_stack swallows non-ClientError' mutant: a mutant
# that uses 'except Exception' instead of 'except ClientError' would swallow
# the AssertionError, returning a "status unknown" string instead of raising.
# ---------------------------------------------------------------------------

def test_non_client_error_in_cfn_propagates(tmp_path):
    """An AssertionError from describe_stacks propagates out of run_preflight.

    _report_lks_stack narrows its except clause to ClientError.  A mutant that
    widens it to Exception swallows the error and returns "status unknown",
    silently hiding the fault.  With the correct narrowed clause, the
    AssertionError propagates to run_preflight's caller.

    Catches the '_report_lks_stack swallows non-ClientError' mutant.
    """

    class _AssertRaisesCfn:
        """CFN stub whose describe_stacks raises AssertionError (non-ClientError)."""

        def describe_stacks(self, *, StackName: str, **kwargs):
            raise AssertionError(
                f"write-guard triggered in describe_stacks for {StackName}"
            )

        def __getattr__(self, name: str):
            if name in _CFN_WRITE_METHODS:
                raise AssertionError(
                    f"write method '{name}' called on CFN client"
                )
            raise AttributeError(name)

    ddb, ecs, logs, _ = _make_clients()
    cfn = _AssertRaisesCfn()

    with pytest.raises(AssertionError, match="write-guard triggered"):
        run_preflight(
            stage="stub",
            region="us-west-2",
            ddb_client=ddb,
            ecs_client=ecs,
            logs_client=logs,
            cfn_client=cfn,
            lks_config=_LKS_CONFIG,
            repo_root=str(tmp_path),
            currentspec_paths=[],
        )


# ---------------------------------------------------------------------------
# Retire spec D4 (LKS row, M15c): every ACTIVE model's base
# pointer is checked, not one settings.manifestName manifest.
# ---------------------------------------------------------------------------

_SIROCCO_SYNC = "meridian-sirocco-v1@aaaaaaaaaaaa"
_ZEPHYR_SYNC = "meridian-zephyr-v1@bbbbbbbbbbbb"
_D4_HYBRID_ONLY = 219  # a built-in signal only the HYBRID model decodes


def _d4_ddb(*, zephyr_sync=_ZEPHYR_SYNC, models=None):
    """Three ACTIVE models on two bases plus a RETIRED model; signal 219 only on HYBRID."""
    return _StubDdbClient(
        manifest_name="meridian-sirocco-v1",
        sync_id=_SIROCCO_SYNC,
        manifest_signal_ids=_ALL_BUILTIN_IDS - {_D4_HYBRID_ONLY},
        catalog_signal_ids=_ALL_BUILTIN_IDS,
        models=models if models is not None else [
            ("MERIDIAN-SIROCCO", "ACTIVE", "meridian-sirocco-v1"),
            ("MERIDIAN-ZEPHYR", "ACTIVE", "meridian-zephyr-v1"),
            ("MERIDIAN-MISTRAL", "ACTIVE", "meridian-sirocco-v1"),
            ("RETIRED-MODEL", "RETIRED", "retired-base-v1"),
        ],
        extra_bases={"meridian-zephyr-v1": (zephyr_sync, _ALL_BUILTIN_IDS)},
    )


def test_every_active_model_pointer_checked_passes(tmp_path, capsys):
    """Agents split across two bases; a HYBRID-only built-in signal passes; config has no manifestName."""
    class _SplitLogs(_StubLogsClient):
        def get_log_events(self, *, logGroupName, logStreamName, **kwargs):
            sync = _SIROCCO_SYNC if logStreamName.endswith(_TASK_IDS[0]) else _ZEPHYR_SYNC
            return _StubLogsClient(version_ok_ids=frozenset(_TASK_IDS), manifest_sync_id=sync) \
                .get_log_events(logGroupName=logGroupName, logStreamName=logStreamName, **kwargs)

    rc = _run(tmp_path, ddb_client=_d4_ddb(), logs_client=_SplitLogs())
    out = capsys.readouterr().out
    assert rc == 0, out
    assert _SIROCCO_SYNC in out and _ZEPHYR_SYNC in out


def test_second_active_model_unversioned_pointer_fails(tmp_path, capsys):
    """M15c: a preflight that checks only the first ACTIVE model misses ZEPHYR's bad pointer."""
    rc = _run(tmp_path, ddb_client=_d4_ddb(zephyr_sync="meridian-zephyr-v1"),
              manifest_sync_id=_SIROCCO_SYNC)
    out = capsys.readouterr().out
    assert rc == 1
    assert "FAIL  Versioned manifest ID" in out and "meridian-zephyr-v1" in out


def test_builtin_signal_no_active_model_decodes_fails(tmp_path, capsys):
    """Without the HYBRID model, signal 219 is decoded by no ACTIVE model (a RETIRED base doesn't count)."""
    ddb = _d4_ddb(models=[
        ("MERIDIAN-SIROCCO", "ACTIVE", "meridian-sirocco-v1"),
        ("RETIRED-MODEL", "RETIRED", "meridian-zephyr-v1"),
    ])
    rc = _run(tmp_path, ddb_client=ddb, manifest_sync_id=_SIROCCO_SYNC)
    out = capsys.readouterr().out
    assert rc == 1
    assert "FAIL  Built-in signals" in out and str(_D4_HYBRID_ONLY) in out


def test_active_model_without_ref_fails(tmp_path, capsys):
    ddb = _d4_ddb(models=[
        ("MERIDIAN-SIROCCO", "ACTIVE", "meridian-sirocco-v1"),
        ("MERIDIAN-ZEPHYR", "ACTIVE", None),
    ])
    rc = _run(tmp_path, ddb_client=ddb, manifest_sync_id=_SIROCCO_SYNC)
    out = capsys.readouterr().out
    assert rc == 1
    assert "MERIDIAN-ZEPHYR has no decoderManifestRef" in out
