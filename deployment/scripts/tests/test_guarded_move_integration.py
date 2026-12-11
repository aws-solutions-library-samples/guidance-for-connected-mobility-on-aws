# SPDX-License-Identifier: Apache-2.0
"""
C1 integration tests: runs generator main() through the REAL run_guard_for_move and
build_clients. Uses real boto3.session.Session objects so that the generator and guard
get SEPARATE sessions — build_clients installs readonly_guard on the guard's real session,
not on a MagicMock. Patches only _Clients read methods, repo root env vars, and grep_runner.

Asserts (per test):
- rc == 0 / 2 as expected
- the pointer write (delete_item / put_item) reached the stub
- readonly_guard.process_guard_installed() is False after the run (mutant n2: old code
  that called install_process_guard() would leave this True, breaking subsequent writes)

W-D: add --publish-pointer case + racing-pointer test (catches n5: drop expected_sync_id).
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from unittest.mock import MagicMock, patch

import boto3
import boto3.session
import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_SCRIPTS_DIR = os.path.abspath(os.path.join(_HERE, ".."))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import fwe_manifest_move_guard as _fmg
import fwe_manifest_move_guard_clients as _fmgc
import readonly_guard


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _ensure_no_process_guard():
    """Reset process guard if a prior test left it installed (test isolation)."""
    if readonly_guard.process_guard_installed():
        try:
            readonly_guard._uninstall_process_guard_for_tests()
        except AttributeError:
            pass


def _fake_grep_no_hits(repo: str, root: str) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], returncode=1, stdout="", stderr="")


class _IntegTable:
    """Minimal DDB table for integration tests: get_item + delete_item + put_item."""

    def __init__(self, model: str, baseline_sync: str, model_sync: str | None = None):
        self._baseline_pk = "DECODER#cms-fleet-v3#1"
        self._model_pk = f"DECODER#{model}#1"
        self._baseline_sync = baseline_sync
        self._model_sync = model_sync
        self.delete_calls: list = []
        self.put_calls: list = []
        # (pk, sk) -> item — populated by put_item (write_version_snapshot writes MANIFEST here)
        self._extra: dict = {}

    def get_item(self, Key):
        pk, sk = Key["pk"], Key["sk"]
        extra_key = (pk, sk)
        if extra_key in self._extra:
            return {"Item": self._extra[extra_key]}
        if pk == self._baseline_pk and sk == "CURRENT_BUILD":
            return {"Item": {"pk": pk, "sk": sk, "syncId": self._baseline_sync}}
        if pk == self._model_pk and sk == "CURRENT_BUILD" and self._model_sync:
            return {"Item": {"pk": pk, "sk": sk, "syncId": self._model_sync}}
        return {}

    def put_item(self, Item=None, **kwargs):
        item = Item or kwargs.get("Item", {})
        self.put_calls.append(item)
        if item:
            self._extra[(item.get("pk", ""), item.get("sk", ""))] = item

    def delete_item(self, **kwargs):
        self.delete_calls.append(kwargs)


def _make_session_factory(table, s3_client=None, cfn_client=None):
    """
    Returns a boto3.Session side_effect callable.

    - Generator's session (profile_name kwarg present): wraps a real Session but
      replaces resource/client calls with our in-memory fakes so DDB writes land
      in _IntegTable and S3/CFN are served by mock objects.
    - Guard's session (no profile_name): a real boto3.session.Session so that
      readonly_guard.install(session) works on a real botocore session object.
      _Clients read methods are patched separately at the test level.
    """
    _RealSession = boto3.session.Session

    def factory(**kw):
        s = _RealSession(
            region_name="us-west-2",
            aws_access_key_id="testing",
            aws_secret_access_key="testing",
        )
        if "profile_name" in kw:
            # Generator's session: wire DDB to our in-memory table
            def gen_resource(name, **rkw):
                r = MagicMock()
                r.Table.return_value = table
                return r

            def gen_client(svc, **rkw):
                if svc == "cloudformation" and cfn_client is not None:
                    return cfn_client
                if svc == "s3" and s3_client is not None:
                    return s3_client
                return MagicMock()

            s.resource = gen_resource
            s.client = gen_client
        # Guard's session: real session (readonly_guard installs here — tests n1/n2)
        return s

    return factory


# ---------------------------------------------------------------------------
# C1 integration: --unpublish through REAL run_guard_for_move + build_clients
# ---------------------------------------------------------------------------

def test_c1_integration_unpublish_no_process_guard(tmp_path, monkeypatch):
    """C1 integration: runs generator main --unpublish through REAL run_guard_for_move +
    build_clients with separate real sessions (generator and guard).

    Key assertion: readonly_guard.process_guard_installed() is False after the run.
    Mutant n2: pre-FG6.1b code called install_process_guard(), which makes every
    subsequent write in the generator raise ReadOnlyViolation.
    """
    _ensure_no_process_guard()

    model = "meridian-azimuth-v1"
    baseline_sync = "cms-fleet-v3@baseline001234"
    model_sync = "meridian-azimuth-v1@model0056"
    out_dir = str(tmp_path / "live-check")

    table = _IntegTable(model, baseline_sync, model_sync)
    mock_cfn = MagicMock()
    mock_cfn.describe_stacks.return_value = {"Stacks": [{"Outputs": [
        {"OutputKey": "FlinkJarBucketOutput", "OutputValue": "fake-bucket"}]}]}
    factory = _make_session_factory(table, cfn_client=mock_cfn)

    # Patch _Clients read methods so the guard PASSes
    monkeypatch.setattr(_fmgc._Clients, "active_model_refs",
                        lambda self: [(model, model)])
    monkeypatch.setattr(_fmgc._Clients, "has_published_pointer",
                        lambda self, ref: True)
    monkeypatch.setattr(_fmgc._Clients, "moving_cars",
                        lambda self, m: [])
    monkeypatch.setattr(_fmgc._Clients, "fallback_cars",
                        lambda self: [])
    monkeypatch.setattr(_fmgc._Clients, "target_signal_ids",
                        lambda self, m, t: set())
    monkeypatch.setattr(_fmgc._Clients, "powertrain",
                        lambda self, m: "GAS")

    real_rgfm = _fmg.run_guard_for_move

    def _patched_rgfm(base, target_sync_id, *, args, clients=None, grep_runner=None):
        return real_rgfm(base, target_sync_id, args=args, clients=clients,
                         grep_runner=_fake_grep_no_hits)

    monkeypatch.setattr(_fmg, "run_guard_for_move", _patched_rgfm)
    monkeypatch.setenv("CMS_ROOT", str(tmp_path))
    monkeypatch.setenv("ADP_ROOT", str(tmp_path))
    monkeypatch.setenv("AVX_ROOT", str(tmp_path))

    import generate_decoder_manifest as gdm

    with patch("boto3.Session", side_effect=factory):
        rc = gdm.main(["--stage", "test", "--region", "us-west-2",
                       "--manifest", model, "--unpublish",
                       "--out-dir", out_dir])

    assert rc == 0, f"expected exit 0, got {rc}"
    assert table.delete_calls, "delete_item must have been called (pointer write reached the stub)"
    assert not readonly_guard.process_guard_installed(), (
        "process guard must NOT be installed after guarded move. "
        "Mutant n2: pre-FG6.1b code called install_process_guard() making all writes fail."
    )


# ---------------------------------------------------------------------------
# C1 integration: --rollback through REAL run_guard_for_move + build_clients
# ---------------------------------------------------------------------------

def _make_rollback_table(model: str, target_sync: str, old_sync: str):
    """Table for rollback integration: MANIFEST + CURRENT_BUILD + S3 store."""

    class _RollbackTable(_IntegTable):
        def __init__(self):
            super().__init__(model, "cms-fleet-v3@baseline", old_sync)
            base = target_sync.rsplit("@", 1)[0]
            hash12 = target_sync.rsplit("@", 1)[1]
            s3_key = f"fwe-manifests/{base}/{hash12}.bin"
            self._extra[(f"DECODER#{target_sync}#1", "MANIFEST")] = {
                "pk": f"DECODER#{target_sync}#1", "sk": "MANIFEST",
                "decoderManifestName": base,
                "syncId": target_sync,
                "s3Key": s3_key,
            }
            self._s3_key = s3_key
            self._target = target_sync

    return _RollbackTable()


def test_c1_integration_rollback_no_process_guard(tmp_path, monkeypatch):
    """C1 integration: --rollback through REAL run_guard_for_move + build_clients.

    Asserts rc 0, put_item called (pointer write reached stub), process_guard not installed.
    """
    import io
    _ensure_no_process_guard()

    model = "meridian-azimuth-v1"
    target_sync = "meridian-azimuth-v1@abc123def456"
    old_sync = "meridian-azimuth-v1@oldold000001"
    out_dir = str(tmp_path / "live-check")

    # Build manifest bytes for the target sync_id
    # 2b (spec 2026-12-01-fwe-every-sample-stored T4.1) moved the FWE protos to modules/fwe-decode.
    _PROTO_SRC = os.path.join(_SCRIPTS_DIR, "..", "..", "modules", "fwe-decode",
                               "src", "main", "proto", "decoder_manifest.proto")
    _proto_tmpdir = tempfile.mkdtemp(prefix="t_int_rb_")
    subprocess.check_call([
        "protoc", f"--python_out={_proto_tmpdir}",
        f"--proto_path={os.path.dirname(_PROTO_SRC)}", _PROTO_SRC,
    ])
    sys.path.insert(0, _proto_tmpdir)
    import decoder_manifest_pb2 as _pb2  # noqa: E402
    _m = _pb2.DecoderManifest()
    _m.sync_id = target_sync
    _target_bytes = _m.SerializeToString(deterministic=True)

    table = _make_rollback_table(model, target_sync, old_sync)
    mock_s3 = MagicMock()
    mock_s3.get_object.side_effect = lambda **kw: {
        "Body": io.BytesIO(_target_bytes if kw.get("Key", "").endswith(".bin") else b"")
    }
    mock_s3.put_object.return_value = {"VersionId": "v1"}
    mock_cfn = MagicMock()
    mock_cfn.describe_stacks.return_value = {"Stacks": [{"Outputs": [
        {"OutputKey": "FlinkJarBucketOutput", "OutputValue": "fake-bucket"}]}]}

    factory = _make_session_factory(table, s3_client=mock_s3, cfn_client=mock_cfn)

    monkeypatch.setattr(_fmgc._Clients, "active_model_refs",
                        lambda self: [(model, model)])
    monkeypatch.setattr(_fmgc._Clients, "has_published_pointer",
                        lambda self, ref: True)
    monkeypatch.setattr(_fmgc._Clients, "moving_cars",
                        lambda self, m: [])
    monkeypatch.setattr(_fmgc._Clients, "fallback_cars",
                        lambda self: [])
    monkeypatch.setattr(_fmgc._Clients, "target_signal_ids",
                        lambda self, m, t: set())
    monkeypatch.setattr(_fmgc._Clients, "powertrain",
                        lambda self, m: "GAS")

    real_rgfm = _fmg.run_guard_for_move

    def _patched_rgfm(base, target_sync_id, *, args, clients=None, grep_runner=None):
        return real_rgfm(base, target_sync_id, args=args, clients=clients,
                         grep_runner=_fake_grep_no_hits)

    monkeypatch.setattr(_fmg, "run_guard_for_move", _patched_rgfm)
    monkeypatch.setenv("CMS_ROOT", str(tmp_path))
    monkeypatch.setenv("ADP_ROOT", str(tmp_path))
    monkeypatch.setenv("AVX_ROOT", str(tmp_path))

    import generate_decoder_manifest as gdm

    with patch("boto3.Session", side_effect=factory):
        rc = gdm.main(["--stage", "test", "--region", "us-west-2",
                       "--manifest", model, "--rollback", target_sync,
                       "--out-dir", out_dir])

    assert rc == 0, f"expected exit 0, got {rc}"
    assert table.put_calls, "put_item must have been called (pointer write reached the stub)"
    assert not readonly_guard.process_guard_installed(), (
        "process guard must NOT be installed after guarded rollback"
    )


# ---------------------------------------------------------------------------
# W-D: --publish-pointer racing-guard test (catches n5)
# ---------------------------------------------------------------------------

def test_c1_integration_publish_pointer_racing_guard_raises_pointer_raced(tmp_path, monkeypatch):
    """W-D: --publish-pointer through main() with a guard that races the pointer → PointerRaced, no put.

    n5 mutant drops expected_sync_id=_pre_guard_pp_sync_id so publish_pointer re-reads after
    the guard. With the fix, expected_sync_id carries the pre-guard value; when the guard
    changes the DDB pointer, the conditional put fails → PointerRaced.
    Without the fix (n5), publish_pointer reads the new value and the conditional put succeeds
    silently — no PointerRaced raised, so the assert below fails.
    """
    _ensure_no_process_guard()
    import io
    from botocore.exceptions import ClientError as _ClientError

    model = "meridian-azimuth-v1"
    old_sync = f"{model}@aabbcc001122"
    new_sync = f"{model}@raced99999999"
    out_path = str(tmp_path / "dm.bin")
    out_dir = str(tmp_path / "live-check")

    import generate_decoder_manifest as gdm

    # --- in-memory table with racing behaviour ---
    put_calls: list = []

    class _RacingTable:
        def __init__(self):
            self._sync = old_sync
            self._manifest_sync: str | None = None
            self._s3_key: str | None = None

        def get_item(self, Key):
            pk, sk = Key["pk"], Key["sk"]
            if sk == "MANIFEST" and self._manifest_sync:
                return {"Item": {
                    "pk": pk, "sk": "MANIFEST",
                    "decoderManifestName": model,
                    "syncId": self._manifest_sync,
                    "s3Key": self._s3_key,
                }}
            if pk == f"DECODER#{model}#1" and sk == "CURRENT_BUILD":
                if self._sync:
                    return {"Item": {"pk": pk, "sk": "CURRENT_BUILD", "syncId": self._sync}}
                return {}
            return {}

        def put_item(self, Item=None, **kwargs):
            item = Item or kwargs.get("Item", {})
            if item.get("sk") == "MANIFEST":
                self._manifest_sync = item.get("syncId")
                self._s3_key = item.get("s3Key")
                return
            # Conditional CURRENT_BUILD put — enforce expected_sync_id
            expected = (kwargs.get("ExpressionAttributeValues") or {}).get(":expected")
            condition = kwargs.get("ConditionExpression", "")
            if expected is not None and expected != self._sync:
                raise _ClientError(
                    {"Error": {"Code": "ConditionalCheckFailedException", "Message": "race"}},
                    "PutItem",
                )
            if "attribute_not_exists" in str(condition) and self._sync is not None:
                # First-publish guard: attribute_not_exists(pk) — but pointer already exists
                raise _ClientError(
                    {"Error": {"Code": "ConditionalCheckFailedException", "Message": "race"}},
                    "PutItem",
                )
            put_calls.append(item)

        def delete_item(self, **kwargs):
            pass

    table = _RacingTable()
    # Start with no existing pointer so first-publish path is taken
    table._sync = None  # no existing pointer before guard runs

    _s3_store: dict = {}
    mock_s3 = MagicMock()

    def _s3_put(**kw):
        _s3_store[kw.get("Key", "")] = kw.get("Body", b"")
        return {"VersionId": "v1"}

    def _s3_get(**kw):
        return {"Body": io.BytesIO(_s3_store.get(kw.get("Key", ""), b""))}

    mock_s3.put_object.side_effect = _s3_put
    mock_s3.get_object.side_effect = _s3_get

    mock_cfn = MagicMock()
    mock_cfn.describe_stacks.return_value = {"Stacks": [{"Outputs": [
        {"OutputKey": "FlinkJarBucketOutput", "OutputValue": "fake-bucket"}]}]}

    factory = _make_session_factory(table, s3_client=mock_s3, cfn_client=mock_cfn)

    # Patch load_* to return empty lists (no signals → minimal DDB writes)
    monkeypatch.setattr(gdm, "load_can_signals_from_ddb", lambda s, st, r, m=None: [])
    monkeypatch.setattr(gdm, "load_custom_signals_from_ddb", lambda s, st, r, m=None: [])
    monkeypatch.setattr(gdm, "load_obd_signals_from_ddb", lambda s, st, r, m=None: [])

    # Patch _Clients read methods so the guard PASSes
    monkeypatch.setattr(_fmgc._Clients, "active_model_refs",
                        lambda self: [(model, model)])
    monkeypatch.setattr(_fmgc._Clients, "has_published_pointer",
                        lambda self, ref: True)
    monkeypatch.setattr(_fmgc._Clients, "moving_cars",
                        lambda self, m: [])
    monkeypatch.setattr(_fmgc._Clients, "fallback_cars",
                        lambda self: [])
    monkeypatch.setattr(_fmgc._Clients, "target_signal_ids",
                        lambda self, m, t: set())
    monkeypatch.setattr(_fmgc._Clients, "powertrain",
                        lambda self, m: "GAS")

    real_rgfm = _fmg.run_guard_for_move

    def _racing_rgfm(base, target_sync_id, *, args, clients=None, grep_runner=None):
        # Simulate a concurrent operator publishing a pointer during the guard run
        table._sync = new_sync  # guard changes the pointer
        return real_rgfm(base, target_sync_id, args=args, clients=clients,
                         grep_runner=_fake_grep_no_hits)

    monkeypatch.setattr(_fmg, "run_guard_for_move", _racing_rgfm)
    monkeypatch.setenv("CMS_ROOT", str(tmp_path))
    monkeypatch.setenv("ADP_ROOT", str(tmp_path))
    monkeypatch.setenv("AVX_ROOT", str(tmp_path))

    with patch("boto3.Session", side_effect=factory):
        with pytest.raises(gdm.PointerRaced):
            gdm.main(["--stage", "test", "--region", "us-west-2",
                      "--manifest", model, "--publish-pointer",
                      "--out", out_path, "--out-dir", out_dir])

    assert not put_calls, (
        "CURRENT_BUILD put_item must NOT succeed when the pointer was raced. "
        "Mutant n5: dropping expected_sync_id lets publish_pointer re-read the new sync_id "
        "and the conditional put succeeds silently."
    )
