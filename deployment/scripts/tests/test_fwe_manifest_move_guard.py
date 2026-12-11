# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""
Red-phase tests for fwe_manifest_move_guard.evaluate() (2c T1.4b-2).

All tests use pure in-process fixtures — no AWS calls, no boto3.
Fixtures use exact shapes from fwe_live_reader_signals.json
({"readers": [{reader, repo, signals, citations, exemptPowertrains}]}) and
fwe_manifest_readers.json ({"field", "readers": [{repo, path, line, match,
handling, comparesToLiteral}], "ignored": [...]}).
grep_hits are (repo, path, line) tuples.
"""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
from unittest.mock import patch

import pytest

_SCRIPTS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from fwe_manifest_move_guard import GuardResult, evaluate, main

# ---------------------------------------------------------------------------
# Paths for real inventory files (MUST 1, MUST 4)
# ---------------------------------------------------------------------------

_CONFIG_DIR = pathlib.Path(__file__).parent.parent.parent / "config"
_LIVE_SIGNALS_PATH = _CONFIG_DIR / "fwe_live_reader_signals.json"
_MANIFEST_READERS_PATH = _CONFIG_DIR / "fwe_manifest_readers.json"


def _load_live_signals() -> dict:
    with open(_LIVE_SIGNALS_PATH, encoding="utf-8") as f:
        return json.load(f)


def _load_manifest_readers() -> dict:
    with open(_MANIFEST_READERS_PATH, encoding="utf-8") as f:
        return json.load(f)


# ---------------------------------------------------------------------------
# Minimal exact-shape fixtures (MUST 1)
# Shape: readers = {"readers": [{reader, repo, signals, citations, exemptPowertrains}]}
#        manifest_readers = {"field", "readers": [{repo, path, line, match,
#                            handling, comparesToLiteral}], "ignored": [...]}
#        grep_hits = list of (repo, path, line) tuples
# ---------------------------------------------------------------------------

READERS_NONE: dict = {  # S1: empty readers list now STOPs; alias passthrough for compatibility
    "readers": [
        {
            "reader": "some-reader",
            "repo": "cms",
            "signals": "passthrough",
            "citations": [{"path": "other/path.py", "line": 5, "match": "decoderManifest"}],
        }
    ]
}

READERS_WITH_SIGNAL: dict = {
    "readers": [
        {
            "reader": "fi-fleet-health",
            "repo": "cms",
            "signals": [42],
            "citations": [{"path": "some/path.py", "line": 10, "match": "decoderManifest"}],
        }
    ]
}

READERS_PASSTHROUGH: dict = {
    "readers": [
        {
            "reader": "some-reader",
            "repo": "cms",
            "signals": "passthrough",
            "citations": [{"path": "other/path.py", "line": 5, "match": "decoderManifest"}],
        }
    ]
}

READERS_STAR: dict = {
    "readers": [
        {
            "reader": "star-reader",
            "repo": "cms",
            "signals": "*",
            "citations": [{"path": "star/path.py", "line": 1, "match": "decoderManifest"}],
        }
    ]
}

MANIFEST_READERS_EMPTY: dict = {"field": "decoderManifest", "readers": [], "ignored": []}

MANIFEST_READERS_WITH_FI: dict = {
    "field": "decoderManifest",
    "readers": [
        {
            "repo": "cms",
            "path": "some/path.py",
            "line": 10,
            "match": "decoderManifest",
            "handling": "writes",
            "comparesToLiteral": False,
        }
    ],
    "ignored": [],
}


def _car(vin: str, current: set, observed: set, live_tier: bool = False, fuel_type: str | None = None) -> dict:
    return {"vin": vin, "liveTier": live_tier, "current": current, "observed": observed, "fuelType": fuel_type}


# ---------------------------------------------------------------------------
# FakeClients — per interfaces.md § Guard (MUST 1)
# Individual methods only; deliberately no .load() so N7-style impls fail fast.
# ---------------------------------------------------------------------------

class FakeClients:
    """Fake clients for main() tests: individual methods, no .load(), no AWS calls."""

    def __init__(
        self,
        cars: list | None = None,
        target_ids: set | None = None,
        powertrain_val: str = "HYBRID",
    ) -> None:
        self._cars = cars if cars is not None else []
        self._target_ids = target_ids if target_ids is not None else {1, 2, 3}
        self._powertrain_val = powertrain_val

    def active_model_refs(self) -> list:
        """Return active models including the common test model names."""
        return [
            ("meridian-azimuth-v1", None),
            ("meridian-windrose-v1", None),
            ("MERIDIAN-AZIMUTH", "meridian-azimuth-v1"),
            ("MERIDIAN-WINDROSE", "meridian-windrose-v1"),
        ]

    def moving_cars(self, model: str) -> list:
        return self._cars

    def current_signal_ids(self, vin: str) -> set:
        return set()

    def observed_signal_ids(self, vin: str, hours: int = 24) -> set:
        return set()

    def target_signal_ids(self, model: str, target: str) -> set:
        return self._target_ids

    def powertrain(self, model: str) -> str:
        return self._powertrain_val


# ---------------------------------------------------------------------------
# PASS cases
# ---------------------------------------------------------------------------

def test_pass_when_nothing_lost():
    """PASS when target contains everything the car currently decodes and observes."""
    car = _car("VIN001", current={1, 2, 3}, observed={1, 2})
    result = evaluate(
        model="meridian-azimuth-v1",
        powertrain="HYBRID",
        target_signal_ids={1, 2, 3, 4},
        cars=[car],
        readers=READERS_NONE,
        manifest_readers=MANIFEST_READERS_EMPTY,
        grep_hits=[],
    )
    assert result.verdict == "PASS"


def test_pass_zero_cars():
    """PASS when there are no cars moving."""
    result = evaluate(
        model="meridian-windrose-v1",
        powertrain="EV",
        target_signal_ids={1, 2},
        cars=[],
        readers=READERS_NONE,
        manifest_readers=MANIFEST_READERS_EMPTY,
        grep_hits=[],
    )
    assert result.verdict == "PASS"


# ---------------------------------------------------------------------------
# STOP: car loses a signal in a reader
# ---------------------------------------------------------------------------

def test_stop_when_moving_car_loses_reader_signal():
    """STOP when a car would lose signal 42 which a reader lists."""
    car = _car("VIN001", current={42, 1}, observed={42})
    result = evaluate(
        model="meridian-windrose-v1",
        powertrain="EV",
        target_signal_ids={1},     # 42 is lost
        cars=[car],
        readers=READERS_WITH_SIGNAL,
        manifest_readers=MANIFEST_READERS_WITH_FI,
        grep_hits=[],
    )
    assert result.verdict == "STOP"


def test_stop_when_loss_only_in_observed():
    """STOP when signal is only in observed (not current) but still a reader signal."""
    car = _car("VIN002", current={1}, observed={42, 1})
    result = evaluate(
        model="meridian-windrose-v1",
        powertrain="EV",
        target_signal_ids={1},
        cars=[car],
        readers=READERS_WITH_SIGNAL,
        manifest_readers=MANIFEST_READERS_WITH_FI,
        grep_hits=[],
    )
    assert result.verdict == "STOP"


# ---------------------------------------------------------------------------
# passthrough reader never STOPs
# ---------------------------------------------------------------------------

def test_passthrough_reader_never_stops():
    """A passthrough reader does not trigger STOP even when a signal is lost."""
    car = _car("VIN003", current={42}, observed={42})
    result = evaluate(
        model="meridian-windrose-v1",
        powertrain="EV",
        target_signal_ids=set(),   # 42 is lost
        cars=[car],
        readers=READERS_PASSTHROUGH,
        manifest_readers=MANIFEST_READERS_EMPTY,
        grep_hits=[],
    )
    assert result.verdict == "PASS"


# ---------------------------------------------------------------------------
# "*" reader STOPs on any loss
# ---------------------------------------------------------------------------

def test_star_reader_stops_on_any_loss():
    """A reader with signal '*' triggers STOP when any signal is lost."""
    car = _car("VIN004", current={99}, observed={99})
    result = evaluate(
        model="meridian-windrose-v1",
        powertrain="EV",
        target_signal_ids=set(),   # 99 is lost
        cars=[car],
        readers=READERS_STAR,
        manifest_readers=MANIFEST_READERS_EMPTY,
        grep_hits=[],
    )
    assert result.verdict == "STOP"


# ---------------------------------------------------------------------------
# exemptPowertrains suppresses STOP only for that powertrain
# ---------------------------------------------------------------------------

def test_exempt_powertrain_suppresses_stop():
    """exemptPowertrains entry for 'EV' suppresses STOP for an EV car (fuelType "ev"; per-car rule, decisions 17:09Z)."""
    readers_with_exempt: dict = {
        "readers": [
            {
                "reader": "fi-fleet-health",
                "repo": "cms",
                "signals": [42],
                "citations": [{"path": "p.py", "line": 1, "match": "x"}],
                "exemptPowertrains": {"42": ["EV"]},
            }
        ]
    }
    car = _car("VIN005", current={42}, observed={42}, fuel_type="ev")
    result = evaluate(
        model="meridian-windrose-v1",
        powertrain="EV",
        target_signal_ids=set(),
        cars=[car],
        readers=readers_with_exempt,
        manifest_readers=MANIFEST_READERS_EMPTY,
        grep_hits=[],
    )
    assert result.verdict == "PASS"


def test_exempt_powertrain_does_not_suppress_other_powertrain():
    """exemptPowertrains for EV does not suppress STOP for a car whose fuelType is not an EV one (here None)."""
    readers_with_exempt: dict = {
        "readers": [
            {
                "reader": "fi-fleet-health",
                "repo": "cms",
                "signals": [42],
                "citations": [{"path": "p.py", "line": 1, "match": "x"}],
                "exemptPowertrains": {"42": ["EV"]},
            }
        ]
    }
    car = _car("VIN006", current={42}, observed={42})
    result = evaluate(
        model="meridian-azimuth-v1",
        powertrain="HYBRID",
        target_signal_ids=set(),
        cars=[car],
        readers=readers_with_exempt,
        manifest_readers=MANIFEST_READERS_EMPTY,
        grep_hits=[],
    )
    assert result.verdict == "STOP"


# ---------------------------------------------------------------------------
# grep hit: covered by readers entry → PASS; covered by ignored → PASS
# ---------------------------------------------------------------------------

def test_pass_when_grep_hit_covered_by_readers():
    """PASS when a grep_hit (repo, path, line) matches a manifest_readers readers entry within ±3 lines."""
    manifest_readers: dict = {
        "field": "decoderManifest",
        "readers": [
            {
                "repo": "cms",
                "path": "modules/flink/FWTelemetryProcessor.java",
                "line": 220,
                "match": "decoderManifest",
                "handling": "writes",
                "comparesToLiteral": False,
            }
        ],
        "ignored": [],
    }
    result = evaluate(
        model="m",
        powertrain="HYBRID",
        target_signal_ids={1},
        cars=[],
        readers=READERS_NONE,
        manifest_readers=manifest_readers,
        grep_hits=[("cms", "modules/flink/FWTelemetryProcessor.java", 220)],
    )
    assert result.verdict == "PASS"


def test_pass_when_grep_hit_covered_by_ignored():
    """PASS when a grep_hit matches a manifest_readers ignored entry within ±3 lines."""
    manifest_readers: dict = {
        "field": "decoderManifest",
        "readers": [],
        "ignored": [
            {
                "repo": "cms",
                "path": "some/ignored/file.py",
                "line": 50,
                "match": "decoderManifest",
                "reason": "not telemetry",
            }
        ],
    }
    result = evaluate(
        model="m",
        powertrain="HYBRID",
        target_signal_ids={1},
        cars=[],
        readers=READERS_NONE,
        manifest_readers=manifest_readers,
        grep_hits=[("cms", "some/ignored/file.py", 50)],
    )
    assert result.verdict == "PASS"


# ---------------------------------------------------------------------------
# grep hit: 4 lines away → STOP; different path → STOP
# ---------------------------------------------------------------------------

def test_stop_when_grep_hit_4_lines_away():
    """STOP when a grep_hit is exactly 4 lines away from the nearest inventory entry (outside ±3)."""
    manifest_readers: dict = {
        "field": "decoderManifest",
        "readers": [
            {
                "repo": "cms",
                "path": "some/path.py",
                "line": 10,
                "match": "decoderManifest",
                "handling": "writes",
                "comparesToLiteral": False,
            }
        ],
        "ignored": [],
    }
    result = evaluate(
        model="m",
        powertrain="HYBRID",
        target_signal_ids={1},
        cars=[],
        readers=READERS_NONE,
        manifest_readers=manifest_readers,
        grep_hits=[("cms", "some/path.py", 14)],  # abs(14 - 10) = 4 > 3 → STOP
    )
    assert result.verdict == "STOP"


# ---------------------------------------------------------------------------
# grep hit missing from both readers and ignored → STOP
# ---------------------------------------------------------------------------

def test_stop_on_grep_hit_missing_from_inventory():
    """STOP when a grep hit names a reader not in manifest_readers readers or ignored."""
    result = evaluate(
        model="meridian-azimuth-v1",
        powertrain="HYBRID",
        target_signal_ids={1, 2, 3},
        cars=[],
        readers=READERS_NONE,
        manifest_readers=MANIFEST_READERS_EMPTY,
        grep_hits=[("cms", "some/unknown/consumer.py", 15)],
    )
    assert result.verdict == "STOP"


# ---------------------------------------------------------------------------
# comparesToLiteral → STOP
# ---------------------------------------------------------------------------

def test_stop_on_compares_to_literal():
    """STOP when any manifest_readers entry has comparesToLiteral: true."""
    manifest_readers_with_literal: dict = {
        "field": "decoderManifest",
        "readers": [
            {
                "repo": "cms",
                "path": "x.py",
                "line": 1,
                "match": "decoderManifest",
                "handling": "reads",
                "comparesToLiteral": True,
            }
        ],
        "ignored": [],
    }
    result = evaluate(
        model="meridian-azimuth-v1",
        powertrain="HYBRID",
        target_signal_ids={1},
        cars=[],
        readers=READERS_NONE,
        manifest_readers=manifest_readers_with_literal,
        grep_hits=[],
    )
    assert result.verdict == "STOP"


# ---------------------------------------------------------------------------
# lost/gained per VIN exact (MUST 3: gained = target − current)
# ---------------------------------------------------------------------------

def test_lost_gained_per_vin():
    """lost and gained dicts map each VIN to exactly the right signal IDs.
    target {2,3,20}, current_A {1,2,3}: VINA loses 1, gains 20.
    target {2,3,20}, current_B {10}:    VINB loses 10, gains {2,3,20}.
    """
    car_a = _car("VINA", current={1, 2, 3}, observed={1, 2})
    car_b = _car("VINB", current={10}, observed={10})
    result = evaluate(
        model="meridian-azimuth-v1",
        powertrain="HYBRID",
        target_signal_ids={2, 3, 20},
        cars=[car_a, car_b],
        readers=READERS_NONE,
        manifest_readers=MANIFEST_READERS_EMPTY,
        grep_hits=[],
    )
    assert result.lost.get("VINA") == [1]
    assert result.lost.get("VINB") == [10]
    assert result.gained.get("VINA") == [20]
    assert result.gained.get("VINB") == [2, 3, 20]  # target − current = {2,3,20} − {10}


# ---------------------------------------------------------------------------
# live-tier car named in report_md
# ---------------------------------------------------------------------------

def test_live_tier_car_in_report_md():
    """A car with liveTier=True is mentioned in report_md."""
    car = _car("VINLIVE", current={1}, observed={1}, live_tier=True)
    result = evaluate(
        model="meridian-azimuth-v1",
        powertrain="HYBRID",
        target_signal_ids={1},
        cars=[car],
        readers=READERS_NONE,
        manifest_readers=MANIFEST_READERS_EMPTY,
        grep_hits=[],
    )
    assert "VINLIVE" in result.report_md


# ---------------------------------------------------------------------------
# main exits 2 on STOP
# ---------------------------------------------------------------------------

def test_main_exits_2_on_stop(tmp_path: pathlib.Path) -> None:
    """main() returns 2 when evaluate() returns a STOP verdict."""
    stop_result = GuardResult("STOP", ["lost signal"], {}, {}, "## STOP")
    with patch("fwe_manifest_move_guard.evaluate", return_value=stop_result):
        rc = main(
            ["--model", "meridian-azimuth-v1", "--target-local",
             "--stage", "staging", "--region", "us-west-2",
             "--out-dir", str(tmp_path)],
            clients=FakeClients(),
        )
    assert rc == 2


# ---------------------------------------------------------------------------
# MUST 4 — checked-in inventories: exemptions and non-exempt signals
# ---------------------------------------------------------------------------

def test_ev_loses_252_pass():
    """EV car (registry fuelType "electric") losing 252 (turbo_underboost, requires_engine) is PASS: the exemption is
    per car by fuelType (interfaces.md, decisions 17:09Z). Fixed by the architect after T3.1-1's coder found it
    contradicting test_per_car_fuel_type_none_loses_252_stop (same inputs with fuelType None, opposite verdict)."""
    readers = _load_live_signals()
    manifest_readers = _load_manifest_readers()
    car = _car("VIN_EV", current={252}, observed={252}, fuel_type="electric")
    result = evaluate(
        model="meridian-ev-v1",
        powertrain="EV",
        target_signal_ids=set(),
        cars=[car],
        readers=readers,
        manifest_readers=manifest_readers,
        grep_hits=[],
    )
    assert result.verdict == "PASS"


def test_hybrid_loses_252_stop():
    """HYBRID model: losing signal 252 (turbo_underboost) is STOP — not exempt for HYBRID."""
    readers = _load_live_signals()
    manifest_readers = _load_manifest_readers()
    car = _car("VIN_HYB", current={252}, observed={252})
    result = evaluate(
        model="meridian-hybrid-v1",
        powertrain="HYBRID",
        target_signal_ids=set(),
        cars=[car],
        readers=readers,
        manifest_readers=manifest_readers,
        grep_hits=[],
    )
    assert result.verdict == "STOP"


def test_ev_loses_248_stop():
    """EV model: losing signal 248 (catalyst_temp) is STOP — 248 has no EV exemption (decisions 16:45Z)."""
    readers = _load_live_signals()
    manifest_readers = _load_manifest_readers()
    car = _car("VIN_EV2", current={248}, observed={248})
    result = evaluate(
        model="meridian-ev-v1",
        powertrain="EV",
        target_signal_ids=set(),
        cars=[car],
        readers=readers,
        manifest_readers=manifest_readers,
        grep_hits=[],
    )
    assert result.verdict == "STOP"


def test_loses_66_stop():
    """Any model: losing signal 66 (speed) is STOP — no exemption exists for speed."""
    readers = _load_live_signals()
    manifest_readers = _load_manifest_readers()
    car = _car("VIN_SPD", current={66}, observed={66})
    result = evaluate(
        model="meridian-azimuth-v1",
        powertrain="HYBRID",
        target_signal_ids=set(),
        cars=[car],
        readers=readers,
        manifest_readers=manifest_readers,
        grep_hits=[],
    )
    assert result.verdict == "STOP"


# ---------------------------------------------------------------------------
# MUST 1 (cycle-2 review): hit-matching rule — repo AND path must both match
# ---------------------------------------------------------------------------

def test_stop_when_grep_hit_different_path_same_line():
    """STOP when a hit is at the exact same line as the inventory entry but a different path."""
    manifest_readers: dict = {
        "field": "decoderManifest",
        "readers": [
            {
                "repo": "cms",
                "path": "some/path.py",
                "line": 10,
                "match": "decoderManifest",
                "handling": "writes",
                "comparesToLiteral": False,
            }
        ],
        "ignored": [],
    }
    # Same repo, same line, but different path → NOT covered → STOP
    result = evaluate(
        model="m",
        powertrain="HYBRID",
        target_signal_ids={1},
        cars=[],
        readers=READERS_NONE,
        manifest_readers=manifest_readers,
        grep_hits=[("cms", "other/path.py", 10)],
    )
    assert result.verdict == "STOP"


def test_stop_when_grep_hit_same_path_another_repo():
    """STOP when a hit is at the same path and line as the inventory entry but a different repo."""
    manifest_readers: dict = {
        "field": "decoderManifest",
        "readers": [
            {
                "repo": "cms",
                "path": "some/path.py",
                "line": 10,
                "match": "decoderManifest",
                "handling": "writes",
                "comparesToLiteral": False,
            }
        ],
        "ignored": [],
    }
    # Different repo, same path and line → NOT covered → STOP
    result = evaluate(
        model="m",
        powertrain="HYBRID",
        target_signal_ids={1},
        cars=[],
        readers=READERS_NONE,
        manifest_readers=manifest_readers,
        grep_hits=[("avx", "some/path.py", 10)],
    )
    assert result.verdict == "STOP"


def test_pass_when_grep_hit_3_lines_away():
    """PASS when a hit is exactly 3 lines away from the inventory entry (boundary is inclusive)."""
    manifest_readers: dict = {
        "field": "decoderManifest",
        "readers": [
            {
                "repo": "cms",
                "path": "some/path.py",
                "line": 10,
                "match": "decoderManifest",
                "handling": "writes",
                "comparesToLiteral": False,
            }
        ],
        "ignored": [],
    }
    # abs(10 - 13) = 3 ≤ 3 → within tolerance → PASS
    result = evaluate(
        model="m",
        powertrain="HYBRID",
        target_signal_ids={1},
        cars=[],
        readers=READERS_NONE,
        manifest_readers=manifest_readers,
        grep_hits=[("cms", "some/path.py", 13)],
    )
    assert result.verdict == "PASS"


def test_main_grep_runner_exit_128_returns_2(tmp_path: pathlib.Path) -> None:
    """main() returns 2 when an injected grep runner returns exit code 128 (not a git repo).

    interfaces.md:102: a grep exiting other than 0/1 is a STOP.
    """
    def _bad_grep(*args, **kwargs):
        return subprocess.CompletedProcess(
            args=[], returncode=128, stdout="", stderr="not a git repository"
        )

    rc = main(
        ["--model", "meridian-azimuth-v1", "--target-local",
         "--stage", "staging", "--region", "us-west-2",
         "--out-dir", str(tmp_path)],
        grep_runner=_bad_grep,
        clients=FakeClients(),
    )
    assert rc == 2


# ---------------------------------------------------------------------------
# MUST 2 — main() cases; every test passes FakeClients + --target-local
# ---------------------------------------------------------------------------

def _always_exit_1(*args: object, **kwargs: object) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="")


def test_main_all_repos_exit_1_rc_0(tmp_path: pathlib.Path) -> None:
    """main() returns 0 when all repo grep runners exit 1 (no hits) and no signal is lost.

    Catches N7 (fail-open mutant): N7 reads exit-1 as no hits but then calls
    clients.load() which does not exist on FakeClients → returns 2, not 0.
    Also catches a 'main always returns 2' mutant.
    """
    rc = main(
        ["--model", "meridian-azimuth-v1", "--target-local", "--out-dir", str(tmp_path)],
        grep_runner=_always_exit_1,
        clients=FakeClients(),
    )
    assert rc == 0
    # A PASS also leaves a record (spec D8: every move's guard report goes to live-check/). Architect, after T3.1-1's
    # coder reported "report written only on STOP" as unpinned.
    reports = sorted(tmp_path.glob("guard-meridian-azimuth-v1-*.md"))
    assert len(reports) == 1, f"one PASS report expected, got {reports}"
    assert "PASS" in reports[0].read_text()


def test_main_one_repo_exit_128_rc2_report_names_repo(tmp_path: pathlib.Path) -> None:
    """main() returns 2 when one repo's grep exits 128; written report names repo and '128'.

    interfaces.md: any exit other than 0/1, or stderr on 0/1, is a STOP naming the repo
    and exit code.  Catches N7: N7 reads 128 as 'no hits' (mutant) so it never writes the
    STOP report — the report-content assert fails N7 even though rc==2 from clients.load().
    """
    def _runner(*args: object, **kwargs: object) -> subprocess.CompletedProcess:
        repo = args[0] if args and isinstance(args[0], str) else None
        rc = 128 if repo == "adp" else 1
        stderr = "fatal: not a git repository" if rc == 128 else ""
        return subprocess.CompletedProcess(args=[], returncode=rc, stdout="", stderr=stderr)

    rc = main(
        ["--model", "meridian-azimuth-v1", "--target-local", "--out-dir", str(tmp_path)],
        grep_runner=_runner,
        clients=FakeClients(),
    )
    assert rc == 2
    reports = list(tmp_path.glob("guard-*.md"))
    assert reports, "no report file written to out-dir"
    text = reports[0].read_text()
    assert "adp" in text
    assert "128" in text


def test_main_runner_exit_0_uninventoried_hit_rc2(tmp_path: pathlib.Path) -> None:
    """main() returns 2 when a grep runner exits 0 with a hit absent from the inventory."""
    def _runner(*args: object, **kwargs: object) -> subprocess.CompletedProcess:
        repo = args[0] if args and isinstance(args[0], str) else None
        if repo == "cms":
            return subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout="modules/fwe/UnknownConsumer.py:42:decoderManifest",
                stderr="",
            )
        return subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="")

    rc = main(
        ["--model", "meridian-azimuth-v1", "--target-local", "--out-dir", str(tmp_path)],
        grep_runner=_runner,
        clients=FakeClients(),
    )
    assert rc == 2


def test_main_runner_exit_1_stderr_rc2(tmp_path: pathlib.Path) -> None:
    """main() returns 2 when a grep runner exits 1 with stderr text.

    interfaces.md: stderr on exit 0/1 is a STOP.
    """
    def _runner(*args: object, **kwargs: object) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess(
            args=[], returncode=1, stdout="", stderr="grep: warning: recursive directory"
        )

    rc = main(
        ["--model", "meridian-azimuth-v1", "--target-local", "--out-dir", str(tmp_path)],
        grep_runner=_runner,
        clients=FakeClients(),
    )
    assert rc == 2


def test_main_car_loses_inventoried_signal_rc2(tmp_path: pathlib.Path) -> None:
    """main() returns 2 when a moving car loses signal 66 (speed, an inventoried signal)."""

    class _ClientsWithLoss(FakeClients):
        def moving_cars(self, model: str) -> list:
            return [{"vin": "LOSS_VIN", "liveTier": False, "fuelType": "gasoline"}]

        def current_signal_ids(self, vin: str) -> set:
            return {66, 1, 2}

        def observed_signal_ids(self, vin: str, hours: int = 24) -> set:
            return {66}

        def target_signal_ids(self, model: str, target: str) -> set:
            return {1, 2}  # 66 not in target → lost

    rc = main(
        ["--model", "meridian-azimuth-v1", "--target-local", "--out-dir", str(tmp_path)],
        grep_runner=_always_exit_1,
        clients=_ClientsWithLoss(),
    )
    assert rc == 2


# ---------------------------------------------------------------------------
# MUST 3 — per-car fuelType exemption via evaluate()
# interfaces.md: "EV" applies to a car iff its fuelType, trimmed and lower-cased,
# is in {"electric", "ev", "bev"}.  Rule is per car, not per model powertrain.
# ---------------------------------------------------------------------------

def test_per_car_ev_electric_loses_252_pass() -> None:
    """EV model, car fuelType 'electric' losing 252 → PASS (per-car EV exemption applies)."""
    readers = _load_live_signals()
    manifest_readers = _load_manifest_readers()
    car = _car("VIN_EV_ELEC", current={252}, observed={252}, fuel_type="electric")
    result = evaluate(
        model="meridian-ev-v1",
        powertrain="EV",
        target_signal_ids=set(),
        cars=[car],
        readers=readers,
        manifest_readers=manifest_readers,
        grep_hits=[],
    )
    assert result.verdict == "PASS"


def test_per_car_ev_bev_loses_252_pass() -> None:
    """EV model, car fuelType ' BEV ' (with whitespace) losing 252 → PASS (trimmed to 'bev')."""
    readers = _load_live_signals()
    manifest_readers = _load_manifest_readers()
    car = _car("VIN_EV_BEV", current={252}, observed={252}, fuel_type=" BEV ")
    result = evaluate(
        model="meridian-ev-v1",
        powertrain="EV",
        target_signal_ids=set(),
        cars=[car],
        readers=readers,
        manifest_readers=manifest_readers,
        grep_hits=[],
    )
    assert result.verdict == "PASS"


def test_per_car_ev_gasoline_loses_252_stop() -> None:
    """EV model, car fuelType 'gasoline' losing 252 → STOP (gasoline car gets no EV exemption)."""
    readers = _load_live_signals()
    manifest_readers = _load_manifest_readers()
    car = _car("VIN_GAS", current={252}, observed={252}, fuel_type="gasoline")
    result = evaluate(
        model="meridian-ev-v1",
        powertrain="EV",
        target_signal_ids=set(),
        cars=[car],
        readers=readers,
        manifest_readers=manifest_readers,
        grep_hits=[],
    )
    assert result.verdict == "STOP"


def test_per_car_fuel_type_none_loses_252_stop() -> None:
    """EV model, car fuelType None losing 252 → STOP (None is not electric)."""
    readers = _load_live_signals()
    manifest_readers = _load_manifest_readers()
    car = _car("VIN_NONE_FUEL", current={252}, observed={252}, fuel_type=None)
    result = evaluate(
        model="meridian-ev-v1",
        powertrain="EV",
        target_signal_ids=set(),
        cars=[car],
        readers=readers,
        manifest_readers=manifest_readers,
        grep_hits=[],
    )
    assert result.verdict == "STOP"


def test_per_car_hybrid_model_electric_car_loses_252_pass() -> None:
    """HYBRID model, car fuelType 'electric' losing 252 → PASS.

    The 252 exemption is per car (reader checks fuelType), not per model powertrain.
    An electric-fuelType car on a HYBRID model still gets the EV exemption for signal 252.
    """
    readers = _load_live_signals()
    manifest_readers = _load_manifest_readers()
    car = _car("VIN_HYBRID_EV", current={252}, observed={252}, fuel_type="electric")
    result = evaluate(
        model="meridian-hybrid-v1",
        powertrain="HYBRID",
        target_signal_ids=set(),
        cars=[car],
        readers=readers,
        manifest_readers=manifest_readers,
        grep_hits=[],
    )
    assert result.verdict == "PASS"


def test_main_report_write_failure_is_a_stop(tmp_path: pathlib.Path) -> None:
    """No record, no move: an unwritable --out-dir makes main return 2 even when the guard would PASS (architect)."""
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x")
    rc = main(
        ["--model", "meridian-azimuth-v1", "--target-local", "--out-dir", str(blocker / "sub")],
        grep_runner=_always_exit_1,
        clients=FakeClients(),
    )
    assert rc == 2


def test_script_entry_point_runs_main() -> None:
    """`python3 fwe_manifest_move_guard.py` must reach main(): without the __main__ block the CLI exits 0 and writes no
    report, which an operator would read as PASS (architect, found on the first live run)."""
    script = pathlib.Path(__file__).resolve().parent.parent / "fwe_manifest_move_guard.py"
    res = subprocess.run([sys.executable, str(script)], capture_output=True, text=True)
    assert res.returncode == 2, (res.returncode, res.stderr[-300:])  # argparse: --model is required
    assert "--model" in res.stderr


def test_empty_current_set_is_a_stop() -> None:
    """A moving car whose current decoded set is empty (unreadable manifest) STOPs, even with nothing observed lost."""
    car = _car("VIN_EMPTY", current=set(), observed=set(), fuel_type="electric")
    result = evaluate(model="MERIDIAN-AZIMUTH", powertrain="HYBRID", target_signal_ids={66}, cars=[car],
                      readers=_load_live_signals(), manifest_readers=_load_manifest_readers(), grep_hits=[])
    assert result.verdict == "STOP"
    assert any("VIN_EMPTY" in r for r in result.reasons)


# ---------------------------------------------------------------------------
# T3.2a — run_guard_for_move tests
# ---------------------------------------------------------------------------

import types as _types

from fwe_manifest_move_guard import run_guard_for_move

_BASELINE = "cms-fleet-v3"


class _FakeGuardClients:
    """Fake clients for run_guard_for_move; extends FakeClients interface."""

    def __init__(
        self,
        active_refs: list | None = None,         # [(model_name, ref_or_none)]
        published: set | None = None,            # refs that have published pointers
        cars_by_model: dict | None = None,       # model → list[{vin, liveTier, fuelType}]
        current_by_vin: dict | None = None,      # vin → set[int]
        target_by_model: dict | None = None,     # model → set[int]
        powertrain_val: str = "HYBRID",
        fallback_cars_val: list | None = None,   # list[{vin, liveTier, fuelType}] for fallback_cars()
        raise_guard_read_error: bool = False,    # if True, fallback_cars() raises GuardReadError
    ):
        self._active_refs = active_refs or []
        self._published = published or set()
        self._cars_by_model = cars_by_model or {}
        self._current_by_vin = current_by_vin or {}
        self._target_by_model = target_by_model or {}
        self._powertrain_val = powertrain_val
        self._fallback_cars_val = fallback_cars_val or []
        self._raise_guard_read_error = raise_guard_read_error

    def active_model_refs(self) -> list:
        return self._active_refs

    def has_published_pointer(self, ref: str) -> bool:
        return ref in self._published

    def moving_cars(self, model: str) -> list:
        return self._cars_by_model.get(model, [])

    def fallback_cars(self) -> list:
        if self._raise_guard_read_error:
            from fwe_manifest_move_guard_clients import GuardReadError  # type: ignore
            raise GuardReadError("RUNNING task with no VEHICLE_NAME override")
        return self._fallback_cars_val

    def current_signal_ids(self, vin: str) -> set:
        return self._current_by_vin.get(vin, set())

    def observed_signal_ids(self, vin: str, hours: int = 24) -> set:
        return set()

    def target_signal_ids(self, model: str, target_sync_id: str) -> set:
        return self._target_by_model.get(model, set())

    def powertrain(self, model: str) -> str:
        return self._powertrain_val


def _make_args(tmp_path: pathlib.Path) -> object:
    return _types.SimpleNamespace(
        out_dir=str(tmp_path),
        stage="staging",
        region="us-west-2",
        target=None,
        target_local=True,
    )


# MUST 1 — baseline move evaluates unpublished (AZIMUTH) + baseline model; skips published (WINDROSE)
# Mutant: unpublished models not included → AZIMUTH car's STOP missed → result is PASS

def test_run_guard_baseline_evaluates_unpublished_not_published(tmp_path: pathlib.Path) -> None:
    """Baseline move: AZIMUTH (unpublished pointer) and CMS-FLEET-MODEL (ref==baseline) evaluated; WINDROSE (published) skipped.

    Mutant catch: if unpublished models are not included in the move set, AZIMUTH's car (which loses
    signal 66) is never evaluated → combined result would be PASS. Correct code returns STOP.
    """
    clients = _FakeGuardClients(
        active_refs=[
            ("MERIDIAN-AZIMUTH", "meridian-azimuth-v1"),    # unpublished → fallback to baseline
            ("MERIDIAN-WINDROSE", "meridian-windrose-v1"),  # published → NOT moving with baseline
            ("CMS-FLEET-MODEL", _BASELINE),                 # ref == baseline → included
        ],
        published={"meridian-windrose-v1"},   # only WINDROSE has a pointer
        cars_by_model={
            "MERIDIAN-AZIMUTH": [{"vin": "VIN_AZ", "liveTier": False, "fuelType": None}],
            "CMS-FLEET-MODEL": [],
            # WINDROSE has no cars set; if wrongly evaluated it contributes nothing
        },
        current_by_vin={"VIN_AZ": {66}},     # car has speed signal
        target_by_model={
            "MERIDIAN-AZIMUTH": set(),        # target has nothing → VIN_AZ loses 66 → STOP
            "CMS-FLEET-MODEL": {66, 1, 2},
        },
    )
    result = run_guard_for_move(
        _BASELINE, "some-sync-id",
        args=_make_args(tmp_path),
        clients=clients,
        grep_runner=_always_exit_1,
    )
    assert result.verdict == "STOP", (
        "AZIMUTH (unpublished) must be evaluated; its car loses signal 66 → STOP"
    )
    assert any("MERIDIAN-AZIMUTH" in r for r in result.reasons), (
        "stop reason must name MERIDIAN-AZIMUTH"
    )
    assert all("MERIDIAN-WINDROSE" not in r for r in result.reasons), (
        "WINDROSE (published pointer) must not be evaluated"
    )
    # Mutant proof: without AZIMUTH in models_to_check, only CMS-FLEET-MODEL is evaluated
    # (no loss there) → result would be PASS, not STOP.


# MUST 2 — target_signal_ids called per model; second-model STOP not missed
# Mutant: return after first model's result → second model's STOP missed

def test_run_guard_all_models_evaluated_not_just_first(tmp_path: pathlib.Path) -> None:
    """Both models on the same base are evaluated; second model's STOP appears in combined result.

    Mutant catch: if only the first model's result is used, model 1 PASS → combined PASS, missing model 2 STOP.
    """
    clients = _FakeGuardClients(
        active_refs=[
            ("MODEL-ONE", "shared-base"),    # ref == base
            ("MODEL-TWO", "shared-base"),    # ref == base
        ],
        published={"shared-base"},
        cars_by_model={
            "MODEL-ONE": [],                   # no cars → trivially PASS
            "MODEL-TWO": [{"vin": "VIN_TWO", "liveTier": False, "fuelType": None}],
        },
        current_by_vin={"VIN_TWO": {66}},      # MODEL-TWO's car has speed signal
        target_by_model={
            "MODEL-ONE": {1, 2, 3},            # MODEL-ONE: nothing lost
            "MODEL-TWO": set(),                # MODEL-TWO: 66 lost → STOP
        },
    )
    result = run_guard_for_move(
        "shared-base", "sync-id",
        args=_make_args(tmp_path),
        clients=clients,
        grep_runner=_always_exit_1,
    )
    assert result.verdict == "STOP", "MODEL-TWO's car loses 66; combined result must be STOP"
    assert any("MODEL-TWO" in r for r in result.reasons), (
        "MODEL-TWO must be named in stop reasons"
    )
    # Mutant proof: returning after MODEL-ONE's result (PASS) would give combined PASS.


# MUST 3 — non-baseline with no model mapping → STOP
# Mutant: returns PASS

def test_run_guard_non_baseline_no_model_mapping_is_stop(tmp_path: pathlib.Path) -> None:
    """Non-baseline base with no ACTIVE model having decoderManifestRef == base → STOP.

    Mutant catch: returning PASS (no models → no problem) fails this assertion.
    """
    clients = _FakeGuardClients(
        active_refs=[
            ("MODEL-X", "some-other-base"),    # different base, not the one being moved
        ],
        published={"some-other-base"},
    )
    result = run_guard_for_move(
        "meridian-azimuth-v1", "sync-id",    # non-baseline
        args=_make_args(tmp_path),
        clients=clients,
        grep_runner=_always_exit_1,
    )
    assert result.verdict == "STOP", (
        "no model maps to 'meridian-azimuth-v1'; must STOP (not PASS)"
    )
    assert any("no ACTIVE model" in r or "meridian-azimuth-v1" in r for r in result.reasons)


# MUST 4 — one report per model; combined report_md lists paths; write failure → STOP

def test_run_guard_writes_one_report_per_model_and_lists_paths(tmp_path: pathlib.Path) -> None:
    """One .md report is written per evaluated model; combined report_md contains each path."""
    clients = _FakeGuardClients(
        active_refs=[
            ("MODEL-A", "base-x"),
            ("MODEL-B", "base-x"),
        ],
        published={"base-x"},
        target_by_model={"MODEL-A": {1, 2}, "MODEL-B": {1, 2}},
    )
    result = run_guard_for_move(
        "base-x", "sync-id",
        args=_make_args(tmp_path),
        clients=clients,
        grep_runner=_always_exit_1,
    )
    assert result.verdict == "PASS"
    reports = sorted(tmp_path.glob("guard-MODEL-*.md"))
    assert len(reports) == 2, f"expected 2 per-model reports, got {reports}"
    for rp in reports:
        assert str(rp) in result.report_md, f"{rp} not listed in combined report_md"


def test_run_guard_report_write_failure_is_stop(tmp_path: pathlib.Path) -> None:
    """A report write failure (unwritable out_dir) makes run_guard_for_move return STOP."""
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x")
    blocked_args = _types.SimpleNamespace(
        out_dir=str(blocker / "sub"),
        stage="staging",
        region="us-west-2",
    )
    clients = _FakeGuardClients(
        active_refs=[("MODEL-A", "base-x")],
        published={"base-x"},
    )
    result = run_guard_for_move(
        "base-x", "sync-id",
        args=blocked_args,
        clients=clients,
        grep_runner=_always_exit_1,
    )
    assert result.verdict == "STOP", "report write failure must yield STOP"


# MUST 5 — no AWS call outside clients: FakeGuardClients has no boto3; completes without AWS errors

def test_run_guard_no_aws_outside_clients(tmp_path: pathlib.Path) -> None:
    """run_guard_for_move completes with FakeGuardClients (no boto3 Session) — proves no direct AWS calls."""
    clients = _FakeGuardClients(
        active_refs=[("MODEL-A", _BASELINE)],
        target_by_model={"MODEL-A": {1, 2}},
    )
    # If run_guard_for_move made any direct boto3/AWS call it would fail: no credentials, no Session.
    result = run_guard_for_move(
        _BASELINE, "sync-id",
        args=_make_args(tmp_path),
        clients=clients,
        grep_runner=_always_exit_1,
    )
    # PASS or STOP is acceptable; the point is no exception from AWS SDK
    assert result.verdict in ("PASS", "STOP")


# ---------------------------------------------------------------------------
# C3 — run_guard_for_move mutant tests (catch mut3 and mut4)
# ---------------------------------------------------------------------------

def test_run_guard_uncovered_grep_hit_is_stop(tmp_path: pathlib.Path) -> None:
    """run_guard_for_move returns STOP when a grep hit is not covered by the inventory.

    Exercises the evaluate() path through run_guard_for_move; ensures the
    uncovered-hit check is NOT skipped.
    """
    def _runner_with_hit(*args: object, **kwargs: object) -> subprocess.CompletedProcess:
        repo = args[0] if args and isinstance(args[0], str) else None
        if repo == "cms":
            return subprocess.CompletedProcess(
                args=[], returncode=0,
                stdout="modules/fwe/UnknownConsumer.py:42:decoderManifest",
                stderr="",
            )
        return subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="")

    clients = _FakeGuardClients(
        active_refs=[("MODEL-A", "base-x")],
        published={"base-x"},
        target_by_model={"MODEL-A": {1, 2, 3}},
    )
    result = run_guard_for_move(
        "base-x", "sync-id",
        args=_make_args(tmp_path),
        clients=clients,
        grep_runner=_runner_with_hit,
    )
    assert result.verdict == "STOP", "uncovered grep hit in run_guard_for_move must be STOP"
    assert any("UnknownConsumer" in r or "not covered" in r for r in result.reasons), (
        "stop reason must name the uncovered hit"
    )


def test_run_guard_grep_exit_128_is_stop(tmp_path: pathlib.Path) -> None:
    """run_guard_for_move returns STOP when a grep runner exits 128.

    Catches mut4: mut4 sets all_reasons=[] instead of list(pre_stop_reasons),
    dropping the grep-exit-128 reason → result would be PASS.
    """
    def _bad_grep(*args: object, **kwargs: object) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess(
            args=[], returncode=128, stdout="", stderr="not a git repository"
        )

    clients = _FakeGuardClients(
        active_refs=[("MODEL-A", "base-x")],
        published={"base-x"},
        target_by_model={"MODEL-A": {1, 2, 3}},
    )
    result = run_guard_for_move(
        "base-x", "sync-id",
        args=_make_args(tmp_path),
        clients=clients,
        grep_runner=_bad_grep,
    )
    assert result.verdict == "STOP", (
        "grep exit 128 must STOP; mut4 drops pre_stop_reasons → PASS"
    )
    assert any("128" in r or "exit" in r.lower() for r in result.reasons), (
        "stop reason must reference the exit code or status"
    )


def test_run_guard_observed_only_loss_is_stop(tmp_path: pathlib.Path) -> None:
    """run_guard_for_move returns STOP when a car loses a reader signal present only in observed.

    Catches mut3: mut3 replaces clients.observed_signal_ids(vin) with set()
    inside run_guard_for_move, so the observed-only signal is never seen →
    no loss detected → PASS. Correct code detects the loss → STOP.
    """
    readers = _load_live_signals()   # real inventory: signal 66 (speed) is required
    # Override the guard's readers with one requiring signal 66
    _readers = {
        "readers": [
            {
                "reader": "fi-fleet-health",
                "repo": "cms",
                "signals": [66],
                "citations": [],
            }
        ]
    }

    class _ObsClients(_FakeGuardClients):
        def observed_signal_ids(self, vin: str, hours: int = 24) -> set:
            return {66}  # signal 66 is ONLY in observed, not current

        def current_signal_ids(self, vin: str) -> set:
            return {1, 2}  # 66 is NOT in current

    clients = _ObsClients(
        active_refs=[("MODEL-A", "base-x")],
        published={"base-x"},
        cars_by_model={"MODEL-A": [{"vin": "OBS_VIN", "liveTier": False, "fuelType": None}]},
        target_by_model={"MODEL-A": {1, 2}},  # 66 not in target → lost
    )

    from unittest.mock import patch as _patch
    with _patch("fwe_manifest_move_guard._load_guard_configs", return_value=(
        {"field": "decoderManifest", "readers": [], "ignored": []},
        _readers,
    )):
        result = run_guard_for_move(
            "base-x", "sync-id",
            args=_make_args(tmp_path),
            clients=clients,
            grep_runner=_always_exit_1,
        )

    assert result.verdict == "STOP", (
        "car loses observed-only signal 66 → STOP; mut3 sets observed=set() → PASS"
    )
    assert any("66" in r or "OBS_VIN" in r for r in result.reasons), (
        "stop reason must name the signal or VIN"
    )


# ---------------------------------------------------------------------------
# W1 — missing repo root (catch mut2)
# ---------------------------------------------------------------------------

def test_run_guard_missing_repo_root_is_stop(tmp_path: pathlib.Path, monkeypatch) -> None:
    """run_guard_for_move returns STOP when ADP_ROOT points at a non-existent directory.

    Catches both mut2 (missing root → continue, no STOP) and mut4 (pre_stop_reasons dropped).
    Reason must name the missing repo.
    """
    monkeypatch.setenv("ADP_ROOT", "/nonexistent-path-adp-root-xyz-9999")

    clients = _FakeGuardClients(
        active_refs=[("MODEL-A", "base-x")],
        published={"base-x"},
        target_by_model={"MODEL-A": {1, 2, 3}},
    )
    result = run_guard_for_move(
        "base-x", "sync-id",
        args=_make_args(tmp_path),
        clients=clients,
        grep_runner=_always_exit_1,
    )
    assert result.verdict == "STOP", (
        "missing ADP_ROOT must STOP; mut2 returns None → PASS, mut4 drops reason → PASS"
    )
    assert any("adp" in r.lower() for r in result.reasons), (
        "stop reason must name the missing repo 'adp'"
    )


def test_main_missing_repo_root_rc2(tmp_path: pathlib.Path, monkeypatch) -> None:
    """main() returns rc 2 when ADP_ROOT points at a non-existent directory.

    W1: a missing repo root → rc 2 in main, repo named in error output.
    Catches mut2: missing root → continue (no STOP) → rc 0.
    """
    monkeypatch.setenv("ADP_ROOT", "/nonexistent-adp-root-xyz-7777")

    rc = main(
        ["--model", "meridian-azimuth-v1", "--target-local", "--out-dir", str(tmp_path)],
        grep_runner=_always_exit_1,
        clients=FakeClients(),
    )
    assert rc == 2, "missing ADP_ROOT must yield rc 2 (mut2: would yield rc 0)"
    # Report should name the repo
    reports = list(tmp_path.glob("guard-*.md"))
    assert reports, "a report must still be written even when STOP is from missing root"
    text = reports[0].read_text()
    assert "adp" in text.lower(), "report must name the missing repo 'adp'"


# ---------------------------------------------------------------------------
# W2 — baseline move evaluates fallback_cars + GuardReadError + always write
# ---------------------------------------------------------------------------

def test_run_guard_baseline_fallback_car_loses_signal_stop(tmp_path: pathlib.Path) -> None:
    """Baseline move: a car with no ACTIVE model (from fallback_cars) losing a reader signal → STOP.

    W2: fallback_cars are evaluated as an extra group on a baseline move.
    Without this, a car falling back to baseline (no model) would never be checked.
    """
    _readers = {
        "readers": [
            {
                "reader": "fi-fleet-health",
                "repo": "cms",
                "signals": [66],
                "citations": [],
            }
        ]
    }

    class _FBClients(_FakeGuardClients):
        def fallback_cars(self):
            return [{"vin": "FB_VIN", "liveTier": False, "fuelType": None}]

        def current_signal_ids(self, vin: str) -> set:
            return {66} if vin == "FB_VIN" else set()

        def target_signal_ids(self, model: str, target: str) -> set:
            return set()  # target has nothing → 66 is lost

    clients = _FBClients(
        active_refs=[],
        target_by_model={},
    )
    from unittest.mock import patch as _patch
    with _patch("fwe_manifest_move_guard._load_guard_configs", return_value=(
        {"field": "decoderManifest", "readers": [], "ignored": []},
        _readers,
    )):
        result = run_guard_for_move(
            _BASELINE, "sync-id",
            args=_make_args(tmp_path),
            clients=clients,
            grep_runner=_always_exit_1,
        )
    assert result.verdict == "STOP", (
        "fallback car loses signal 66; baseline move must STOP"
    )
    assert any("FB_VIN" in r or "66" in r or "fallback" in r.lower() for r in result.reasons)


def test_run_guard_zero_models_baseline_still_writes_report(tmp_path: pathlib.Path) -> None:
    """Baseline move with zero models → a combined report file is always written.

    W2: 'always write a report, including for zero models'.
    """
    clients = _FakeGuardClients(active_refs=[], target_by_model={})
    result = run_guard_for_move(
        _BASELINE, "sync-id",
        args=_make_args(tmp_path),
        clients=clients,
        grep_runner=_always_exit_1,
    )
    # PASS or STOP is acceptable; the key assertion is that a file exists
    reports = list(tmp_path.glob("guard-*.md"))
    assert reports, f"a report must be written even for zero models; got none in {tmp_path}"


def test_run_guard_guard_read_error_is_stop(tmp_path: pathlib.Path) -> None:
    """GuardReadError from fallback_cars() → run_guard_for_move returns STOP with the message.

    W2: 'GuardReadError from any client call → STOP with its message'.
    """
    clients = _FakeGuardClients(
        active_refs=[],
        raise_guard_read_error=True,  # fallback_cars raises GuardReadError
    )
    result = run_guard_for_move(
        _BASELINE, "sync-id",
        args=_make_args(tmp_path),
        clients=clients,
        grep_runner=_always_exit_1,
    )
    assert result.verdict == "STOP", "GuardReadError must yield STOP"
    assert any("VEHICLE_NAME" in r or "RUNNING" in r or "GuardRead" in r or "task" in r.lower()
               for r in result.reasons), (
        "stop reason must reflect the GuardReadError message"
    )


# ---------------------------------------------------------------------------
# W3 — main() requires --target, unknown model, empty target set
# ---------------------------------------------------------------------------

def test_main_requires_target_or_target_local(tmp_path: pathlib.Path) -> None:
    """main() exits non-zero (argparse SystemExit) when neither --target nor --target-local is given.

    W3: the target group must be required=True.
    """
    import pytest as _pytest
    with _pytest.raises(SystemExit) as exc_info:
        main(
            ["--model", "meridian-azimuth-v1", "--out-dir", str(tmp_path)],
            clients=FakeClients(),
        )
    assert exc_info.value.code != 0, "--target/--target-local must be required; exit must be non-zero"


def test_main_unknown_model_rc2(tmp_path: pathlib.Path) -> None:
    """main() returns 2 when the model is not in active_model_refs or fwe_model_manifests.yaml.

    W3: an unknown model must STOP.
    """

    class _KnownClients(FakeClients):
        def active_model_refs(self):
            return [("KNOWN-MODEL", "some-ref")]  # does NOT include SUPER-UNKNOWN-XYZ

    rc = main(
        ["--model", "SUPER-UNKNOWN-XYZ", "--target-local", "--out-dir", str(tmp_path)],
        grep_runner=_always_exit_1,
        clients=_KnownClients(),
    )
    assert rc == 2, "unknown model must yield rc 2"


def test_main_empty_target_ids_rc2(tmp_path: pathlib.Path) -> None:
    """main() returns 2 when target_signal_ids returns an empty set.

    W3: an empty target set must STOP (no signals means the target manifest is unreadable).
    """

    class _EmptyTargetClients(FakeClients):
        def target_signal_ids(self, model: str, target: str) -> set:
            return set()

    rc = main(
        ["--model", "meridian-azimuth-v1", "--target-local", "--out-dir", str(tmp_path)],
        grep_runner=_always_exit_1,
        clients=_EmptyTargetClients(),
    )
    assert rc == 2, "empty target set must yield rc 2"


# ---------------------------------------------------------------------------
# W5 — test_ exclusion regex: start of filename only
# ---------------------------------------------------------------------------

def test_is_excluded_path_latest_month_sql_not_excluded() -> None:
    """agents/x/latest_month.sql is NOT excluded despite containing 'test' in 'latest'.

    W5: 'test_' must only match at the START of a filename component, not inside it.
    The old substring check excluded 'latest_month.sql' because 'latest_' contains 'test_'
    starting at index 2 (l-a-[t-e-s-t-_]).
    """
    from fwe_manifest_move_guard import is_excluded_path
    assert not is_excluded_path("agents/x/latest_month.sql"), (
        "agents/x/latest_month.sql must NOT be excluded; 'test_' is inside 'latest_', not at filename start"
    )


def test_is_excluded_path_test_a_py_excluded() -> None:
    """scripts/tests/test_a.py IS excluded because filename starts with test_.

    W5: test_ at the start of a filename component must be excluded.
    """
    from fwe_manifest_move_guard import is_excluded_path
    assert is_excluded_path("scripts/tests/test_a.py"), (
        "scripts/tests/test_a.py must be excluded; filename starts with test_"
    )


# ---------------------------------------------------------------------------
# Suggestion — inventory with no 'readers' list → STOP
# ---------------------------------------------------------------------------

def test_evaluate_no_readers_key_is_stop() -> None:
    """evaluate() returns STOP when the signals inventory has no 'readers' key.

    Suggestion: a malformed inventory (readers.get("readers", []) returns []) means
    PASS on any loss; instead STOP when the list is missing entirely.
    """
    result = evaluate(
        model="meridian-azimuth-v1",
        powertrain="HYBRID",
        target_signal_ids={1, 2},
        cars=[_car("VIN_X", current={1, 2}, observed={1})],
        readers={"something_else": []},  # no "readers" key
        manifest_readers=MANIFEST_READERS_EMPTY,
        grep_hits=[],
    )
    assert result.verdict == "STOP", "inventory without 'readers' key must STOP"
    assert any("readers" in r.lower() for r in result.reasons)


# ---------------------------------------------------------------------------
# Suggestion — report content: reader handling, per-car counts, capped
# ---------------------------------------------------------------------------

def test_evaluate_report_includes_reader_handling() -> None:
    """evaluate() report_md lists each reader's handling (signals list / passthrough / '*')."""
    readers_mixed = {
        "readers": [
            {"reader": "fi-fleet-health", "repo": "cms", "signals": [42], "citations": []},
            {"reader": "pass-reader", "repo": "cms", "signals": "passthrough", "citations": []},
            {"reader": "star-reader", "repo": "cms", "signals": "*", "citations": []},
        ]
    }
    result = evaluate(
        model="m", powertrain="HYBRID",
        target_signal_ids={1, 2, 3},
        cars=[],
        readers=readers_mixed,
        manifest_readers=MANIFEST_READERS_EMPTY,
        grep_hits=[],
    )
    assert "fi-fleet-health" in result.report_md
    assert "passthrough" in result.report_md
    assert "star-reader" in result.report_md


