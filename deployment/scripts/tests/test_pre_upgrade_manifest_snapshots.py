# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for pre_upgrade_manifest_snapshots.py.

DynamoDB is a fake table that records every call; ``generate_decoder_manifest.main`` is a fake that writes the
bin and the MANIFEST item the way ``--snapshot-only`` does. No AWS call leaves the process.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pre_upgrade_manifest_snapshots as pums  # noqa: E402

_REFS = ["meridian-a-v1", "meridian-b-v1", "meridian-c-v1"]


def _bin(sync_id: str) -> bytes:
    raw = sync_id.encode()
    return bytes([0x0A, len(raw)]) + raw


class _Events:
    def __init__(self, log):
        self.log = log

    def register(self, event, handler, unique_id=None):
        self.log.append(("register", event))


class _Table:
    """Fake table keyed by (pk, sk). Records reads and every write, by whom."""

    def __init__(self, items=None, empty_refs=()):
        self.items = dict(items or {})
        self.reads, self.writes = [], []
        self.writer = "script"   # flipped to "main" while the fake main runs
        self.empty_refs = set(empty_refs)   # refs whose partition has no SIGNAL_DECODER# row
        self.queries = []

    def query(self, **kwargs):
        """Decoder-row probe: one row unless the ref is in empty_refs. Reads the pk from the key condition."""
        self.queries.append(kwargs)
        pk = kwargs["KeyConditionExpression"].get_expression()["values"][0].get_expression()["values"][1]
        ref = pk[len("DECODER#"):-len("#1")]
        if ref in self.empty_refs:
            return {"Items": []}
        return {"Items": [{"pk": pk, "sk": "SIGNAL_DECODER#Vehicle.Speed"}]}

    def get_item(self, **kwargs):
        self.reads.append(kwargs)
        item = self.items.get((kwargs["Key"]["pk"], kwargs["Key"]["sk"]))
        return {"Item": item} if item is not None else {}

    def put_item(self, **kwargs):
        self.writes.append((self.writer, "put", kwargs["Item"]["pk"], kwargs["Item"]["sk"]))
        self.items[(kwargs["Item"]["pk"], kwargs["Item"]["sk"])] = kwargs["Item"]

    def delete_item(self, **kwargs):
        self.writes.append((self.writer, "delete", kwargs["Key"]["pk"], kwargs["Key"]["sk"]))
        self.items.pop((kwargs["Key"]["pk"], kwargs["Key"]["sk"]), None)

    def update_item(self, **kwargs):
        self.writes.append((self.writer, "update", kwargs["Key"]["pk"], kwargs["Key"]["sk"]))


class _Session:
    def __init__(self, table):
        self.log = []
        self.events = _Events(self.log)
        self.table = table

    def resource(self, name, region_name=None):
        table = self.table

        class _Res:
            def Table(self, tname):  # noqa: N802
                table.name = tname
                return table

        return _Res()


def _pointer(ref, sync_id, **manifest_extra):
    """A published pointer and its MANIFEST item (publish_pointer requires one, with an s3Key)."""
    return {(f"DECODER#{ref}#1", "CURRENT_BUILD"): {"pk": f"DECODER#{ref}#1", "sk": "CURRENT_BUILD",
                                                     "syncId": sync_id},
            (f"DECODER#{sync_id}#1", "MANIFEST"): {"pk": f"DECODER#{sync_id}#1", "sk": "MANIFEST", "syncId": sync_id,
                                                  "s3Key": f"fwe-manifests/{sync_id}.bin", **manifest_extra}}


class _FakeMain:
    """Stands in for generate_decoder_manifest.main --snapshot-only."""

    def __init__(self, table, rc=0, sync_for=None, manifest_extra=None, write_manifest=True):
        self.table, self.rc, self.calls = table, rc, []
        self.sync_for = sync_for or (lambda ref: f"{ref}@old1")
        self.manifest_extra = manifest_extra or {}
        self.write_manifest = write_manifest

    def __call__(self, argv):
        # A failing run still writes the MANIFEST item and the bin first, as the real --snapshot-only path does
        # when the S3 upload fails after them; only rc tells the caller it failed.
        self.calls.append(list(argv))
        ref = argv[argv.index("--manifest") + 1]
        out = argv[argv.index("--out") + 1]
        sync_id = self.sync_for(ref)
        self.table.writer = "main"
        try:
            if self.write_manifest:
                item = {"pk": f"DECODER#{sync_id}#1", "sk": "MANIFEST", "syncId": sync_id,
                        "decoderManifestName": ref, "s3Key": f"fwe-manifests/{sync_id}.bin"}
                item.update(self.manifest_extra)
                self.table.put_item(Item=item)
        finally:
            self.table.writer = "script"
        with open(out, "wb") as fh:
            fh.write(_bin(sync_id))
        return self.rc


