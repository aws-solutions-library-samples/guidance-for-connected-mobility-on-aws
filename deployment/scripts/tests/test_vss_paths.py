# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for _lib/vss_paths.py — table loaders, boundary matcher, and scanner.

Spec: .kiro/specs/2026-12-07-vss-6-1-signal-alignment/spec.md § D5
Task: T3.1c
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

_SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

from _lib.vss_paths import (  # noqa: E402
    find_old_paths,
    load_conversions,
    load_renames,
    load_retired_ids,
    load_value_maps,
    scan_tracked_files,
)


# ---------------------------------------------------------------------------
# 1. Shipped tables load and validate
# ---------------------------------------------------------------------------

class TestShippedTables:
    def test_renames_has_252_keys(self):
        renames = load_renames()
        assert len(renames) == 252

    def test_retired_has_67_to_196(self):
        retired = load_retired_ids()
        assert retired["67"] == "196"

    def test_conversions_66_factor(self):
        conversions = load_conversions()
        assert conversions["66"]["factor"] == pytest.approx(1.609344)

    def test_value_maps_loads_drops_about(self):
        vm = load_value_maps()
        assert "about" not in vm
        assert len(vm) > 0
        for v in vm.values():
            assert v["kind"] == "map"
            assert v["map"]


# ---------------------------------------------------------------------------
# 2. Validation rejects bad tables
# ---------------------------------------------------------------------------

class TestValidationRenames:
    def test_key_not_vehicle_prefix(self, tmp_path):
        p = tmp_path / "bad.json"
        p.write_text(json.dumps({"NotVehicle.Speed": "Vehicle.NewSpeed"}))
        with pytest.raises(ValueError, match="Vehicle\\."):
            load_renames(path=p)

    def test_value_not_vehicle_prefix(self, tmp_path):
        p = tmp_path / "bad.json"
        p.write_text(json.dumps({"Vehicle.Speed": "NotVehicle.Speed"}))
        with pytest.raises(ValueError):
            load_renames(path=p)

    def test_self_map(self, tmp_path):
        p = tmp_path / "bad.json"
        p.write_text(json.dumps({"Vehicle.Speed": "Vehicle.Speed"}))
        with pytest.raises(ValueError, match="itself"):
            load_renames(path=p)

    def test_no_chains(self, tmp_path):
        p = tmp_path / "bad.json"
        p.write_text(json.dumps({
            "Vehicle.Speed": "Vehicle.NewSpeed",
            "Vehicle.NewSpeed": "Vehicle.FinalSpeed",
        }))
        with pytest.raises(ValueError, match="chain"):
            load_renames(path=p)


class TestValidationRetired:
    def test_key_not_digit(self, tmp_path):
        p = tmp_path / "bad.json"
        p.write_text(json.dumps({"retired": {"abc": "123"}}))
        with pytest.raises(ValueError, match="digit"):
            load_retired_ids(path=p)

    def test_value_not_digit(self, tmp_path):
        p = tmp_path / "bad.json"
        p.write_text(json.dumps({"retired": {"123": "abc"}}))
        with pytest.raises(ValueError, match="digit"):
            load_retired_ids(path=p)

    def test_self_map(self, tmp_path):
        p = tmp_path / "bad.json"
        p.write_text(json.dumps({"retired": {"123": "123"}}))
        with pytest.raises(ValueError, match="itself"):
            load_retired_ids(path=p)

    def test_chain(self, tmp_path):
        p = tmp_path / "bad.json"
        p.write_text(json.dumps({"retired": {"100": "101", "101": "102"}}))
        with pytest.raises(ValueError, match="chain|retired key"):
            load_retired_ids(path=p)


class TestValidationConversions:
    def _entry(self, **kwargs):
        base = {
            "old_path": "Vehicle.Speed",
            "new_path": "Vehicle.Speed",
            "from_unit": "mph",
            "to_unit": "km/h",
            "factor": 1.609344,
            "offset": 0.0,
        }
        base.update(kwargs)
        return {"1": base}

    def test_zero_factor(self, tmp_path):
        p = tmp_path / "bad.json"
        p.write_text(json.dumps(self._entry(factor=0)))
        with pytest.raises(ValueError, match="zero"):
            load_conversions(path=p)

    def test_non_number_factor(self, tmp_path):
        p = tmp_path / "bad.json"
        p.write_text(json.dumps(self._entry(factor="bad")))
        with pytest.raises(ValueError):
            load_conversions(path=p)

    def test_non_number_offset(self, tmp_path):
        p = tmp_path / "bad.json"
        p.write_text(json.dumps(self._entry(offset="bad")))
        with pytest.raises(ValueError):
            load_conversions(path=p)

    def test_same_units(self, tmp_path):
        p = tmp_path / "bad.json"
        p.write_text(json.dumps(self._entry(from_unit="km/h", to_unit="km/h")))
        with pytest.raises(ValueError, match="from_unit"):
            load_conversions(path=p)