def test_evaluate_report_includes_per_car_counts() -> None:
    """evaluate() report_md shows per-car current_count and observed_count."""
    car = _car("VIN_CNT", current={1, 2, 3}, observed={1, 2})
    result = evaluate(
        model="m", powertrain="HYBRID",
        target_signal_ids={1, 2, 3},
        cars=[car],
        readers=READERS_NONE,
        manifest_readers=MANIFEST_READERS_EMPTY,
        grep_hits=[],
    )
    assert "current_count=3" in result.report_md
    assert "observed_count=2" in result.report_md


def test_evaluate_report_includes_capped_flag() -> None:
    """evaluate() report_md marks capped when the observed set has capped=True."""
    from fwe_manifest_move_guard_clients import _CappedSet  # type: ignore
    capped_obs = _CappedSet({66}, capped=True)
    car_capped = {
        "vin": "CAP_VIN", "liveTier": False,
        "current": {66}, "observed": capped_obs, "fuelType": None,
    }
    result = evaluate(
        model="m", powertrain="HYBRID",
        target_signal_ids={66},
        cars=[car_capped],
        readers=READERS_NONE,
        manifest_readers=MANIFEST_READERS_EMPTY,
        grep_hits=[],
    )
    assert "capped" in result.report_md.lower(), (
        "report must flag capped observed sets"
    )