@pytest.fixture
def env(tmp_path):
    yaml_path = tmp_path / "models.yaml"
    yaml_path.write_text(
        "models:\n" + "".join(f"  M{i}:\n    decoderManifestRef: {r}\n" for i, r in enumerate(_REFS))
    )
    out = tmp_path / "record.json"

    def run(table, fake_main, extra=None, out_path=None):
        argv = ["--stage", "staging", "--region", "us-west-2", "--out", str(out_path or out),
                "--models-yaml", str(yaml_path)] + (extra or [])
        return pums.main(argv, session=_Session(table), gdm_main=fake_main)

    return run, out


def _pointer_writes(table):
    return [w for w in table.writes if w[3] == "CURRENT_BUILD"]


# MUST 2 / 4 / 5 — happy path, mixed pointer + snapshot


def test_pointer_ref_recorded_and_not_snapshotted(env, capsys):
    """M1: a ref with a pointer records the pointer's syncId and gets no main call."""
    run, out = env
    table = _Table(_pointer("meridian-b-v1", "meridian-b-v1@pub9"))
    fake = _FakeMain(table)
    assert run(table, fake) == 0
    record = json.loads(out.read_text())
    assert record["models"] == [
        {"ref": "meridian-a-v1", "rollback_sync_id": "meridian-a-v1@old1", "source": "snapshot"},
        {"ref": "meridian-b-v1", "rollback_sync_id": "meridian-b-v1@pub9", "source": "pointer"},
        {"ref": "meridian-c-v1", "rollback_sync_id": "meridian-c-v1@old1", "source": "snapshot"},
    ]
    assert [c[c.index("--manifest") + 1] for c in fake.calls] == ["meridian-a-v1", "meridian-c-v1"]
    for call in fake.calls:
        assert "--snapshot-only" in call
        assert call[:4] == ["--stage", "staging", "--region", "us-west-2"]
        assert call[call.index("--out") + 1].endswith(f"{call[call.index('--manifest') + 1]}.bin")


def test_record_shape_sha_and_rollback_lines(env, capsys):
    run, out = env
    table = _Table()
    assert run(table, _FakeMain(table)) == 0
    payload = out.read_bytes()
    record = json.loads(payload)
    assert record["stage"] == "staging" and record["region"] == "us-west-2" and record["written_at"]
    assert [m["ref"] for m in record["models"]] == _REFS
    text = capsys.readouterr().out
    assert hashlib.sha256(payload).hexdigest() in text
    for ref in _REFS:
        assert (f"generate_decoder_manifest.py --stage staging --region us-west-2 --manifest {ref} "
                f"--rollback {ref}@old1") in text


def test_reads_are_consistent(env):
    run, _ = env
    table = _Table()
    assert run(table, _FakeMain(table)) == 0
    assert table.reads and all(r.get("ConsistentRead") is True for r in table.reads)
    sks = [r["Key"]["sk"] for r in table.reads]
    assert sks.count("CURRENT_BUILD") == len(_REFS) and sks.count("MANIFEST") == len(_REFS)


def test_profile_passed_to_main(env):
    run, _ = env
    table = _Table()
    fake = _FakeMain(table)
    assert run(table, fake, extra=["--profile", "cms"]) == 0
    assert all(c[c.index("--profile") + 1] == "cms" for c in fake.calls)


def test_never_writes_a_pointer(env):
    """MUST 5: the only writes are main's snapshot MANIFEST items; no CURRENT_BUILD write of any kind."""
    run, _ = env
    table = _Table(_pointer("meridian-a-v1", "meridian-a-v1@pub1"))
    assert run(table, _FakeMain(table)) == 0
    assert _pointer_writes(table) == []
    assert all(w[0] == "main" and w[1] == "put" and w[3] == "MANIFEST" for w in table.writes)
    assert table.items[("DECODER#meridian-a-v1#1", "CURRENT_BUILD")]["syncId"] == "meridian-a-v1@pub1"


# MUST 2 failures


def test_vss_units_manifest_refused(env, capsys):
    """M2: a MANIFEST already carrying vssUnits is not a pre-upgrade build: exit 2, no record."""
    run, out = env
    table = _Table()
    assert run(table, _FakeMain(table, manifest_extra={"vssUnits": "6.1"})) == 2
    assert not out.exists()
    assert "already in VSS units" in capsys.readouterr().err


def test_main_nonzero_rc_fails(env):
    """M4: main rc != 0 → exit 1, no record."""
    run, out = env
    table = _Table()
    assert run(table, _FakeMain(table, rc=3)) == 1
    assert not out.exists()