class TestValidationValueMaps:
    def test_wrong_kind(self, tmp_path):
        p = tmp_path / "bad.json"
        p.write_text(json.dumps({
            "1": {"vss_path": "Vehicle.X", "kind": "range", "map": {"0": "OFF"}},
        }))
        with pytest.raises(ValueError, match="kind"):
            load_value_maps(path=p)

    def test_empty_map(self, tmp_path):
        p = tmp_path / "bad.json"
        p.write_text(json.dumps({
            "1": {"vss_path": "Vehicle.X", "kind": "map", "map": {}},
        }))
        with pytest.raises(ValueError, match="empty"):
            load_value_maps(path=p)


# ---------------------------------------------------------------------------
# 3. Boundary matcher
# ---------------------------------------------------------------------------

PATH = "Vehicle.Speed"


class TestFindOldPaths:
    def test_exact_match(self):
        result = find_old_paths("Vehicle.Speed", [PATH])
        assert result == [(0, PATH)]

    def test_sentence_ending_dot_matches(self):
        # "Vehicle.Speed." — the trailing dot is a sentence terminator
        result = find_old_paths("speed is Vehicle.Speed.", [PATH])
        assert any(op == PATH for _, op in result)

    def test_followed_by_dot_max_no_match(self):
        # Vehicle.Speed.Max — blocked by (?!\.[A-Za-z0-9_])
        result = find_old_paths("Vehicle.Speed.Max", [PATH])
        assert result == []

    def test_followed_by_alpha_no_match(self):
        result = find_old_paths("Vehicle.SpeedX", [PATH])
        assert result == []

    def test_followed_by_underscore_no_match(self):
        result = find_old_paths("Vehicle.Speed_max", [PATH])
        assert result == []

    def test_preceded_by_letter_no_match(self):
        result = find_old_paths("xVehicle.Speed", [PATH])
        assert result == []

    def test_preceded_by_digit_no_match(self):
        result = find_old_paths("1Vehicle.Speed", [PATH])
        assert result == []

    def test_preceded_by_underscore_no_match(self):
        result = find_old_paths("_Vehicle.Speed", [PATH])
        assert result == []

    def test_inside_quotes_matches(self):
        result = find_old_paths('"Vehicle.Speed"', [PATH])
        assert any(op == PATH for _, op in result)

    def test_after_slash_matches(self):
        result = find_old_paths("/Vehicle.Speed ", [PATH])
        assert any(op == PATH for _, op in result)

    def test_after_paren_matches(self):
        result = find_old_paths("(Vehicle.Speed)", [PATH])
        assert any(op == PATH for _, op in result)

    @staticmethod
    def _prefix_pair() -> tuple[str, str]:
        """A (longer, shorter) pair of old paths from the renames file where the shorter is a
        string prefix of the longer with no ``.`` at the join (e.g. ``...CoolantTemp`` /
        ``...CoolantTemperature``) — the case the longest-match rule exists for."""
        olds = sorted(load_renames())
        pairs = [
            (lo, sh) for sh in olds for lo in olds
            if lo != sh and lo.startswith(sh) and lo[len(sh)].isalnum()
        ]
        assert pairs, "renames file has no same-segment prefix pair of old paths"
        longer, shorter = min(pairs)
        assert longer.startswith(shorter) and longer[len(shorter)] != "."
        return longer, shorter

    def test_longer_wins_over_shorter(self):
        longer, shorter = self._prefix_pair()
        line = f"signal = {longer}"
        result = find_old_paths(line, [longer, shorter])
        paths = [op for _, op in result]
        assert longer in paths
        assert shorter not in paths

    def test_shorter_matches_when_alone(self):
        longer, shorter = self._prefix_pair()
        line = f"signal = {shorter}"
        result = find_old_paths(line, [longer, shorter])
        paths = [op for _, op in result]
        assert shorter in paths
        assert longer not in paths

    def test_empty_old_paths(self):
        assert find_old_paths("Vehicle.Speed", []) == []