# ---------------------------------------------------------------------------
# W-B — run_guard_for_move: GuardReadError from moving_cars → STOP (catches n4)
# ---------------------------------------------------------------------------

def test_run_guard_moving_cars_guard_read_error_is_stop(tmp_path: pathlib.Path) -> None:
    """GuardReadError from moving_cars() on a non-baseline move → STOP naming the message.

    W-B: code is correct today; this test must fail n4 (models-loop swallows GuardReadError).
    """
    from fwe_manifest_move_guard_clients import GuardReadError  # type: ignore

    class _ClientsRaisesOnMovingCars(_FakeGuardClients):
        def moving_cars(self, model: str) -> list:
            raise GuardReadError(f"RUNNING task {model!r} has no fwe-agent override")

    # active_refs: model points to "current-ptr" (== base), so it enters models_to_check
    clients = _ClientsRaisesOnMovingCars(
        active_refs=[("meridian-azimuth-v1", "current-ptr")],
        published={"current-ptr"},
    )
    from unittest.mock import patch as _patch
    with _patch("fwe_manifest_move_guard._load_guard_configs", return_value=(
        {"field": "decoderManifest", "readers": [], "ignored": []},
        READERS_PASSTHROUGH,
    )):
        result = run_guard_for_move(
            "current-ptr", "target-sync-id",
            args=_make_args(tmp_path),
            clients=clients,
            grep_runner=_always_exit_1,
        )
    assert result.verdict == "STOP", "GuardReadError from moving_cars must yield STOP"
    assert any("fwe-agent" in r or "RUNNING" in r or "meridian-azimuth-v1" in r
               for r in result.reasons), (
        "STOP reason must reflect the GuardReadError message"
    )