def test_bin_for_other_ref_refused(env):
    """M6: a bin whose sync ID base is another ref → exit 2, no record."""
    run, out = env
    table = _Table()
    fake = _FakeMain(table, sync_for=lambda ref: "meridian-z-v1@old1")
    assert run(table, fake) == 2
    assert not out.exists()


def test_missing_manifest_item_fails(env):
    run, out = env
    table = _Table()
    assert run(table, _FakeMain(table, write_manifest=False)) == 1
    assert not out.exists()


def test_manifest_without_s3key_fails(env):
    run, out = env
    table = _Table()
    assert run(table, _FakeMain(table, manifest_extra={"s3Key": ""})) == 1
    assert not out.exists()


def test_pointer_without_sync_id_refused(env):
    run, out = env
    table = _Table({("DECODER#meridian-a-v1#1", "CURRENT_BUILD"): {"pk": "x", "sk": "CURRENT_BUILD"}})
    assert run(table, _FakeMain(table)) == 2
    assert not out.exists()


# MUST 1 — existing --out


def test_existing_out_not_overwritten(env):
    """M3: an existing --out → exit 2 before any read or main call; the file is untouched."""
    run, out = env
    out.write_text("previous record\n")
    table = _Table()
    fake = _FakeMain(table)
    assert run(table, fake) == 2
    assert out.read_text() == "previous record\n"
    assert table.reads == [] and fake.calls == []


def test_existing_out_not_overwritten_dry_run(env):
    run, out = env
    out.write_text("previous record\n")
    table = _Table()
    assert run(table, _FakeMain(table), extra=["--dry-run"]) == 2
    assert out.read_text() == "previous record\n" and table.reads == []


def test_missing_required_arg_exits_2():
    assert pums.main(["--stage", "staging", "--region", "us-west-2"], session=_Session(_Table()),
                     gdm_main=lambda a: 0) == 2


# MUST 3 — dry run


def test_dry_run_reads_pointers_only(env, capsys):
    """M5: --dry-run calls no main, writes no file, reads only pointers (and a pointer's MANIFEST, c2 S2), on a
    guarded session."""
    run, out = env
    table = _Table(_pointer("meridian-b-v1", "meridian-b-v1@pub9"))
    fake = _FakeMain(table)
    session = _Session(table)
    argv = ["--stage", "staging", "--region", "us-west-2", "--out", str(out),
            "--models-yaml", str(out.parent / "models.yaml"), "--dry-run"]
    assert pums.main(argv, session=session, gdm_main=fake) == 0
    assert fake.calls == [] and not out.exists() and table.writes == []
    assert [r["Key"]["sk"] for r in table.reads] == ["CURRENT_BUILD"] * len(_REFS) + ["MANIFEST"]
    assert any(e[0] == "register" for e in session.log)
    text = capsys.readouterr().out
    assert "meridian-a-v1: no pointer: would snapshot" in text
    assert "meridian-b-v1: pointer meridian-b-v1@pub9" in text


def test_pointer_already_in_vss_units_refused(env):
    """A re-run after step 4.9: the pointer names a VSS build, which is no pre-upgrade target (exit 2, no record)."""
    run, out = env
    table = _Table(_pointer("meridian-b-v1", "meridian-b-v1@vss1", vssUnits="6.1"))
    assert run(table, _FakeMain(table)) == 2
    assert not out.exists()


# ---------------------------------------------------------------------------
# Review p286 cycle 2
# ---------------------------------------------------------------------------

def test_no_profile_anywhere_refused_before_any_call(tmp_path, monkeypatch):
    """W1: without --profile or AWS_PROFILE the reads would use the default chain while the snapshot writes use the
    "default" profile; refuse (exit 2) before any session or file."""
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.setattr(pums.boto3, "Session", lambda **_kw: pytest.fail("session created"))
    out = tmp_path / "r.json"
    rc = pums.main(["--stage", "staging", "--region", "us-west-2", "--out", str(out)],
                   gdm_main=lambda argv: pytest.fail("main called"))
    assert rc == 2 and not out.exists()


@pytest.mark.parametrize("flag, env_profile, want", [
    (None, "envprof", "envprof"),
    ("cliprof", "envprof", "cliprof"),
])
def test_snapshot_builder_gets_the_same_profile(env, monkeypatch, flag, env_profile, want):
    """W1: the profile the script resolves is the one passed to generate_decoder_manifest.main."""
    monkeypatch.setenv("AWS_PROFILE", env_profile)
    run, _out = env
    table = _Table()
    fake = _FakeMain(table)
    assert run(table, fake, extra=(["--profile", flag] if flag else [])) == 0
    assert fake.calls and all(c[c.index("--profile") + 1] == want for c in fake.calls)