# ---------------------------------------------------------------------------
# 4. scan_tracked_files on a throwaway git repo
# ---------------------------------------------------------------------------

class TestScanTrackedFiles:
    def test_finds_tracked_py_ignores_rest(self, tmp_path):
        repo = tmp_path / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)

        old_path = "Vehicle.OldSpeed"

        # Tracked .py file — should be found
        (repo / "scanner.py").write_text(f'signal = "{old_path}"\n')
        # Untracked file — should NOT be found
        (repo / "untracked.py").write_text(f'signal = "{old_path}"\n')
        # Tracked .md file — wrong suffix, should NOT be found
        (repo / "README.md").write_text(f"See {old_path}\n")
        # Tracked .py under allowed prefix — should NOT be found
        fixtures = repo / "fixtures"
        fixtures.mkdir()
        (fixtures / "pre_rename.py").write_text(f'OLD = "{old_path}"\n')

        # Stage only the files that should be tracked (not untracked.py)
        subprocess.run(
            ["git", "-C", str(repo), "add",
             "scanner.py", "README.md", "fixtures/pre_rename.py"],
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(repo), "-c", "user.email=t@t", "-c",
             "user.name=t", "commit", "-qm", "x"],
            check=True,
        )

        results = scan_tracked_files(str(repo), [old_path], allow_prefixes=("fixtures/",))

        rel_paths = [r[0] for r in results]

        # Tracked .py hit is found
        assert "scanner.py" in rel_paths

        # Untracked file is NOT found
        assert "untracked.py" not in rel_paths

        # .md suffix filtered out
        assert "README.md" not in rel_paths

        # Allowed-prefix path filtered out
        assert not any(r.startswith("fixtures/") for r in rel_paths)

        # Correct line number and path value
        hits = [r for r in results if r[0] == "scanner.py"]
        assert len(hits) == 1
        assert hits[0][1] == 1  # 1-based
        assert hits[0][2] == old_path


# ---------------------------------------------------------------------------
# Review g3a cycle 1 (W3): renames-by-id-6.1.json agrees with the renames file and the retired IDs
# ---------------------------------------------------------------------------

from _lib.vss_paths import load_renames_by_id, SCAN_SUFFIXES  # noqa: E402


class TestRenamesById:
    def test_shipped_table_is_consistent(self):
        by_id = load_renames_by_id()
        assert len(by_id) == 253
        assert sum("retired_to" in e for e in by_id.values()) == 68
        e = by_id["67"]
        # The old path is not spelled here (D5: no old path outside the allowed places); it is the renames key.
        assert (set(e), e["new"], e["retired_to"]) == (
            {"old", "new", "retired_to"}, "Vehicle.Chassis.Axle.Row1.Wheel.Left.Tire.Pressure", "196")
        assert load_renames()[e["old"]] == e["new"] and e["old"].startswith("Vehicle.Tires.")

    def _write(self, tmp_path, by_id):
        p = tmp_path / "by_id.json"
        p.write_text(json.dumps(by_id))
        return p

    def test_disagreeing_new_path_rejected(self, tmp_path):
        p = self._write(tmp_path, {"1": {"old": "Vehicle.A", "new": "Vehicle.C"}})
        with pytest.raises(ValueError, match="disagrees"):
            load_renames_by_id(p, renames={"Vehicle.A": "Vehicle.B"}, retired={})

    def test_renames_key_without_entry_rejected(self, tmp_path):
        p = self._write(tmp_path, {"1": {"old": "Vehicle.A", "new": "Vehicle.B"}})
        with pytest.raises(ValueError, match="no renames-by-id entry"):
            load_renames_by_id(p, renames={"Vehicle.A": "Vehicle.B", "Vehicle.X": "Vehicle.Y"}, retired={})

    def test_retired_mismatch_rejected_both_ways(self, tmp_path):
        p = self._write(tmp_path, {"1": {"old": "Vehicle.A", "new": "Vehicle.B", "retired_to": "2"}})
        with pytest.raises(ValueError, match="retired_to"):
            load_renames_by_id(p, renames={"Vehicle.A": "Vehicle.B"}, retired={"1": "3"})
        p2 = self._write(tmp_path, {"1": {"old": "Vehicle.A", "new": "Vehicle.B"}})
        with pytest.raises(ValueError, match="retires it"):
            load_renames_by_id(p2, renames={"Vehicle.A": "Vehicle.B"}, retired={"1": "3"})
        p3 = self._write(tmp_path, {"1": {"old": "Vehicle.A", "new": "Vehicle.B"}})
        with pytest.raises(ValueError, match="retired IDs with no"):
            load_renames_by_id(p3, renames={"Vehicle.A": "Vehicle.B"}, retired={"9": "1"})

    def test_entry_without_new_rejected(self, tmp_path):
        p = self._write(tmp_path, {"1": {"old": "Vehicle.A"}})
        with pytest.raises(ValueError, match="lacks old or new"):
            load_renames_by_id(p, renames={"Vehicle.A": "Vehicle.B"}, retired={})