# ---------------------------------------------------------------------------
# W-C — run_guard_for_move: failed combined/fallback report write → STOP
# ---------------------------------------------------------------------------

def test_run_guard_fallback_report_write_failure_is_stop(tmp_path: pathlib.Path) -> None:
    """Fallback report write failure → run_guard_for_move returns STOP.

    W-C/P3: baseline move, fallback car present, out_dir blocked → STOP.
    Mutant to catch: today's `if report_path:` (silently skips None).
    """
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x")
    blocked_args = _types.SimpleNamespace(
        out_dir=str(blocker / "sub"),
        stage="staging",
        region="us-west-2",
    )
    readers_with_signal = {
        "readers": [
            {"reader": "fi-fleet-health", "repo": "cms", "signals": [66], "citations": []},
        ]
    }

    class _BaselineWithFallback(_FakeGuardClients):
        def fallback_cars(self):
            return [{"vin": "FB_VIN", "liveTier": False, "fuelType": None}]

        def current_signal_ids(self, vin: str) -> set:
            return {66}

        def target_signal_ids(self, model: str, target: str) -> set:
            return {66}  # no loss → model PASS, so combined report is written last

    clients = _BaselineWithFallback(active_refs=[], published=set())
    from unittest.mock import patch as _patch
    with _patch("fwe_manifest_move_guard._load_guard_configs", return_value=(
        {"field": "decoderManifest", "readers": [], "ignored": []},
        readers_with_signal,
    )):
        result = run_guard_for_move(
            _BASELINE, "sync-id",
            args=blocked_args,
            clients=clients,
            grep_runner=_always_exit_1,
        )
    assert result.verdict == "STOP", (
        "report write failure for fallback or combined must yield STOP"
    )