def test_builder_exception_is_exit_1(env):
    """S1: an exception inside the snapshot build (e.g. the S3 upload) is a failed build, exit 1, no record."""
    run, out = env
    table = _Table()

    def boom(argv):
        raise RuntimeError("upload failed")

    assert run(table, boom) == 1
    assert not out.exists()


def test_dry_run_predicts_the_vss_pointer_refusal(env):
    """S2: the dry run reads the pointer's MANIFEST too and refuses a VSS build, as the real run does."""
    run, out = env
    table = _Table(_pointer("meridian-b-v1", "meridian-b-v1@vss1", vssUnits="6.1"))
    assert run(table, _FakeMain(table), extra=["--dry-run"]) == 2
    assert not out.exists() and not table.writes


@pytest.mark.parametrize("flag, env_profile, want", [
    (None, "envprof", "envprof"),
    ("cliprof", "envprof", "cliprof"),
])
def test_read_session_uses_the_builders_profile(tmp_path, monkeypatch, capsys, flag, env_profile, want):
    """Review p286 c3 W1: the script's own read session names the same profile it passes to the builder, so env-var
    keys can't give the reads one account and the snapshot writes another."""
    monkeypatch.setenv("AWS_PROFILE", env_profile)
    yaml_path = tmp_path / "models.yaml"
    yaml_path.write_text("models:\n" + "".join(f"  M{i}:\n    decoderManifestRef: {r}\n" for i, r in enumerate(_REFS)))
    table = _Table()
    seen = []

    def fake_session(**kw):
        seen.append(kw)
        return _Session(table)

    monkeypatch.setattr(pums.boto3, "Session", fake_session)
    fake = _FakeMain(table)
    argv = ["--stage", "staging", "--region", "us-west-2", "--out", str(tmp_path / "r.json"),
            "--models-yaml", str(yaml_path)] + (["--profile", flag] if flag else [])
    assert pums.main(argv, gdm_main=fake) == 0
    assert [kw.get("profile_name") for kw in seen] == [want]
    assert f"generate_decoder_manifest.py --profile {want} --stage staging" in capsys.readouterr().out
    assert fake.calls and all(c[c.index("--profile") + 1] == want for c in fake.calls)


# v0.5.x shape (prompt 358): Meridian partitions with no decoder rows and no pointer


def test_empty_partition_gets_no_snapshot_and_no_target(env, capsys):
    run, out = env
    table = _Table(_pointer("meridian-c-v1", "meridian-c-v1@ptr1"), empty_refs={"meridian-a-v1"})
    fake = _FakeMain(table)
    assert run(table, fake) == 0
    rec = json.loads(out.read_text())
    by = {m["ref"]: m for m in rec["models"]}
    assert by["meridian-a-v1"] == {"ref": "meridian-a-v1", "rollback_sync_id": None, "source": "none",
                                   "reason": pums.NO_TARGET_REASON}
    assert by["meridian-b-v1"]["source"] == "snapshot"
    assert by["meridian-c-v1"]["source"] == "pointer"
    assert [c[c.index("--manifest") + 1] for c in fake.calls] == ["meridian-b-v1"]
    printed = capsys.readouterr().out
    assert "--manifest meridian-a-v1 --rollback" not in printed
    assert "meridian-a-v1: no rollback target" in printed


def test_empty_partition_probe_is_consistent_and_scoped(env):
    run, _out = env
    table = _Table(empty_refs=set(_REFS))
    fake = _FakeMain(table)
    assert run(table, fake) == 0
    assert fake.calls == [] and table.writes == []
    assert len(table.queries) == len(_REFS)
    for q in table.queries:
        assert q["ConsistentRead"] is True
        assert q["KeyConditionExpression"].get_expression()["values"][1].get_expression()["values"][1] \
            == "SIGNAL_DECODER#"


def test_pointer_ref_is_not_probed(env):
    """A ref with a pointer keeps its pointer target even with an empty partition (not a v0.5.x first publish)."""
    run, out = env
    table = _Table(_pointer("meridian-a-v1", "meridian-a-v1@ptr1"), empty_refs={"meridian-a-v1"})
    assert run(table, _FakeMain(table)) == 0
    by = {m["ref"]: m for m in json.loads(out.read_text())["models"]}
    assert by["meridian-a-v1"] == {"ref": "meridian-a-v1", "rollback_sync_id": "meridian-a-v1@ptr1",
                                   "source": "pointer"}


def test_dry_run_reports_empty_partition(env, capsys):
    run, out = env
    table = _Table(empty_refs={"meridian-b-v1"})
    assert run(table, _FakeMain(table), extra=["--dry-run"]) == 0
    printed = capsys.readouterr().out
    assert f"meridian-b-v1: {pums.NO_TARGET_REASON}" in printed
    assert "meridian-a-v1: no pointer: would snapshot" in printed
    assert not out.exists() and table.writes == []