# ---------------------------------------------------------------------------
# Review g3a cycle 1 (W5): every D5 suffix is scanned
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("suffix", [".json", ".dbc", ".yaml", ".yml", ".py", ".java", ".ts", ".tsx", ".swift"])
def test_scan_covers_each_d5_suffix(tmp_path, suffix):
    assert suffix in SCAN_SUFFIXES
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / f"f{suffix}").write_text('x "Vehicle.OldSpeed" y\n')
    subprocess.run(["git", "-C", str(repo), "add", f"f{suffix}"], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "x"],
                   check=True)
    assert scan_tracked_files(str(repo), ["Vehicle.OldSpeed"]) == [(f"f{suffix}", 1, "Vehicle.OldSpeed")]


# ---------------------------------------------------------------------------
# Group 3C C1.0 / T3.9: retired IDs' old paths; the scan's prefilter
# ---------------------------------------------------------------------------

def _repo_with(tmp_path, name, text):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / name).write_text(text)
    subprocess.run(["git", "-C", str(repo), "add", name], check=True)
    return repo


def test_scan_finds_paths_not_starting_vehicle(tmp_path):
    """The `Vehicle.` prefilter applies only when every old path starts with it (mutant: unconditional → missed)."""
    repo = _repo_with(tmp_path, "a.py", 'X = "Other.Thing"\n')
    assert scan_tracked_files(str(repo), ["Other.Thing"]) == [("a.py", 1, "Other.Thing")]


def test_scan_matches_line_with_vehicle_elsewhere_in_file(tmp_path):
    repo = _repo_with(tmp_path, "a.py", '# no match here\nX = "Vehicle.OldSpeed"\n')
    assert scan_tracked_files(str(repo), ["Vehicle.OldSpeed"]) == [("a.py", 2, "Vehicle.OldSpeed")]


def test_retired_old_paths_are_the_retired_ids_old_paths():
    """T3.9: every rename applies; ``retired_old_paths()`` names only the 68 retired IDs' old paths (67 paths)."""
    from _lib import vss_paths as vp
    from _lib.vss_paths import load_renames, load_renames_by_id, load_retired_ids, retired_old_paths

    renames, retired, by_id = load_renames(), load_retired_ids(), load_renames_by_id()
    olds = retired_old_paths()
    assert set(olds) == {e["old"] for sid, e in by_id.items() if sid in retired and e["old"] in renames}
    assert all(sid in retired for sid in olds.values())
    assert len(olds) == 67
    # 175 (kept) was held with 174's merge until T3.9; it is an ordinary rename now.
    assert by_id["175"]["old"] not in olds and by_id["175"]["old"] in renames
    assert not hasattr(vp, "kept_renames") and not hasattr(vp, "_held_kept_olds")


def test_rename_capture_defaults_to_every_rename():
    """Mutant: the default back to a kept-only subset → a retired ID's old path stays in the capture → caught."""
    from _lib.vss_paths import load_renames, rename_capture, retired_old_paths

    renames = load_renames()
    old = sorted(retired_old_paths())[0]
    assert rename_capture({"k": [f"SIGNAL_DECODER#{old}"]}) == {"k": [f"SIGNAL_DECODER#{renames[old]}"]}