def test_run_guard_only_fallback_report_write_fails_is_stop(tmp_path: pathlib.Path, monkeypatch) -> None:
    """Review g3 cycle 3 W-C3-1 (probe P6's shape): baseline move, zero models, one fallback car, and ONLY the fallback
    report's write fails (e.g. ENOSPC on the larger report while the small combined one still fits) → STOP. The test
    above blocks the whole out_dir, so the combined-report STOP masked a reverted fallback check (mutant m_wcfb)."""
    args = _types.SimpleNamespace(out_dir=str(tmp_path), stage="staging", region="us-west-2")
    readers_with_signal = {"readers": [{"reader": "r", "repo": "cms", "signals": [66], "citations": []}]}

    class _BaselineWithFallback(_FakeGuardClients):
        def fallback_cars(self):
            return [{"vin": "FB1", "liveTier": True, "fuelType": None}]

        def current_signal_ids(self, vin: str) -> set:
            return {66}

        def target_signal_ids(self, model: str, target: str) -> set:
            return {66}

    real_write_text = pathlib.Path.write_text

    def failing_for_fallback(self, *a, **k):
        if "-fallback-" in self.name:
            raise OSError(28, "No space left on device")
        return real_write_text(self, *a, **k)

    monkeypatch.setattr(pathlib.Path, "write_text", failing_for_fallback)
    from unittest.mock import patch as _patch
    with _patch("fwe_manifest_move_guard._load_guard_configs", return_value=(
        {"field": "decoderManifest", "readers": [], "ignored": []}, readers_with_signal,
    )):
        result = run_guard_for_move(_BASELINE, "sync-id", args=args,
                                    clients=_BaselineWithFallback(active_refs=[], published=set()),
                                    grep_runner=_always_exit_1)
    assert result.verdict == "STOP", "a fallback group without its report must not pass (D8: no record, no move)"
    assert any("fallback" in r.lower() and "report" in r.lower() for r in result.reasons), result.reasons