def test_rename_capture_walks_strings_keys_and_sort_keys():
    from _lib.vss_paths import rename_capture

    ren = {"Vehicle.Old.A": "Vehicle.New.A"}
    cap = {"rows": [{"sk": "SIGNAL_DECODER#Vehicle.Old.A", "fqn": "Vehicle.Old.A", "n": 3}],
           "ids": [["Vehicle.Old.A", 7]], "Vehicle.Old.A": "x", "other": "Vehicle.Old.AB"}
    out = rename_capture(cap, ren)
    assert out == {"rows": [{"sk": "SIGNAL_DECODER#Vehicle.New.A", "fqn": "Vehicle.New.A", "n": 3}],
                   "ids": [["Vehicle.New.A", 7]], "Vehicle.New.A": "x", "other": "Vehicle.Old.AB"}
    assert cap["rows"][0]["fqn"] == "Vehicle.Old.A"   # input untouched


def _decoder_from_pair():
    """(retired, canonical) for one ``decoder_from`` entry of cleanup-6.1.json, as ints."""
    from _lib.vss_paths import VSS_DIR

    with open(VSS_DIR / "cleanup-6.1.json") as fh:
        canon, retired = sorted(json.load(fh)["decoder_from"].items())[0]
    return int(retired), int(canon)


def _plain_retired_pair():
    """(retired, canonical) for a retired ID not in ``decoder_from`` whose canonical's path also changes, as ints."""
    from _lib.vss_paths import load_renames_by_id, load_retired_ids

    skip = set(_decoder_from_pair())
    by_id = load_renames_by_id()
    k, v = next((k, v) for k, v in sorted(load_retired_ids().items(), key=lambda kv: int(kv[0]))
                if int(k) not in skip and int(v) not in skip and v in by_id)
    return int(k), int(v)


def _row(sid, fqn, payload):
    return {"signalId": sid, "fullyQualifiedName": fqn, "sk": "SIGNAL_DECODER#" + fqn, "signalDecoderPayload": payload}


def test_merge_capture_rows_drops_retired_and_swaps_decoder_from():
    """Mutants: a retired row kept, or decoder_from's canonical keeping its own bytes → caught."""
    from _lib.vss_paths import load_renames_by_id, merge_capture_rows

    by_id = load_renames_by_id()
    ret, canon = _plain_retired_pair()
    df_ret, df_canon = _decoder_from_pair()
    rows = [_row(ret, by_id[str(ret)]["old"], "r"), _row(canon, by_id[str(canon)]["old"], "c"),
            _row(df_ret, by_id[str(df_ret)]["old"], "df-retired-bytes"),
            _row(df_canon, by_id[str(df_canon)]["old"], "df-canonical-bytes")]
    before = json.dumps(rows, sort_keys=True)
    out = {r["signalId"]: r for r in merge_capture_rows(rows)}
    assert set(out) == {canon, df_canon}                                    # retired rows dropped
    assert out[canon]["signalDecoderPayload"] == "c"
    assert out[canon]["fullyQualifiedName"] == by_id[str(canon)]["new"]
    assert out[canon]["sk"] == "SIGNAL_DECODER#" + by_id[str(canon)]["new"]
    assert out[df_canon]["signalDecoderPayload"] == "df-retired-bytes"        # decoder_from swap
    assert out[df_canon]["fullyQualifiedName"] == by_id[str(df_canon)]["new"]
    assert json.dumps(rows, sort_keys=True) == before                        # input untouched