def test_run_guard_combined_report_write_failure_is_stop(tmp_path: pathlib.Path) -> None:
    """Combined report write failure → run_guard_for_move returns STOP.

    W-C: when the combined report cannot be written, that is a STOP.
    Mutant to catch: today's `if combined_report_path:` (silently skips None).
    Uses baseline with zero models so it reaches the combined write without hitting the
    "no ACTIVE model maps to base" early-exit (which only fires on non-baseline).
    """
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x")
    blocked_args = _types.SimpleNamespace(
        out_dir=str(blocker / "sub"),
        stage="staging",
        region="us-west-2",
    )
    # Baseline with zero models + empty fallback_cars → reaches combined write
    clients = _FakeGuardClients(active_refs=[], target_by_model={}, fallback_cars_val=[])
    from unittest.mock import patch as _patch
    with _patch("fwe_manifest_move_guard._load_guard_configs", return_value=(
        {"field": "decoderManifest", "readers": [], "ignored": []},
        READERS_PASSTHROUGH,
    )):
        result = run_guard_for_move(
            _BASELINE, "sync-id",
            args=blocked_args,
            clients=clients,
            grep_runner=_always_exit_1,
        )
    assert result.verdict == "STOP", (
        "combined report write failure must yield STOP"
    )


# ---------------------------------------------------------------------------
# S1 — evaluate(): empty readers list → STOP
# ---------------------------------------------------------------------------

def test_evaluate_empty_readers_list_is_stop() -> None:
    """evaluate() returns STOP when the signals inventory has an empty readers list.

    S1: {'readers': []} is as bad as a missing 'readers' key — fail closed.
    """
    result = evaluate(
        model="meridian-azimuth-v1",
        powertrain="HYBRID",
        target_signal_ids={1, 2},
        cars=[_car("VIN_X", current={1, 2}, observed={1})],
        readers={"readers": []},  # empty list
        manifest_readers=MANIFEST_READERS_EMPTY,
        grep_hits=[],
    )
    assert result.verdict == "STOP", "inventory with empty readers list must STOP"
    assert any("readers" in r.lower() for r in result.reasons)


# ---------------------------------------------------------------------------
# S2 — main(): STOPs when known_models is empty
# ---------------------------------------------------------------------------

def test_main_stops_when_known_models_empty(tmp_path: pathlib.Path) -> None:
    """main() returns 2 when known_models is empty (both active_model_refs and yaml failed).

    S2: empty known_models is a configuration error; unknown model check would be skipped.
    """
    class _NoKnownModels(FakeClients):
        def active_model_refs(self):
            return []  # returns empty list; no known models from refs

    # Patch yaml open to raise so the yaml path also fails
    from unittest.mock import patch as _patch
    import builtins
    _real_open = builtins.open

    def _fail_yaml_open(path, *a, **kw):
        if "fwe_model_manifests.yaml" in str(path):
            raise FileNotFoundError("no yaml")
        return _real_open(path, *a, **kw)

    with _patch("builtins.open", side_effect=_fail_yaml_open):
        rc = main(
            ["--model", "meridian-azimuth-v1", "--target-local", "--out-dir", str(tmp_path)],
            grep_runner=_always_exit_1,
            clients=_NoKnownModels(),
        )
    assert rc == 2, "empty known_models must yield rc 2"