def test_merge_capture_rows_drops_retired_rows_without_their_canonical_like_plan_decoder():
    """Review g3d2 S2/F3: retired rows without their canonical's row are dropped, one or several (an EV model's
    53/260 of 250), as vss_rename.plan_decoder does; a decoder_from source without its canonical is renumbered to
    it (canonical ID, canonical's new path, its own bytes; no KeyError); a decoder_from canonical without its source
    keeps its own row. Mutant: lone retired renumbered -> caught."""
    from _lib.vss_paths import load_renames_by_id, merge_capture_rows

    by_id = load_renames_by_id()
    ret, canon = _plain_retired_pair()
    df_ret, df_canon = _decoder_from_pair()
    assert merge_capture_rows([_row(ret, by_id[str(ret)]["old"], "r")]) == []
    assert merge_capture_rows([_row(str(ret), by_id[str(ret)]["old"], "r")]) == []
    retired = {int(k): int(v["retired_to"]) for k, v in by_id.items() if "retired_to" in v}
    pair = sorted(r for r, c in retired.items() if c == 250)
    assert pair == [53, 260]                                        # the EV models' captured pair
    assert merge_capture_rows([_row(r, by_id[str(r)]["old"], str(r)) for r in pair]) == []
    out = merge_capture_rows([_row(df_ret, by_id[str(df_ret)]["old"], "df")])
    assert [(r["signalId"], r["fullyQualifiedName"], r["signalDecoderPayload"]) for r in out] == [
        (df_canon, by_id[str(df_canon)]["new"], "df")]
    assert out[0]["sk"] == "SIGNAL_DECODER#" + by_id[str(df_canon)]["new"]
    out = merge_capture_rows([_row(df_canon, by_id[str(df_canon)]["old"], "own")])
    assert [(r["signalId"], r["signalDecoderPayload"]) for r in out] == [(df_canon, "own")]


def test_merge_capture_rows_vs_plan_decoder_on_one_partition():
    """The helper and vss_rename.plan_decoder give the same (signalId, sk, payload) for a partition holding a
    retired+canonical pair, a lone retired row and a decoder_from pair."""
    import vss_rename
    from _lib.vss_paths import load_renames_by_id, merge_capture_rows

    by_id = load_renames_by_id()
    ret, canon = _plain_retired_pair()
    df_ret, df_canon = _decoder_from_pair()
    retired = {int(k): int(v["retired_to"]) for k, v in by_id.items() if "retired_to" in v}
    lone = next(r for r, c in sorted(retired.items()) if c not in (canon, df_canon) and
                sum(1 for x in retired.values() if x == c) == 1 and str(c) in by_id)
    rows = [_row(ret, by_id[str(ret)]["old"], "r"), _row(canon, by_id[str(canon)]["old"], "c"),
            _row(lone, by_id[str(lone)]["old"], "lone"),
            _row(df_ret, by_id[str(df_ret)]["old"], "dfr"), _row(df_canon, by_id[str(df_canon)]["old"], "dfc")]
    helper = sorted((r["signalId"], r["sk"], r["signalDecoderPayload"]) for r in merge_capture_rows(rows))
    raw = [{"pk": {"S": "DECODER#m#1"}, "sk": {"S": r["sk"]}, "signalId": {"N": str(r["signalId"])},
            "fullyQualifiedName": {"S": r["fullyQualifiedName"]}, "signalDecoderPayload": {"S": r["signalDecoderPayload"]}}
           for r in rows]
    plan = vss_rename.plan_decoder(raw, {"m"}, by_id, vss_rename._load_decoder_from(), lambda pk: "m")
    assert not plan["refusals"]
    gone = {d["sk"] for d in plan["deleted"]}
    final = {r["sk"]["S"]: r for r in raw if r["sk"]["S"] not in gone}
    final.update({w["sk"]: w["wire"] for w in plan["written"]})
    planned = sorted((int(r["signalId"]["N"]), sk, r["signalDecoderPayload"]["S"]) for sk, r in final.items())
    assert helper == planned


def test_merge_catalog_rows_maps_retired_ids_keeping_the_type():
    """Mutant: retired IDs left unmapped → caught."""
    from _lib.vss_paths import load_renames_by_id, merge_catalog_rows

    by_id = load_renames_by_id()
    ret, canon = _plain_retired_pair()
    old = by_id[str(ret)]["old"]
    rows = [{"signal_id": ret, "vss_path": old, "signal_group": "g1"},
            {"signal_id": str(ret), "vss_path": old, "signal_group": "g2"},
            {"signal_id": canon, "vss_path": by_id[str(canon)]["old"], "signal_group": "g3"},
            {"signal_group": "no_id"}]
    out = merge_catalog_rows(rows)
    assert [r.get("signal_id") for r in out] == [canon, str(canon), canon, None]
    assert all(r["vss_path"] == by_id[str(ret)]["new"] for r in out[:2])
    assert out[2]["vss_path"] == by_id[str(canon)]["new"]
    assert [r["signal_group"] for r in out] == ["g1", "g2", "g3", "no_id"]   # rows kept
    assert rows[0]["signal_id"] == ret and rows[0]["vss_path"] == old        # input untouched