# ---------------------------------------------------------------------------
# S3 — run_guard_for_move: baseline move without fallback_cars → STOP
# ---------------------------------------------------------------------------

def test_run_guard_baseline_missing_fallback_cars_is_stop(tmp_path: pathlib.Path) -> None:
    """Baseline move with clients that have no fallback_cars method → STOP.

    S3: fallback_cars is required on baseline moves; missing it is a configuration error.
    """
    class _NoFallback:
        """Minimal clients without fallback_cars."""
        def active_model_refs(self): return []
        def has_published_pointer(self, ref): return False
        def moving_cars(self, model): return []
        def current_signal_ids(self, vin): return set()
        def observed_signal_ids(self, vin, hours=24): return set()
        def target_signal_ids(self, model, target): return {1}
        def powertrain(self, model): return "HYBRID"

    from unittest.mock import patch as _patch
    with _patch("fwe_manifest_move_guard._load_guard_configs", return_value=(
        {"field": "decoderManifest", "readers": [], "ignored": []},
        READERS_PASSTHROUGH,
    )):
        result = run_guard_for_move(
            _BASELINE, "sync-id",
            args=_make_args(tmp_path),
            clients=_NoFallback(),
            grep_runner=_always_exit_1,
        )
    assert result.verdict == "STOP", (
        "baseline move without fallback_cars on clients must STOP"
    )
    assert any("fallback" in r.lower() for r in result.reasons)
